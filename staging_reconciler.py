"""Data-vs.-instruction splitter, local staging ingestion (Excel/CSV/TSV/Markdown/text),
schema-only metadata privacy, and deterministic DuckDB reconciliation.
Raw data rows are NEVER sent to any LLM.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

from db_engine import MultiDBEngine

try:
    import openpyxl
except Exception:
    openpyxl = None


def _clean_col_name(raw: Any, idx: int, seen: set[str]) -> str:
    base = re.sub(r"[^a-zA-Z0-9]+", "_", str(raw or "").strip().lower()).strip("_")
    if not base or base[0].isdigit():
        base = f"col_{idx + 1}" if not base else f"c_{base}"
    name = base
    n = 2
    while name in seen:
        name = f"{base}_{n}"
        n += 1
    seen.add(name)
    return name


def _parse_date(val: Any) -> date | None:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _parse_number(val: Any) -> tuple[bool, int | float | None]:
    if val is None or isinstance(val, bool):
        return False, None
    if isinstance(val, int):
        return True, val
    if isinstance(val, float):
        return True, val
    s = str(val).strip()
    if not s or s in ("-", "—", "N/A", "null", "NULL", "None"):
        return True, None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    s_clean = re.sub(r"[$€£¥,\s]", "", s)
    if re.fullmatch(r"[+-]?\d+", s_clean):
        num = int(s_clean)
        return True, -num if neg else num
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)", s_clean):
        num_f = float(s_clean)
        return True, -num_f if neg else num_f
    return False, None


SUMMARY_ROW_RE = re.compile(r"^(total(\s+.*)?|grand\s+total(\s+.*)?|subtotal(\s+.*)?|summary|\d+\s+rows?)$", re.I)
SERIAL_COL_RE = re.compile(r"^(s_?no|serial(_?no)?|row_?num(ber)?|idx|index|no|sl_?no)$", re.I)


def _is_summary_row(row: list[Any]) -> bool:
    cells = [str(c or "").strip() for c in row if str(c or "").strip() != ""]
    if not cells:
        return True
    return any(SUMMARY_ROW_RE.match(c) for c in cells[:2]) or (len(cells) == 1 and bool(re.match(r"^\d+\s+rows?$", cells[0], re.I)))


def _normalize_table(raw_headers: list[Any], raw_rows: list[list[Any]]) -> tuple[list[tuple[str, str]], list[list[Any]]]:
    """Clean headers, strip summary/total rows, normalize dates/numbers, and infer DuckDB types."""
    width = max([len(raw_headers)] + [len(r) for r in raw_rows] + [1])
    seen: set[str] = set()
    headers = [_clean_col_name(raw_headers[i] if i < len(raw_headers) else f"col_{i+1}", i, seen) for i in range(width)]

    non_empty_rows = [r for r in raw_rows if not _is_summary_row(r)]
    col_defs: list[tuple[str, str]] = []
    norm_cols: list[list[Any]] = []

    for c_idx, col_name in enumerate(headers):
        col_vals = [r[c_idx] if c_idx < len(r) else None for r in non_empty_rows]
        non_null = [v for v in col_vals if v is not None and str(v).strip() not in ("", "-", "—", "N/A", "null", "NULL", "None")]

        if not non_null:
            col_defs.append((col_name, "VARCHAR"))
            norm_cols.append([None] * len(non_empty_rows))
            continue

        parsed_dates = [_parse_date(v) for v in non_null]
        if all(d is not None for d in parsed_dates):
            col_defs.append((col_name, "DATE"))
            norm_cols.append([_parse_date(v) for v in col_vals])
            continue

        num_checks = [_parse_number(v) for v in col_vals]
        if all(ok for ok, _ in num_checks):
            nums = [val for _, val in num_checks if val is not None]
            is_int = all(isinstance(x, int) for x in nums)
            col_defs.append((col_name, "BIGINT" if is_int else "DOUBLE"))
            norm_cols.append([val for _, val in num_checks])
            continue

        col_defs.append((col_name, "VARCHAR"))
        norm_cols.append([None if v is None or str(v).strip() == "" else str(v).strip() for v in col_vals])

    norm_rows = [[norm_cols[c][r] for c in range(len(col_defs))] for r in range(len(non_empty_rows))]
    return col_defs, norm_rows


def _split_delimited_line(line: str, delim: str) -> list[str]:
    if delim == "|":
        parts = [p.strip() for p in line.strip().strip("|").split("|")]
        return parts
    if delim == "ws":
        return [p.strip() for p in re.split(r"\s{2,}", line.strip())]
    return next(csv.reader([line], delimiter=delim))


def split_instructions_and_data(raw_text: str) -> tuple[str, list[str], list[list[str]]]:
    """Separate pasted tabular data (CSV/TSV/Markdown/space-aligned) from user instruction text."""
    lines = raw_text.splitlines()
    if len(lines) < 3:
        return raw_text.strip(), [], []

    # Detect contiguous block of >=3 lines sharing a consistent delimiter (tab, pipe, comma, or 2+ spaces)
    best_start, best_end, best_delim = -1, -1, ""
    for delim in ("\t", "|", ",", "ws"):
        run_start = -1
        for i, line in enumerate(lines):
            s = line.strip()
            if not s:
                if run_start != -1 and i - run_start >= 3:
                    best_start, best_end, best_delim = run_start, i, delim
                    break
                run_start = -1
                continue
            if delim == "|" and "|" in s and re.fullmatch(r"[\s|:\-]+", s):
                # Markdown separator row
                if run_start != -1:
                    continue
            cols = _split_delimited_line(s, delim)
            if len(cols) >= 2:
                if run_start == -1:
                    run_start = i
            else:
                if run_start != -1 and i - run_start >= 3:
                    best_start, best_end, best_delim = run_start, i, delim
                    break
                run_start = -1
        if best_start == -1 and run_start != -1 and len(lines) - run_start >= 3:
            best_start, best_end, best_delim = run_start, len(lines), delim
        if best_start != -1:
            break

    if best_start == -1:
        return raw_text.strip(), [], []

    data_lines = [l for l in lines[best_start:best_end] if l.strip()]
    # Filter markdown separator lines like |---|---|
    if best_delim == "|":
        data_lines = [l for l in data_lines if not re.fullmatch(r"[\s|:\-]+", l.strip())]
    if len(data_lines) < 2:
        return raw_text.strip(), [], []

    parsed = [_split_delimited_line(l, best_delim) for l in data_lines]
    headers = parsed[0]
    rows = parsed[1:]
    instr_lines = [l for l in (lines[:best_start] + lines[best_end:]) if l.strip()]
    instruction = "\n".join(instr_lines).strip() or "Compare the uploaded report against the database and list discrepancies."
    return instruction, headers, rows


def ingest_tabular_to_staging(
    db_engine: MultiDBEngine,
    headers: list[Any],
    rows: list[list[Any]],
    *,
    table_name: str = "uploaded_report",
    source_name: str = "pasted_report",
    source_type: str = "pasted",
) -> dict[str, Any]:
    col_defs, norm_rows = _normalize_table(headers, rows)
    return db_engine.register_staging_table(table_name, col_defs, norm_rows, source_name=source_name, source_type=source_type)


def ingest_file_to_staging(
    db_engine: MultiDBEngine,
    file_bytes: bytes,
    filename: str,
    *,
    table_name: str | None = None,
) -> dict[str, Any]:
    ext = Path(filename).suffix.lower()
    if not table_name:
        table_name = re.sub(r"[^a-zA-Z0-9_]+", "_", Path(filename).stem.lower()).strip("_") or "uploaded_report"
    if ext in (".xlsx", ".xls"):
        if openpyxl is None:
            raise RuntimeError("openpyxl is required to read Excel files.")
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
        ws = wb.active
        all_rows = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
        non_empty = [r for r in all_rows if any(c is not None and str(c).strip() != "" for c in r)]
        if not non_empty:
            raise ValueError(f"Excel file '{filename}' is empty.")
        return ingest_tabular_to_staging(db_engine, non_empty[0], non_empty[1:], table_name=table_name, source_name=filename, source_type=ext.lstrip("."))

    text = file_bytes.decode("utf-8-sig", errors="replace")
    delim = "\t" if ext == ".tsv" else ","
    parsed = list(csv.reader(io.StringIO(text), delimiter=delim))
    non_empty = [r for r in parsed if any(str(c).strip() != "" for c in r)]
    if not non_empty:
        raise ValueError(f"File '{filename}' contains no rows.")
    return ingest_tabular_to_staging(db_engine, non_empty[0], non_empty[1:], table_name=table_name, source_name=filename, source_type=ext.lstrip(".") or "csv")


def resolve_staged_table_name(db_engine: MultiDBEngine, text: str) -> str | None:
    """Resolve @staging.<name> / staging.<name> or table name from prompt; fall back to most recently staged table."""
    if not db_engine.staging_tables:
        return None
    m = re.search(r"@?staging\.([a-zA-Z0-9_]+)", text, re.I)
    if m and m.group(1) in db_engine.staging_tables:
        return m.group(1)
    for tbl in reversed(list(db_engine.staging_tables.keys())):
        if re.search(rf"\b{re.escape(tbl)}\b", text, re.I):
            return tbl
    return list(db_engine.staging_tables.keys())[-1]


def run_deterministic_reconciliation(
    db_engine: MultiDBEngine,
    instruction_text: str,
    table_name: str = "uploaded_report",
) -> dict[str, Any] | None:
    """Deterministically compare staging.<table_name> against prod ONLY on explicit full report-vs-DB reconciliation asks."""
    if table_name not in db_engine.staging_tables:
        return None

    q = instruction_text.strip()
    # Never hijack short follow-ups, table inspections, or filtered/subset/top-N asks
    if len(q) < 12 or re.search(
        r"\b(only\s+(the\s+)?(missing|duplicate)|top\s+\d+|largest|smallest|exceed|greater\s+than|less\s+than|"
        r"whole\s+table|full\s+(table|report)|inspect\s+|select\s+\*|all\s+rows|\d+\s+(missing|duplicate|mismatch)|"
        r"are\s+you\s+sure|sure\?\?|wdym|whaaat|what\s+the)\b",
        q,
        re.I,
    ):
        return None
    if not re.search(r"\b(compar\w*|reconcil\w*|audit\w*|discrepanc\w*)\b", q, re.I):
        return None
    if not re.search(r"\b(db|database|prod|report|staging|table)\b", q, re.I):
        return None

    info = db_engine.staging_tables[table_name]
    cols = info["columns"]
    col_names = [c["name"] for c in cols]

    # 2. Identify date/key, serial metadata, & metric columns (NEVER pick s_no as metric!)
    date_col = next((c["name"] for c in cols if c["type"] == "DATE" or "date" in c["name"].lower()), None)
    s_no_col = next((c["name"] for c in cols if SERIAL_COL_RE.match(c["name"])), None)
    branch_col = next((c["name"] for c in cols if c["name"].lower() in ("branch_id", "branch_code", "branch_name", "branch")), None)
    num_cols = [
        c["name"] for c in cols
        if c["type"] in ("DOUBLE", "BIGINT")
        and not SERIAL_COL_RE.match(c["name"])
        and c["name"].lower() not in ("branch_id", "product_id", "receipt_id")
    ]

    if not date_col or not num_cols or "agg_daily_branch_kpi" not in db_engine.schema:
        return None

    # Prefer net_sales / total_net_sales / sales / amount over generic numeric columns
    metric_col = next(
        (c for c in num_cols if any(k in c for k in ("net_sales", "net_amt", "gross_sales", "sales", "amount", "revenue"))),
        num_cols[0],
    )
    prod_metric = "net_sales"
    if any(k in metric_col for k in ("gross_sales", "gross_amt")):
        prod_metric = "gross_sales"
    elif "return" in metric_col:
        prod_metric = "return_amt"
    elif "cogs" in metric_col:
        prod_metric = "cogs"
    elif "receipt" in metric_col:
        prod_metric = "receipt_count"
    elif "unit" in metric_col or "qty" in metric_col or "quantity" in metric_col:
        prod_metric = "gross_units"

    s_no_expr = f'CAST("{s_no_col}" AS VARCHAR)' if s_no_col else "'N/A'"
    br_select_rpt = f', CAST("{branch_col}" AS VARCHAR) AS br_key' if branch_col else ""
    br_select_db = f', {"CAST(k.branch_id AS VARCHAR)" if (branch_col and branch_col.lower() == "branch_id") else "b.branch_code"} AS br_key' if branch_col else ""
    br_join_db = "JOIN dim_branch b ON b.branch_id = k.branch_id" if branch_col else ""
    br_group = ", 2" if branch_col else ""
    br_on = "AND LOWER(db.br_key) = LOWER(rpt.br_key)" if branch_col else ""
    br_out = "COALESCE(db.br_key, rpt.br_key) AS branch," if branch_col else ""
    key_partition = "rpt.dt, rpt.br_key" if branch_col else "rpt.dt"

    sql = f"""
