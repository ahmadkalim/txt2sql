"""Schema-aware fuzzy corrector for misheard voice transcripts (schema-only, zero DB values).

The vocabulary comes only from the schema pack: table names, column names (split
from CamelCase and snake_case), synonyms, enum values, column descriptions, and
the official branch list (the same static list that goes into the prompt).

It repairs three common speech-to-text faults:
  1. near-miss spelling ("brunch name" -> "branch name", "vendom" -> "vendome"),
  2. phonetic confusions ("coolud" -> "kulud", "cells" -> "sales"),
  3. split or merged words ("in voice" -> "invoice", "branchname" -> "branch name").
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Any

_WORD_RE = re.compile(r"[A-Za-z0-9_]+|[\u0600-\u06FF]+")
_ASCII_WORD = re.compile(r"^[A-Za-z]+$")
_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")

# Hard function words. A window may not end on one of these, and may start on one
# only for a near-exact merge ("in voice" -> "invoice").
_FUNCTION = {
    "a", "an", "the", "and", "or", "but", "if", "of", "to", "in", "on", "at",
    "by", "for", "from", "with", "as", "is", "are", "was", "were", "be", "been",
    "am", "do", "does", "did", "have", "has", "had", "can", "could", "will",
    "would", "should", "may", "might", "must", "not", "so", "than", "that",
    "this", "those", "these", "there", "here", "when", "where", "which", "who",
    "whom", "whose", "why", "how", "what", "i", "me", "my", "we", "our", "us",
    "you", "your", "it", "its", "he", "she", "they", "them", "their", "please",
    "show", "give", "list", "tell", "find", "get", "see", "look", "per", "each",
    "every", "all", "any", "some", "into", "about", "over", "under", "between",
}

# Common analytics words that are never useful correction targets on their own.
_PROTECT = _FUNCTION | {
    "data", "info", "information", "details", "detail", "report", "summary",
    "average", "avg", "count", "sum", "percentage", "percent", "trend", "top",
    "bottom", "best", "worst", "highest", "lowest", "latest", "recent", "today",
    "yesterday", "daily", "weekly", "monthly", "yearly", "compare", "explain",
    "check", "help", "want", "need", "know", "total", "numbers", "prices",
    "values", "rows", "records", "items", "things", "sort", "filter", "group",
    "order", "part", "parts", "based", "using", "use", "used", "called", "call",
    "more", "most", "less", "least", "very", "just", "also", "only", "much",
    "many", "number", "name", "names", "times", "time", "period", "range", "since", "until",
    "before", "after", "during", "across", "whole", "entire", "same", "last",
    "next", "previous", "current", "first", "second", "third",
    "day", "days", "week", "weeks", "month", "months", "year", "years",
    "manager", "managers", "cashier", "cashiers", "supervisor", "supervisors",
    "employee", "employees", "area", "region", "regional", "company", "companies",
    "customer", "customers", "member", "members", "user", "users",
    "delete", "deleted", "remove", "removed", "update", "updated", "insert",
    "inserted", "drop", "dropped", "alter", "altered", "create", "created",
    "truncate", "truncated", "merge", "merged", "replace", "replaced", "select",
    "selected", "query", "queries",
}

# Spoken forms of abbreviated column parts: TotAmtPaid -> "total amount paid".
_ABBREV = {
    "no": "number", "amt": "amount", "insr": "insurance", "disc": "discount",
    "coup": "coupon", "sess": "session", "bal": "balance", "pct": "percent",
    "qty": "quantity", "ref": "reference", "hdr": "header", "dt": "date",
    "opn": "opening", "tot": "total", "num": "number", "cnt": "counter",
    "oth": "other", "ses": "session", "synch": "sync", "st": "start",
    "pos": "pos", "ug": "ug", "lg": "lg",
}

# Known STT confusions that spelling and phonetic keys miss. "sales" is often
# heard as "cell"/"cells" (soft c plus dropped s) or "sell". These tokens are
# not schema terms, so a single-word correction is safe and unambiguous.
_CONFUSABLE = {
    "cell": "sales",
    "cells": "sales",
    "cel": "sales",
    "sell": "sales",
    "sells": "sales",
}

_PHONETIC_GROUPS = (
    ("bfpv", "1"),
    ("cgjkqsxz", "2"),
    ("dt", "3"),
    ("l", "4"),
    ("mn", "5"),
    ("r", "6"),
)


@dataclass(frozen=True)
class _Candidate:
    phrase: str
    spaced: str
    squashed: str
    words: int


def _ident_words(raw: str) -> list[str]:
    """Split an identifier into words: BranchName -> ['branch', 'name'], dt_Start -> ['dt', 'start']."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", raw or "")
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    s = s.replace("_", " ")
    return [w for w in re.findall(r"[a-z0-9]+", s.lower()) if w]


