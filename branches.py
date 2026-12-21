"""Official branch list: numeric branch code -> branch name.

The list lives in ``schema/branches.csv`` and comes from the business. Two jobs:

1. Find the branch a question talks about, even when the user misspells the name.
2. Give the model the numeric code, because ``BranchCode`` is a number such as
   ``'103'`` and never a name or a ``LIKE`` pattern.

No rows and no money values are read here. Only the code, name and status.
"""
from __future__ import annotations

import csv
import difflib
import re
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
BRANCH_CSV = BASE_DIR / "schema" / "branches.csv"

# Words that carry no branch identity: every name starts with "Kulud", many with "Al".
_GENERIC = {"kulud", "al", "the"}


@dataclass(frozen=True)
class Branch:
    code: str
    name: str
    status: str

    @property
    def tokens(self) -> list[str]:
        return _tokens(self.name, drop_generic=True)


def _tokens(text: str, *, drop_generic: bool = False) -> list[str]:
    # Drop a bracketed tag first: "Kulud Salwa 2 (HUB)" is the branch "Kulud Salwa 2".
    text = re.sub(r"\([^)]*\)", " ", (text or "").lower())
    words = re.findall(r"[a-z0-9]+", text)
    if drop_generic:
        words = [w for w in words if w not in _GENERIC]
    return words


_CACHE: dict[str, list[Branch]] = {}


def load_branches() -> list[Branch]:
    key = str(BRANCH_CSV)
    if key in _CACHE:
        return _CACHE[key]
    rows: list[Branch] = []
    if BRANCH_CSV.exists():
        with BRANCH_CSV.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                code = (row.get("branch_code") or "").strip()
                name = (row.get("branch_name") or "").strip()
                if code and name:
                    rows.append(Branch(code, name, (row.get("status") or "active").strip()))
    _CACHE[key] = rows
    return rows


def branch_by_code(code: str) -> Branch | None:
    wanted = (code or "").strip()
    for b in load_branches():
        if b.code == wanted:
            return b
    return None


def _match_score(q_tokens: list[str], b: Branch) -> tuple[float, int]:
    """Share of the distinctive words of a branch name that appear, in order, in the question.

    Each word may differ by a few letters, so "vendom" still matches "Vendome".
    """
    words = b.tokens
    if not words:
        return (0.0, 0)
    # The first distinctive word must match, or "mall" alone would pick a branch.
    # It may sit anywhere in the question; the other words must follow it.
    first_at, first_ratio = -1, 0.0
    for j, q in enumerate(q_tokens):
        r = difflib.SequenceMatcher(None, words[0], q).ratio()
        if r > first_ratio:
            first_at, first_ratio = j, r
    if first_ratio < 0.78:
        return (0.0, 0)
    pos = first_at + 1
    hit = 1
    for w in words[1:]:
        best_at, best_ratio = -1, 0.0
        for j in range(pos, min(len(q_tokens), pos + 4)):
            r = difflib.SequenceMatcher(None, w, q_tokens[j]).ratio()
            if r > best_ratio:
                best_at, best_ratio = j, r
        if best_ratio >= 0.78:
            pos = best_at + 1
            hit += 1
    return (hit / len(words), hit)


def find_branches(question: str, threshold: float = 0.7) -> list[tuple[float, Branch]]:
    """Branches named in the question, best first. Empty when nothing is sure enough."""
    q_tokens = _tokens(question)
    if not q_tokens:
        return []
    best: list[tuple[float, Branch]] = []
    for b in load_branches():
        coverage, hit = _match_score(q_tokens, b)
        if coverage >= threshold:
            # More matched words wins, so "azizia 3" picks Azizia 3, not Azizia.
            best.append((coverage + 0.001 * hit, b))
    best.sort(key=lambda t: (-t[0], t[1].code))
    if not best:
        return []
    top = best[0][0]
    return [(s, b) for s, b in best if s >= top - 0.001]


def branch_hint(question: str) -> str:
    """Prompt text for the branches a question names. Empty when no branch is found."""
    found = find_branches(question)
    if not found:
        return ""
    lines = [
        "BRANCH FROM THE OFFICIAL LIST (the user often misspells branch names; do not copy their spelling):"
    ]
    for _score, b in found:
        words = [w.upper() for w in b.tokens]
        pattern = "%" + "%".join(words) + "%"
        lines.append(
            f"- BranchCode '{b.code}' = BranchName '{b.name}' (status: {b.status}).\n"
            f"  Filter it with [BranchCode] = '{b.code}'. Never put a name or a LIKE pattern in "
            f"[BranchCode]: it holds a number such as '{b.code}'.\n"
            f"  If you must filter the name, use [BranchName] LIKE '{pattern}': put % between the "
            f"words, never a space."
        )
    return "\n".join(lines) + "\n"


def list_text() -> str:
    """Compact code = name list for the prompt."""
    rows = load_branches()
    if not rows:
        return ""
    lines = ["Official branch list (BranchCode = BranchName; status in brackets):"]
    for b in rows:
        suffix = "" if b.status == "active" else f" [{b.status}]"
        lines.append(f"{b.code} = {b.name}{suffix}")
    return "\n".join(lines)
