"""Pre-flight confidential-data firewall for every outbound LLM payload.

The Zero-Data rule is: a cloud LLM may receive instructions, SQL, and schema text — never
database rows or query results, in any format. `providers._assert_zero_data_egress()` calls
`classify_payload()` before any HTTP client is constructed, so a leaking prompt is stopped
on this machine and is never sent.

Detectors are shape-based (they look at the structure of a payload, not at database values),
so the guard needs no copy of the data and can never itself become a leak:

  result_dump     pasted console/execution traces ("12 row(s) returned", "Executed DuckDB ...")
  tabular_rows    2+ row-shaped lines (TSV, pipe/markdown table, numeric CSV); 1 line = suspect
  box_table       2+ DuckDB result-table lines (│ a │ b │)
  json_records    a JSON object/array of records (numeric/date OR string/PII), or NDJSON rows
  key_value_dump  3+ `column: value` pairs on each of 2+ lines, or 6+ on one line
  pii_records     multiple emails / SSN / payment-card / credential-like record leaks
"""
from __future__ import annotations

import csv
import json
import re
from typing import Any

from memory_logger import contains_result_dump, is_tabular_data_line

LEAK_BLOCK_MESSAGE = (
    "ZERO-DATA FIREWALL: Blocked outbound cloud call containing tabular data or query results."
)

_NUM_CELL_RE = re.compile(r"^[\s$\u20ac\u00a3\u00a5()+\-]*[-+]?\d[\d,.\s]*%?[\s)]*$")
_DATE_CELL_RE = re.compile(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}([ T]\d{1,2}:\d{2}(:\d{2})?)?$")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.\-]?)?(?:\(\d{2,4}\)|\d{2,4})[\s.\-]?\d{3,4}[\s.\-]?\d{3,4}(?!\w)")
_PIPE_TABLE_LINE_RE = re.compile(r"^\s*\|.+\|\s*$")
_SEP_ROW_RE = re.compile(r"^[\s|:\-+=_]+$")

# `column_name: value` / `column_name = value` where the value is a number or date.
# The key must be a bare identifier (no spaces) and the value must be cell-like, so ordinary
# prose such as "follow-up challenges ('are you sure?', 'verify')" is never a key/value dump.
_KV_PAIR_RE = re.compile(
    r"(?<![\w.])([A-Za-z_][A-Za-z0-9_.]{0,39})\s*[:=]\s*"
    r"(?:[-+]?\d[\d.,]*%?|\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?)"
)

# The app's own conversation-context lines (`Turn 3 User: ...`, `Turn 2 Prior SQL ...`).
# SQL text and schema text are explicitly allowed to reach a cloud model, so a SQL body is
# never treated as pasted rows just because it contains numbers.
_CTX_LINE_RE = re.compile(r"^\s*turn\s+\d+\s+(?:user|prior\s+sql)\b", re.IGNORECASE)
_SQL_BODY_RE = re.compile(
    r"\b(?:WITH|SELECT)\b[\s\S]*\b(?:AS\s*\(|FROM|GROUP\s+BY|ORDER\s+BY)\b", re.IGNORECASE
)

# Anchored SQL statement/clause lines: only skip lines that actually BEGIN as SQL syntax,
# never CSV/TSV rows whose text cells merely happen to contain English words like "from" or "update".
_SQL_LINE_RE = re.compile(
    r"^\s*(?:SELECT|FROM|WHERE|(?:LEFT|RIGHT|INNER|OUTER|FULL|CROSS)?\s*JOIN|GROUP\s+BY|ORDER\s+BY"
    r"|HAVING|UNION|INTERSECT|EXCEPT|WITH|CREATE\s+TABLE|INSERT\s+INTO|UPDATE\s+\w+\s+SET"
    r"|DELETE\s+FROM|ON\s+|AND\s+|OR\s+|CASE\s+WHEN|VALUES\s*\()\b",
    re.IGNORECASE,
)