def _phonetic(word: str) -> str:
    """Simple Soundex-style key, with common spelling confusions merged."""
    w = re.sub(r"[^a-z]", "", (word or "").lower())
    if not w:
        return ""
    w = (
        w.replace("tch", "ch")
        .replace("ph", "f")
        .replace("ck", "k")
        .replace("qu", "k")
        .replace("q", "k")
        .replace("c", "k")
        .replace("x", "ks")
        .replace("z", "s")
        .replace("dg", "j")
        .replace("wh", "w")
        .replace("kn", "n")
        .replace("wr", "r")
    )
    first = w[0]
    first_key = first
    for letters, digit in _PHONETIC_GROUPS:
        if first in letters:
            first_key = digit
            break
    digits: list[str] = []
    prev = ""
    for ch in w[1:]:
        if ch in "aeiouyhw":
            prev = ""
            continue
        code = ""
        for letters, digit in _PHONETIC_GROUPS:
            if ch in letters:
                code = digit
                break
        if code and code != prev:
            digits.append(code)
        prev = code
    return (first_key + "".join(digits))[:5]


def _collect_candidates(
    semantics: dict[str, Any] | None,
    engine_schema: dict[str, Any] | None,
) -> list[_Candidate]:
    phrases: set[str] = set()

    def _add_phrase(words: list[str]) -> None:
        clean = [w for w in words if w and w.isalpha()]
        if not clean:
            return
        for variant in (clean, [_ABBREV.get(w, w) for w in clean]):
            phrase = " ".join(variant).strip().lower()
            if len(phrase.replace(" ", "")) >= 3 and phrase not in _PROTECT:
                phrases.add(phrase)

    def _add_ident(raw: str) -> None:
        words = _ident_words(raw)
        if not words:
            return
        _add_phrase(words)
        expanded = [_ABBREV.get(w, w) for w in words]
        if expanded != words:
            _add_phrase(expanded)
        for w in words:
            if len(w) >= 3 and w not in _PROTECT:
                phrases.add(w)
        for w in expanded:
            if len(w) >= 3 and w not in _PROTECT:
                phrases.add(w)

    def _add_description(text: str) -> None:
        """Add useful two-word business phrases from column notes ('area manager', 'cash balance')."""
        words = [w for w in re.findall(r"[a-z]+", (text or "").lower())]
        for idx in range(len(words) - 1):
            a, b = words[idx], words[idx + 1]
            if (
                len(a) >= 3 and len(b) >= 3
                and a not in _PROTECT and b not in _PROTECT
            ):
                phrases.add(f"{a} {b}")

    tables = (semantics or {}).get("tables") or {}
    for tbl, info in tables.items():
        _add_ident(str(tbl))
        if not isinstance(info, dict):
            continue
        for syn in info.get("synonyms") or []:
            _add_ident(str(syn))
        cols = info.get("columns") or {}
        if isinstance(cols, dict):
            for col, note in cols.items():
                _add_ident(str(col))
                if isinstance(note, str) and note:
                    _add_description(note)
        elif isinstance(cols, list):
            for col in cols:
                _add_ident(str(col))

    for enum_vals in ((semantics or {}).get("enums") or {}).values():
        if isinstance(enum_vals, list):
            for v in enum_vals:
                _add_ident(str(v))

    for tbl, cols in (engine_schema or {}).items():
        _add_ident(str(tbl))
        if isinstance(cols, list):
            for c in cols:
                cname = c.get("name") if isinstance(c, dict) else str(c)
                _add_ident(str(cname))

    # Official branch list: static business data from schema/branches.csv, same as
    # the prompt. It is not read from the live database.
    try:
        import branches as _branches

        branch_rows = _branches.load_branches()
    except Exception:
        branch_rows = []
    if branch_rows:
        phrases.add("kulud")
        for b in branch_rows:
            names = [w for w in b.tokens if w.isalpha()]
            if names:
                _add_phrase(names)
            for w in names:
                if len(w) >= 4 and w not in _PROTECT:
                    phrases.add(w)

    out: list[_Candidate] = []
    for phrase in sorted(phrases):
        spaced = " ".join(phrase.split())
        squashed = spaced.replace(" ", "")
        if not squashed:
            continue
        out.append(_Candidate(phrase=spaced, spaced=spaced, squashed=squashed, words=len(spaced.split())))
    return out


def build_schema_vocabulary(
    semantics: dict[str, Any] | None = None,
    engine_schema: dict[str, Any] | None = None,
) -> list[str]:
    """Collect normalized business & schema terms (tables, columns, synonyms, enums, branches)."""
    return [c.phrase for c in _collect_candidates(semantics, engine_schema)]


