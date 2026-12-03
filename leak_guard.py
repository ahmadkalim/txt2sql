"""Pre-flight confidential-data firewall for every outbound LLM payload.

The Zero-Data rule is: a cloud LLM may receive instructions, SQL, and schema text — never
database rows or query results, in any format. `providers._assert_zero_data_egress()` calls
`classify_payload()` before any HTTP client is constructed, so a leaking prompt is stopped
on this machine and is never sent.

Detectors are shape-based (they look at the structure of a payload, not at database values),
so the guard needs no copy of the data and can never itself become a leak:

  result_dump    pasted console/execution traces ("12 row(s) returned", "Executed DuckDB ...")
  tabular_rows   2+ row-shaped lines (TSV, pipe table, numeric CSV); 1 line = suspect
  box_table      2+ DuckDB result-table lines (│ a │ b │)
  json_records   a JSON object/array of records, or NDJSON rows
  key_value_dump  3+ `column: value` pairs on each of 2+ lines, or 6+ on one line

Verdicts: "leak" blocks the call, "suspect" is allowed but flagged in the egress audit log,
"clean" means schema/instructions/SQL only. Evidence kept for the incident log is masked
(`mask_snippet`), so the log proves what shape was caught without storing any cell value.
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

# `name: value` / `name = value` where the value is a number, date, or short quoted literal.
_KV_PAIR_RE = re.compile(
    r"[\w .%/-]{1,40}\s*[:=]\s*"
    r"(?:[-+]?\d[\d.,]*%?|\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?|'[^']{0,60}'|\"[^\"\\]{0,60}\")"
)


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
    return bool(s and (_NUM_CELL_RE.match(s) or _DATE_CELL_RE.match(s)))


def _is_scalar_data(value: Any) -> bool:
    """True for a JSON scalar that is a cell value (number or date), never a column name."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        return bool(_NUM_CELL_RE.match(value.strip()) or _DATE_CELL_RE.match(value.strip()))
    return False


def _mask_values(text: str) -> str:
    """Replace cell values with <v>/<n> so evidence shows shape but never data."""
    out = re.sub(r"'(?:''|[^'])*'", "'<v>'", str(text or ""))
    out = re.sub(r'"(?:[^"\\]|\\.)*"', '"<v>"', out)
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


def _json_spans(text: str, max_spans: int = 24, max_chars: int = 400_000) -> list[str]:
    """Balanced-brace JSON candidates (string-aware), bounded so a huge prompt stays cheap."""
    spans: list[str] = []
    n = len(text)
    i = 0
    scanned = 0
    failures = 0
    while i < n and len(spans) < max_spans and scanned < max_chars and failures < 8:
        if text[i] not in "[{":
            i += 1
            continue
        depth = 0
        in_str = False
        esc = False
        j = i
        while j < n:
            c = text[j]
            scanned += 1
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
            elif c == '"':
                in_str = True
            elif c in "[{":
                depth += 1
            elif c in "]}":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        if depth == 0 and j - i >= 2:
            spans.append(text[i:j])
            i = j
        else:
            failures += 1
            i += 1
    return spans


def _json_value_score(value: Any) -> tuple[int, int]:
    """(records, data_values) for a decoded JSON value."""
    records = 0
    data_values = 0
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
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
    # One record with 3+ cells is a pasted row; 2+ records is a row dump. A lone
    # two-field object (a config/example blob) is flagged, not blocked.
    severity = "leak" if (records >= 2 or data_values >= 3) else "suspect"
    return _finding(
        "json_records",
        severity,
        source=source,
        count=records,
        data_values=data_values,
        sample=sample,
        detail=f"{records} JSON record(s) carrying {data_values} scalar cell value(s)",
    )


_ISO_DATE_ONLY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_AMOUNT_RE = re.compile(r"(?<![\w.])[-+]?\d[\d.,]*%?(?![\w])")
# SQL text contains `col = 'literal'` everywhere; such a line is instructions, not a dump.
_SQL_LINE_RE = re.compile(
    r"\b(SELECT|FROM|WHERE|JOIN|GROUP\s+BY|ORDER\s+BY|INSERT\s+INTO|UPDATE|DELETE"
    r"|CREATE\s+TABLE|HAVING|UNION)\b",
    re.IGNORECASE,
)


def _kv_finding(text: str, source: str) -> dict[str, Any] | None:
    """Find `column: value` dumps without flagging the app's own date-context lines.

    The system prompt legitimately carries calendar references such as
    `last Monday=2026-11-30, last Tuesday=2026-12-01, ...` (many pairs, all dates). A pasted
    result row carries an amount/qty/id as well, so a line only counts when it has a
    non-date number once ISO dates are removed.
    """
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    hot: list[tuple[str, int]] = []
    for ln in lines:
        if _SQL_LINE_RE.search(ln):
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


def _scan(text: str, source: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if not (text or "").strip():
        return findings

    if contains_result_dump(text):
        findings.append(_finding(
            "result_dump", "leak", source=source, count=1, data_values=0,
            sample=text, detail="pasted console / query-output markers",
        ))

    rows = [
        (ln, _cells(ln))
        for ln in text.splitlines()
        # A SQL line legitimately contains commas, literals and dates; it is instructions.
        if is_tabular_data_line(ln) and not _SQL_LINE_RE.search(ln)
    ]
    if rows:
        data_values = sum(1 for _, cells in rows for c in cells if _is_data_cell(c))
        # Two rows is a dump; one line with 5+ numeric/date cells is a pasted row, which is
        # just as much a leak (a single line with 1-4 data cells is only flagged).
        severity = "leak" if (len(rows) >= 2 or data_values >= 5) else "suspect"
        findings.append(_finding(
            "tabular_rows", severity, source=source, count=len(rows), data_values=data_values,
            sample=rows[0][0],
            detail=f"{len(rows)} row-shaped line(s) with {data_values} numeric/date cell(s)",
        ))

    box = [ln for ln in text.splitlines() if ln.count("\u2502") >= 2]
    if len(box) >= 2:
        findings.append(_finding(
            "box_table", "leak", source=source, count=len(box), data_values=0,
            sample=box[0], detail="DuckDB result-table drawing",
        ))

    for detector in (_json_finding, _kv_finding):
        found = detector(text, source)
        if found:
            findings.append(found)
    return findings


def classify_payload(system: str = "", user: str = "") -> dict[str, Any]:
    """Inspect a full outbound payload and decide whether it carries confidential data.

    Returns {"verdict": "clean"|"suspect"|"leak", "blocking": bool, "findings": [...],
    "reasons": [...], "scanned_chars": int}. Only "leak" blocks the network call.
    """
    findings: list[dict[str, Any]] = []
    for source, text in (("system", system or ""), ("user", user or "")):
        findings.extend(_scan(text, source))
    blocking = [f for f in findings if f["severity"] == "leak"]
    suspect = [f for f in findings if f["severity"] == "suspect"]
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
        "scanned_chars": len(system or "") + len(user or ""),
    }