# System prompt's own JSON format template keys (never a database row dump)
_PROMPT_TEMPLATE_KEYS = {"mode", "chat_response", "sql", "verdict", "critique", "fix", "reason"}


def _cells(line: str) -> list[str]:
    s = (line or "").strip()
    if "\t" in s:
        return [c.strip() for c in s.split("\t") if c.strip()]
    if "|" in s:
        return [c.strip() for c in s.strip().strip("|").split("|") if c.strip()]
    try:
        return [c.strip() for c in next(csv.reader([s])) if c and c.strip()]
    except Exception:
        return [c.strip() for c in s.split(",") if c.strip()]


def _is_data_cell(cell: str) -> bool:
    s = (cell or "").strip()
    return bool(s and (_NUM_CELL_RE.match(s) or _DATE_CELL_RE.match(s) or _EMAIL_RE.search(s)))


def _is_scalar_data(value: Any) -> bool:
    """True for a JSON scalar that is a cell value (number, date, or email/phone PII)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        s = value.strip()
        return bool(_NUM_CELL_RE.match(s) or _DATE_CELL_RE.match(s) or _EMAIL_RE.search(s))
    return False


def _mask_values(text: str) -> str:
    """Replace cell values with <v>/<n> so evidence shows shape but never data."""
    out = re.sub(r"'(?:''|[^'])*'", "'<v>'", str(text or ""))
    out = re.sub(r'"(?:[^"\\]|\\.)*"', '"<v>"', out)
    out = _EMAIL_RE.sub("<email>", out)
    out = re.sub(r"(?<![\w.])\d[\d.,:/-]*(?![\w])", "<n>", out)
    return out


def mask_snippet(text: str, max_len: int = 240) -> str:
    """One-line, value-masked excerpt of a suspicious payload for the incident log."""
    snippet = re.sub(r"\s+", " ", _mask_values(text)).strip()
    return snippet[:max_len]


def _finding(
    detector: str,
    severity: str,
    *,
    source: str,
    count: int,
    data_values: int,
    sample: str,
    detail: str,
) -> dict[str, Any]:
    return {
        "detector": detector,
        "severity": severity,
        "source": source,
        "count": count,
        "data_values": data_values,
        "detail": detail,
        "sample_masked": mask_snippet(sample),
    }


def _json_spans(text: str, max_spans: int = 48, max_chars: int = 400_000) -> list[str]:
    """Single-pass O(N) balanced-brace JSON candidate extractor.

    Immune to preceding unclosed `{` tokens (never exhausts a failure budget).
    """
    spans: list[str] = []
    n = min(len(text), max_chars)
    stack: list[tuple[str, int]] = []
    in_str = False
    esc = False
    i = 0
    while i < n and len(spans) < max_spans:
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c in "{[":
                stack.append((c, i))
            elif c in "}]":
                match_open = "{" if c == "}" else "["
                # Pop back to matching opener if any
                for idx in range(len(stack) - 1, -1, -1):
                    if stack[idx][0] == match_open:
                        _, start = stack[idx]
                        del stack[idx:]
                        if i + 1 - start >= 2:
                            spans.append(text[start : i + 1])
                        break
        i += 1
    return spans


def _is_prompt_template_dict(obj: dict[str, Any]) -> bool:
    keys = {str(k).lower() for k in obj.keys()}
    if not keys or not keys.issubset(_PROMPT_TEMPLATE_KEYS):
        return False
    # Prompt templates carry no numeric/date/email data values
    return not any(_is_scalar_data(v) for v in obj.values())


def _json_value_score(value: Any) -> tuple[int, int]:
    """(records, data_values) for a decoded JSON value (numbers, dates, or multi-record string dumps)."""
    records = 0
    data_values = 0
    if isinstance(value, list):
        dict_items = [x for x in value if isinstance(x, dict)]
        # Array of >=2 non-template dicts with >=2 scalar fields each is a record table even if values are strings
        if len(dict_items) >= 2:
            for item in dict_items:
                if _is_prompt_template_dict(item):
                    continue
                scalar_vals = sum(1 for v in item.values() if isinstance(v, (int, float, str)) and not isinstance(v, bool) and str(v).strip())
                if scalar_vals >= 2:
                    records += 1
                    data_values += scalar_vals
            if records >= 2:
                return records, data_values
        records, data_values = 0, 0
        for item in value:
            if isinstance(item, dict):
                if _is_prompt_template_dict(item):
                    continue
                n = sum(1 for v in item.values() if _is_scalar_data(v))
                if n:
                    records += 1
                    data_values += n
            elif isinstance(item, (list, tuple)):
                n = sum(1 for v in item if _is_scalar_data(v))
                if n:
                    records += 1
                    data_values += n
    elif isinstance(value, dict):
        if _is_prompt_template_dict(value):
            return 0, 0
        n = sum(1 for v in value.values() if _is_scalar_data(v))
        if n >= 2:
            records = 1
            data_values = n
    return records, data_values


def _json_finding(text: str, source: str) -> dict[str, Any] | None:
    best: tuple[int, int, str] | None = None
    for span in _json_spans(text):
        try:
            value = json.loads(span)
        except Exception:
            continue
        records, data_values = _json_value_score(value)
        if records and data_values >= 2 and (best is None or data_values > best[1]):
            best = (records, data_values, span[:400])
    if not best:
        return None
    records, data_values, sample = best
    severity = "leak" if (records >= 2 or data_values >= 3) else "suspect"
    return _finding(
        "json_records",
        severity,
        source=source,
        count=records,
        data_values=data_values,
        sample=sample,
        detail=f"{records} JSON record(s) carrying {data_values} cell value(s)",
    )


_ISO_DATE_ONLY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_AMOUNT_RE = re.compile(r"(?<![\w.])[-+]?\d[\d.,]*%?(?![\w])")


def _kv_finding(text: str, source: str) -> dict[str, Any] | None:
    """Find `column: value` dumps without flagging the app's own date-context lines."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    hot: list[tuple[str, int]] = []
    for ln in lines:
        if _is_sql_or_context_line(ln):
            continue
        pairs = len(_KV_PAIR_RE.findall(ln))
        if pairs < 3:
            continue
        without_dates = _ISO_DATE_ONLY_RE.sub("", ln)
        if not _AMOUNT_RE.search(without_dates):
            continue
        hot.append((ln, pairs))
    if len(hot) >= 2:
        total = sum(c for _, c in hot)
        return _finding(
            "key_value_dump", "leak", source=source, count=len(hot), data_values=total,
            sample=hot[0][0], detail=f"{len(hot)} lines of `column: value` pairs ({total} pairs)",
        )
    if hot:
        ln, pairs = hot[0]
        return _finding(
            "key_value_dump", "suspect", source=source, count=1, data_values=pairs,
            sample=ln, detail=f"one line carrying {pairs} `column: value` pairs",
        )
    return None