def _score_match(
    heard_sp: str,
    heard_sq: str,
    cand: _Candidate,
    *,
    cutoff: float,
    min_need: float = 0.0,
) -> float:
    heard_words = heard_sp.count(" ") + 1
    if min(len(heard_sq), len(cand.squashed)) < 3:
        return 0.0
    r_sq = difflib.SequenceMatcher(None, heard_sq, cand.squashed).ratio()
    r_sp = difflib.SequenceMatcher(None, heard_sp, cand.spaced).ratio()
    base = max(r_sq, r_sp)
    if base >= 0.999:
        return 1.0
    if heard_words == 1 and cand.words == 1 and heard_sq in (cand.squashed + "s", cand.squashed + "es"):
        return 0.0  # do not singularize a valid plural (branches, invoices)
    need = cutoff
    if heard_words != cand.words:
        # A split or merged word must be closer than a same-shape word.
        need = max(need, 0.90)
    need = max(need, min_need)
    score = base
    if (
        base >= 0.5
        and abs(len(heard_sq) - len(cand.squashed)) <= 1
        and _phonetic(heard_sq)
        and _phonetic(heard_sq) == _phonetic(cand.squashed)
    ):
        # Same sound: accept a wider spelling gap (sells/sales, coolud/kulud).
        score = min(0.98, max(base + 0.3, 0.86))
    return score if score >= need else 0.0


def correct_transcript_with_schema(
    text: str,
    *,
    semantics: dict[str, Any] | None = None,
    engine_schema: dict[str, Any] | None = None,
    cutoff: float = 0.82,
) -> tuple[str, list[dict[str, str]]]:
    """Repair misheard words and phrases in a voice transcript using schema vocabulary."""
    raw = (text or "").strip()
    if not raw or not text or not _WORD_RE.search(raw):
        return raw, []

    candidates = _collect_candidates(semantics, engine_schema)
    if not candidates:
        return raw, []

    exact_single = {c.phrase for c in candidates if c.words == 1}
    phrase_set = {c.phrase for c in candidates}
    max_cand_len = max(len(c.squashed) for c in candidates)

    tokens = raw.split()
    cleaned = [re.sub(r"[^\w\u0600-\u06FF]", "", t).lower() for t in tokens]
    corrections: list[dict[str, str]] = []
    out: list[str] = []
    i = 0
    while i < len(tokens):
        start_clean = cleaned[i]
        if (
            not start_clean
            or _ARABIC_RE.search(start_clean)
            or not _ASCII_WORD.match(start_clean)
        ):
            out.append(tokens[i])
            i += 1
            continue

        # A single valid token is left alone, but it can still start a multi-word
        # phrase: "business data" -> "business date" even though "business" is valid.
        can_single = (
            len(start_clean) >= 3
            and start_clean not in _PROTECT
            and start_clean not in exact_single
        )
        if can_single and start_clean in _CONFUSABLE:
            target = _CONFUSABLE[start_clean]
            corrections.append({
                "heard": tokens[i],
                "matched": target,
                "confidence": "0.95",
            })
            out.append(target)
            i += 1
            continue
        best: tuple[float, int, _Candidate] | None = None  # (score, window_len, candidate)
        for win_len in (3, 2, 1):
            if win_len == 1 and not can_single:
                continue
            if i + win_len > len(tokens):
                continue
            window_clean = cleaned[i : i + win_len]
            if any(
                not w or _ARABIC_RE.search(w) or not _ASCII_WORD.match(w)
                for w in window_clean
            ):
                continue
            if win_len > 1 and window_clean[-1] in _FUNCTION:
                continue
            if win_len > 1 and window_clean[0] in _FUNCTION and len(window_clean[0]) < 2:
                continue
            heard_sp = " ".join(window_clean)
            heard_sq = "".join(window_clean)
            if heard_sp in phrase_set:
                # Already a correct schema term; no change needed.
                continue
            starts_function = window_clean[0] in _FUNCTION
            min_need = 0.92 if starts_function else 0.0
            scored: list[tuple[float, _Candidate]] = []
            for cand in candidates:
                if abs(len(cand.squashed) - len(heard_sq)) > max(3, len(heard_sq) // 3 + 1):
                    continue
                if len(cand.squashed) > max_cand_len:
                    continue
                sc = _score_match(
                    heard_sp, heard_sq, cand, cutoff=cutoff, min_need=min_need
                )
                if sc > 0.0:
                    scored.append((sc, cand))
            if not scored:
                continue
            scored.sort(key=lambda t: (-t[0], -len(t[1].squashed), t[1].phrase))
            top_score, top_cand = scored[0]
            if len(scored) > 1 and top_score - scored[1][0] < 0.035:
                # Two different schema terms fit almost equally; do not guess.
                continue
            if best is None or (top_score, win_len) > (best[0], best[1]):
                best = (top_score, win_len, top_cand)

        if best is not None:
            score, win_len, cand = best
            heard = " ".join(tokens[i : i + win_len])
            corrections.append({
                "heard": heard,
                "matched": cand.phrase,
                "confidence": f"{score:.2f}",
            })
            out.append(cand.phrase)
            i += win_len
            continue

        out.append(tokens[i])
        i += 1

    return " ".join(out), corrections