WITH rpt_raw AS (
    SELECT
        TRY_CAST("{date_col}" AS DATE) AS dt,
        {s_no_expr} AS s_no,
        ROUND(TRY_CAST("{metric_col}" AS DOUBLE), 2) AS report_value
        {br_select_rpt}
    FROM staging."{table_name}"
    WHERE TRY_CAST("{date_col}" AS DATE) IS NOT NULL
),
rpt AS (
    SELECT
        dt,
        s_no,
        report_value,
        {"br_key," if branch_col else ""}
        COUNT(*) OVER (PARTITION BY {"dt, br_key" if branch_col else "dt"}) AS row_occ
    FROM rpt_raw
),
bounds AS (
    SELECT CAST(MIN(dt) AS DATE) AS min_dt, CAST(MAX(dt) AS DATE) AS max_dt FROM rpt
),
db AS (
    SELECT
        CAST(k.sale_date AS DATE) AS dt
        {br_select_db},
        ROUND(SUM(k.{prod_metric}), 2) AS database_value
    FROM agg_daily_branch_kpi k
    {br_join_db}
    CROSS JOIN bounds
    WHERE CAST(k.sale_date AS DATE) BETWEEN bounds.min_dt AND bounds.max_dt
       OR CAST(k.sale_date AS DATE) IN (SELECT DISTINCT dt FROM rpt)
    GROUP BY 1{br_group}
)
SELECT
    COALESCE(rpt.s_no, 'N/A') AS s_no,
    COALESCE(db.dt, rpt.dt) AS date,
    {br_out}
    db.database_value,
    rpt.report_value,
    ROUND(COALESCE(rpt.report_value, 0) - COALESCE(db.database_value, 0), 2) AS discrepancy_difference_amount,
    CASE
        WHEN rpt.row_occ > 1 THEN 'DUPLICATE_IN_REPORT'
        WHEN db.database_value IS NULL THEN 'MISSING_IN_DB'
        WHEN rpt.dt IS NULL THEN 'MISSING_IN_REPORT'
        WHEN ABS(COALESCE(rpt.report_value, 0) - COALESCE(db.database_value, 0)) > 0.01 THEN 'DISCREPANCY'
        ELSE 'MATCH'
    END AS status,
    CASE
        WHEN rpt.row_occ > 1 THEN 'duplicate_candidate'
        WHEN db.database_value IS NULL THEN 'missing_in_db'
        WHEN rpt.dt IS NULL THEN 'missing_in_report'
        WHEN ABS(COALESCE(rpt.report_value, 0) - COALESCE(db.database_value, 0)) <= 1.0 THEN 'minor_rounding'
        ELSE 'amount_variance'
    END AS anomaly_hint