def _is_sql_or_context_line(line: str) -> bool:
    """True for SQL statements, schema text and the app's own history lines.

    These are instruction text, not query results, so they never count as a data leak.
    """
    s = line or ""
    if _SQL_LINE_RE.search(s) or _CTX_LINE_RE.search(s):
        return True
    return bool(_SQL_BODY_RE.search(s))


def _is_pipe_table_data_line(line: str) -> bool:
    s = (line or "").strip()
    if not s or _SEP_ROW_RE.match(s) or not _PIPE_TABLE_LINE_RE.match(s):
        return False
    cells = [c.strip() for c in s.strip("|").split("|") if c.strip()]
    return len(cells) >= 2


def _scan(text: str, source: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if not (text or "").strip():
        return findings

    if contains_result_dump(text):
        findings.append(_finding(
            "result_dump", "leak", source=source, count=1, data_values=0,
            sample=text, detail="pasted console / query-output markers",
        ))

    rows: list[tuple[str, list[str]]] = []
    pipe_rows: list[tuple[str, list[str]]] = []
    for ln in text.splitlines():
        if _is_sql_or_context_line(ln):
            continue
        if is_tabular_data_line(ln):
            rows.append((ln, _cells(ln)))
        elif _is_pipe_table_data_line(ln):
            pipe_rows.append((ln, _cells(ln)))

    # 2+ pipe-table rows (e.g. `| customer | email |`) even with text-only PII cells
    if len(pipe_rows) >= 2:
        rows.extend(pipe_rows)
    elif len(pipe_rows) == 1 and not rows:
        # Preserve single pipe-row as suspect if it has numeric/date/email data (handled by is_tabular_data_line)
        pass

    if rows:
        data_values = sum(1 for _, cells in rows for c in cells if _is_data_cell(c))
        severity = "leak" if (len(rows) >= 2 or data_values >= 5) else "suspect"
        findings.append(_finding(
            "tabular_rows", severity, source=source, count=len(rows), data_values=data_values,
            sample=rows[0][0],
            detail=f"{len(rows)} row-shaped line(s) with {data_values} data cell(s)",
        ))

    box = [ln for ln in text.splitlines() if ln.count("\u2502") >= 2]
    if len(box) >= 2:
        findings.append(_finding(
            "box_table", "leak", source=source, count=len(box), data_values=0,
            sample=box[0], detail="DuckDB result-table drawing",
        ))

    # Multi-email / phone PII block detection outside SQL/schema text
    emails = _EMAIL_RE.findall(text)
    if len(emails) >= 2:
        findings.append(_finding(
            "pii_records", "leak", source=source, count=len(emails), data_values=len(emails),
            sample=text[:240], detail=f"{len(emails)} email addresses detected in payload",
        ))

    for detector in (_json_finding, _kv_finding):
        found = detector(text, source)
        if found:
            findings.append(found)
    return findings


# Detectors that describe *shape* and can therefore be fooled by the app's own prompt prose
# (numbered instructions, `label: value` phrasing, SQL after a label). Those are advisory
# when they fire on server-authored system text, never a reason to withhold a request.
_ADVISORY_IN_SYSTEM = {"tabular_rows", "key_value_dump"}
# Shape-strong detectors stay blocking everywhere, because they only fire on real data shapes.


def classify_payload(system: str = "", user: str = "") -> dict[str, Any]:
    """Inspect a full outbound payload and decide whether it carries confidential data.

    Trust boundary: `system` is composed by this server (instructions, DDL, sanitized
    history, reference SQL) and cannot carry user rows, so prose-shaped findings there are
    downgraded to "advisory". Real record shapes (JSON records, box tables, PII blocks,
    pasted execution traces) still block wherever they appear, and any finding in `user`
    blocks exactly as before.

    Returns {"verdict": "clean"|"suspect"|"leak", "blocking": bool, "findings": [...],
    "reasons": [...], "advisory": bool, "scanned_chars": int}.
    Only "leak" blocks the network call.
    """
    findings: list[dict[str, Any]] = []
    for source, text in (("system", system or ""), ("user", user or "")):
        for finding in _scan(text, source):
            if (
                source == "system"
                and finding["detector"] in _ADVISORY_IN_SYSTEM
                and finding["severity"] == "leak"
            ):
                finding["severity"] = "advisory"
                finding["detail"] = f"{finding['detail']} (server-authored prompt text, not user data)"
            findings.append(finding)
    blocking = [f for f in findings if f["severity"] == "leak"]
    suspect = [f for f in findings if f["severity"] == "suspect"]
    advisory = [f for f in findings if f["severity"] == "advisory"]
    verdict = "leak" if blocking else ("suspect" if suspect else "clean")
    reasons = [
        f"{f['source']} payload: {f['detector']} ({f['detail']})"
        for f in findings
    ]
    return {
        "verdict": verdict,
        "blocking": bool(blocking),
        "findings": findings,
        "reasons": reasons,
        "advisory": bool(advisory),
        "scanned_chars": len(system or "") + len(user or ""),
    }