FROM db
FULL OUTER JOIN rpt ON db.dt = rpt.dt {br_on}
WHERE rpt.row_occ > 1
   OR db.database_value IS NULL
   OR rpt.dt IS NULL
   OR ABS(COALESCE(rpt.report_value, 0) - COALESCE(db.database_value, 0)) > 0.01
ORDER BY date, s_no
""".strip()

    ok, safe_sql, out_cols, out_rows, err = db_engine.guardrail_and_execute(sql)
    if not ok:
        return {"ok": False, "error": err, "sql": safe_sql}

    status_idx = out_cols.index("status") if "status" in out_cols else -2
    dup_count = sum(1 for r in out_rows if r[status_idx] == "DUPLICATE_IN_REPORT")
    filtered_rows = out_rows
    if re.search(r"\bmissing\b", instruction_text, re.I) and not re.search(r"\b(discrepanc|all|compar|reconcil)\b", instruction_text, re.I):
        filtered_rows = [r for r in out_rows if r[status_idx] in ("MISSING_IN_REPORT", "MISSING_IN_DB")]
    elif re.search(r"\bduplicate", instruction_text, re.I) and not re.search(r"\b(discrepanc|all|compar|reconcil)\b", instruction_text, re.I):
        filtered_rows = [r for r in out_rows if r[status_idx] == "DUPLICATE_IN_REPORT"]

    total_matches = len(filtered_rows)
    req_limit: int | None = None
    m_num = re.search(
        r"\b(?:only\s+|first\s+|top\s+|the\s+|show\s+|give\s+me\s+)?(\d+)\s+(?:missing|discrepanc|duplicate|entr|row|item|differenc)",
        instruction_text,
        re.I,
    )
    if not m_num:
        m_num = re.search(r"\bonly\s+(\d+)\b", instruction_text, re.I)
    if m_num:
        req_limit = max(1, int(m_num.group(1)))

    count_note = ""
    display_rows = filtered_rows
    if req_limit is not None:
        if total_matches < req_limit:
            count_note = f"Found {total_matches} matching row(s) (fewer than the {req_limit} requested)."
        elif total_matches > req_limit:
            display_rows = filtered_rows[:req_limit]
            count_note = f"Showing {req_limit} of {total_matches} total matches."
        else:
            count_note = f"Found exact match: {total_matches} row(s)."

    return {
        "ok": True,
        "sql": safe_sql,
        "columns": out_cols,
        "rows": display_rows,
        "total_matches": total_matches,
        "requested_limit": req_limit,
        "count_note": count_note,
        "duplicate_rows": dup_count,
        "report_rows": info["row_count"],
        "metric_compared": f"{metric_col} vs {prod_metric}",
    }
