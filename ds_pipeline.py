"""6-Step Data Science & ML Forecasting Pipeline in isolated DuckDB `staging` schema
+ structured chart payload builder. Zero raw data rows are ever sent to external LLMs.

Forecasting model
-----------------
`_fit_core()` fits a **damped-trend Holt model on weekday-deseasonalised daily
values**, which is stable for multi-step horizon extrapolation (unlike a lag-1
recursive regression, which feeds its own predictions back as features and
diverges). Series are de-spiked with a rolling median/MAD filter before fitting,
so a handful of outlier days cannot drag the level/trend, while accuracy is
always reported against the *true* (unfiltered) actual values.

`_fit_series_model()` additionally runs a holdout backtest (last N days held out,
model refit on the remainder) so the UI can report honest out-of-sample accuracy
instead of only an in-sample R².
"""
from __future__ import annotations

import calendar
import math
import re
from datetime import date, datetime, timedelta
from typing import Any

from db_engine import MultiDBEngine, quote_ident

MONTH_MAP = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTH_MAP.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})

# "next two months" must behave exactly like "next 2 months"
_WORD_NUM = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "eighteen": 18, "twenty-four": 24,
}
_WORD_NUM_RE = re.compile(
    rf"\b({'|'.join(sorted(_WORD_NUM, key=len, reverse=True))})\s+(?=(day|week|month|quarter|year)s?\b)"
)


def _normalise_word_numbers(text: str) -> str:
    return _WORD_NUM_RE.sub(lambda m: f"{_WORD_NUM[m.group(1)]} ", text)

# Metric columns that are identifiers / non-measures (never a training target)
_ID_COL_RE = re.compile(r"(^id$|_id$|^s_?no$|_no$|^no$|^index$|^row_?num$|^rank$|^code$|_code$)", re.I)
_TEMPORAL_HINT_RE = re.compile(r"(date|datetime|timestamp|^dt$|_dt$|^day$|^month$|^week$|^year$|period|time)", re.I)
_INTERVAL_COL_RE = re.compile(r"(lower|upper|_ci$|ci_low|ci_high|confidence|std_?dev|variance)", re.I)
_DASHED_COL_RE = re.compile(r"(fitted|forecast|predict|project|trend|lower|upper)", re.I)

# Preferred measure names for a staged report (first match wins)
_METRIC_PREFERENCE = (
    "total_net_sales", "net_sales", "gross_sales", "sales", "revenue",
    "amount", "amt", "total", "value", "gross_units", "units", "qty",
    "quantity", "receipt_count", "cogs",
)
# Preferred date-column names for a staged report
_DATE_PREFERENCE = ("sale_date", "sales_date", "date", "dt", "business_date", "report_date", "day", "period")


def is_ds_followup_request(text: str, history: list[dict[str, Any]] | None = None) -> bool:
    """True ONLY when this turn is an explicit horizon change on a forecast the assistant just produced."""
    if not history:
        return False
    last = history[-1]
    if str(last.get("executed_model") or "") != "ds_pipeline_ols":
        return False
    q = _normalise_word_numbers(text.lower())
    if re.search(r"\b(compar\w*|difference|each\s+day|each\s+month|plot|graph|why|explain|show|list)\b", q):
        return False
    return bool(re.search(r"\b(?:next|coming|following|another|for\s+(?:the\s+)?next)\s+\d+\s+(day|week|month|quarter|year)s?\b", q))


def is_growth_question(text: str) -> bool:
    """True for "are sales growing?" style questions best answered by a small aggregate."""
    q = text.lower()
    if not re.search(r"\b(grow\w*|declin\w*|trend\w*|increas\w*|decreas\w*|up or down|momentum|flat)\b", q):
        return False
    if not re.search(r"\b(sales?|revenue|forecast|business)\b", q):
        return False
    # Entity breakdowns and chart requests belong to normal SQL
    if re.search(r"\b(product|products|branch|branches|store|stores|region|category|customer|staff|plot|chart|graph|list|show)\b", q):
        return False
    return True


def is_ds_prediction_request(text: str) -> bool:
    """True for a forecast request, even when it also asks for an explanation.

    Gate order matters for consistency: a stated horizon ("next 30 days") wins over the
    diagnostic keyword list, so "predict the next 30 days … and explain the trend" is not
    silently demoted to a chat/SQL answer. Genuine follow-up analysis of an existing
    forecast ("why is it low?", "query staging.…", "compare June and July") still is not a
    prediction request.
    """
    q = text.strip()
    if not re.search(r"\b(predict\w*|forecast\w*|project\s+next|run\s+ml|train\s+model)\b", q, re.I):
        return False
    if re.search(
        r"\b(why\b|wrong\b|show\s+all|list\s+all|by\s+month|from\s+staging\.|query\s+staging\.|inspect\b|coinciding)\b",
        q,
        re.I,
    ):
        return False
    if re.search(
        r"\b(?:next|coming|following|another|for\s+the\s+next|upcoming)\s+\d+\s+(?:day|week|month|quarter|year)s?\b",
        q,
        re.I,
    ):
        return True
    if re.search(r"\b(compar\w*|difference\b)", q, re.I):
        return False
    return True


def wants_chart(text: str) -> bool:
    return bool(re.search(r"\b(plot|chart|graph|visuali[sz]e|trend|forecast|predict)\b", text, re.I))


def is_stockout_risk_request(text: str) -> bool:
    q = text.strip()
    if re.search(r"\b(why\b|explain\s+why|how\s+is\s+it\s+calculated|already\s+stocked\s+out|out\s+of\s+stock\s+count)\b", q, re.I):
        return False
    return bool(
        re.search(
            r"\b(stock\s*out\s*risk|stockout\s*risk|risk\s+of\s+stock\s*out|days\s+(?:of\s+)?(?:inventory|supply|stock)\s+remaining)\b",
            q,
            re.I,
        )
    )


DEFAULT_LEAD_TIME_DAYS = 3
_RISK_LIMIT_DEFAULT = 100
_RISK_LIMIT_MAX = 500

_ORDERS_TABLE_HINTS = re.compile(r"(purchase|\bpo\b|_po_|order|inbound|in_transit|shipment|delivery|replenish)", re.I)
_ORDER_QTY_COLS = ("quantity", "qty", "units", "ordered_qty", "open_qty", "open_quantity", "qty_ordered", "quantity_open")
_ORDER_ETA_COLS = (
    "expected_date", "expected_arrival", "expected_delivery", "eta", "delivery_date",
    "arrival_date", "due_date", "promised_date", "ship_date", "arrive_date",
)
_ORDER_PRODUCT_COLS = ("product_id", "sku", "item_id", "product", "item")
_ORDER_BRANCH_COLS = ("branch_id", "store_id", "location_id", "branch", "store")


def _detect_open_orders(db_engine: MultiDBEngine) -> dict[str, Any] | None:
    """Find a table that holds ordered-but-not-yet-delivered stock, if the workspace has one.

    The days-of-cover formula can only see stock. Without this table it cannot know that a
    delivery is already on its way, which is exactly what decides the top of a risk list.
    """
    for tbl, info in db_engine.schema.items():
        if tbl.startswith("staging."):
            continue
        cols = {c["name"].lower(): c["name"] for c in (info.get("columns") or [])}
        if not cols or not _ORDERS_TABLE_HINTS.search(tbl):
            continue
        qty = next((cols[c] for c in _ORDER_QTY_COLS if c in cols), None)
        eta = next((cols[c] for c in _ORDER_ETA_COLS if c in cols), None)
        prod = next((cols[c] for c in _ORDER_PRODUCT_COLS if c in cols), None)
        if not (qty and eta and prod):
            continue
        branch = next((cols[c] for c in _ORDER_BRANCH_COLS if c in cols), None)
        return {"table": tbl, "qty": qty, "eta": eta, "product": prod, "branch": branch}
    return None


def _count_zero_stock(db_engine: MultiDBEngine, product_only_grain: bool) -> int:
    """Count pairs already at zero stock at the latest snapshot (they are not a forecast)."""
    key = "product_id" if product_only_grain else "branch_id, product_id"
    sql = f"""
SELECT COUNT(*) AS n FROM (
    SELECT {key}, SUM(stock_on_hand) AS stock
    FROM fact_inventory_daily
    WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM fact_inventory_daily)
    GROUP BY {key}
    HAVING SUM(stock_on_hand) <= 0
)
""".strip()
    ok, _sql, _cols, rows, _err = db_engine.guardrail_and_execute(sql)
    if not ok or not rows:
        return 0
    return int(rows[0][0] or 0)


def _stock_follows_sales(db_engine: MultiDBEngine, has_return_flag: bool) -> float | None:
    """Correlation between the daily drop in stock and the quantity sold that day.

    Real inventory moves down when it sells. If this number sits near zero, the stock column
    is not driven by the sales column, and days of cover is a guess about a number that does
    not follow the sales it was divided by. The answer must say so instead of sounding sure.
    """
    ret = "AND is_return = FALSE" if has_return_flag else ""
    sql = f"""
WITH inv AS (
    SELECT snapshot_date, branch_id, product_id, stock_on_hand,
           LAG(stock_on_hand) OVER (PARTITION BY branch_id, product_id ORDER BY snapshot_date) AS prev
    FROM fact_inventory_daily
    WHERE snapshot_date >= (SELECT MAX(snapshot_date) - INTERVAL 60 DAY FROM fact_inventory_daily)
),
sal AS (
    SELECT sale_date, branch_id, product_id, SUM(quantity) AS qty
    FROM fact_sales_line
    WHERE sale_date >= (SELECT MAX(snapshot_date) - INTERVAL 60 DAY FROM fact_inventory_daily) {ret}
    GROUP BY sale_date, branch_id, product_id
)
SELECT COUNT(*) AS n, CORR(i.prev - i.stock_on_hand, COALESCE(s.qty, 0)) AS c
FROM inv AS i
LEFT JOIN sal AS s
       ON s.sale_date = i.snapshot_date
      AND s.branch_id = i.branch_id
      AND s.product_id = i.product_id
WHERE i.prev IS NOT NULL
""".strip()
    ok, _sql, _cols, rows, _err = db_engine.guardrail_and_execute(sql)
    if not ok or not rows or not rows[0]:
        return None
    n, c = rows[0][0], rows[0][1]
    if not n or n < 200 or c is None:
        return None
    return float(c)


def _build_stockout_sql(
    *,
    win_days: int,
    limit_n: int,
    lead_days: int,
    orders: dict[str, Any] | None,
    product_only_grain: bool,
    has_return_flag: bool,
) -> str:
    """Build the risk query for one grain, with optional inbound orders.

    Design rules:
      - never drop a pair: LEFT JOINs keep zero-stock pairs and pairs with no sales,
      - never divide by zero: a pair without any sales gets a NULL rate and a status,
      - days = (stock + incoming) / rate, computed unrounded before rounding for display,
      - rate falls back to the whole loaded history when the window has no sales,
    """
    ret = "sl.is_return = FALSE AND" if has_return_flag else ""

    if product_only_grain:
        inv = """inv AS (
    SELECT fi.product_id,
           SUM(fi.stock_on_hand) AS stock_on_hand,
           MAX(fi.reorder_point) AS reorder_point
    FROM fact_inventory_daily AS fi, snap
    WHERE fi.snapshot_date = snap.d AND fi.stock_on_hand IS NOT NULL
    GROUP BY fi.product_id
),"""
        vel = f"""vel AS (
    SELECT sl.product_id,
           SUM(CASE WHEN {ret} sl.sale_date > sale.d - INTERVAL '{win_days}' DAY THEN sl.quantity ELSE 0 END) AS recent_qty,
           SUM(CASE WHEN {ret} sl.sale_date <= sale.d THEN sl.quantity ELSE 0 END) AS long_qty
    FROM fact_sales_line AS sl, sale
    GROUP BY sl.product_id
),"""
        branch_cols = ""
        branch_join = ""
    else:
        inv = """inv AS (
    SELECT fi.branch_id, fi.product_id,
           SUM(fi.stock_on_hand) AS stock_on_hand,
           MAX(fi.reorder_point) AS reorder_point
    FROM fact_inventory_daily AS fi, snap
    WHERE fi.snapshot_date = snap.d AND fi.stock_on_hand IS NOT NULL
    GROUP BY fi.branch_id, fi.product_id
),"""
        vel = f"""vel AS (
    SELECT sl.branch_id, sl.product_id,
           SUM(CASE WHEN {ret} sl.sale_date > sale.d - INTERVAL '{win_days}' DAY THEN sl.quantity ELSE 0 END) AS recent_qty,
           SUM(CASE WHEN {ret} sl.sale_date <= sale.d THEN sl.quantity ELSE 0 END) AS long_qty
    FROM fact_sales_line AS sl, sale
    GROUP BY sl.branch_id, sl.product_id
),"""
        branch_cols = "s.branch_id, b.branch_code, b.branch_name,\n       "
        branch_join = "\nLEFT JOIN dim_branch AS b ON s.branch_id = b.branch_id"

    inv_cols = "i.product_id" if product_only_grain else "i.branch_id, i.product_id"
    sel_keys = "r.product_id" if product_only_grain else "r.branch_id, r.product_id"

    if orders:
        q = quote_ident(orders["qty"])
        e = quote_ident(orders["eta"])
        p = quote_ident(orders["product"])
        b = quote_ident(orders["branch"]) if orders.get("branch") else "NULL"
        in_sel = "product_id" if product_only_grain else "branch_id, product_id"
        inbound_cte = f"""
open_raw AS (
    SELECT {b} AS branch_id,
           {p} AS product_id,
           TRY_CAST({e} AS DATE) AS eta,
           COALESCE(TRY_CAST({q} AS DOUBLE), 0) AS qty
    FROM {quote_ident(orders['table'])}
),
inbound AS (
    SELECT {in_sel}, MIN(eta) AS eta, SUM(qty) AS inbound_qty
    FROM open_raw
    WHERE eta >= (SELECT d FROM snap) AND qty > 0
    GROUP BY {in_sel}
),"""
        on = "r.product_id = ob.product_id" if product_only_grain else (
            "r.branch_id = ob.branch_id AND r.product_id = ob.product_id"
        )
        inbound_join = f"\nLEFT JOIN inbound AS ob ON {on}"
        # A delivery that lands after the stock is gone does not prevent the stockout, so it
        # must not extend the days of cover. Only an arrival inside the cover window counts,
        # and then the remaining cover is recomputed once from the delivered quantity.
        days_expr = """CASE
           WHEN r.avg_daily_sales IS NULL THEN NULL
           WHEN ob.eta IS NULL THEN r.stock_on_hand / r.avg_daily_sales
           WHEN DATE_DIFF('day', (SELECT d FROM snap), ob.eta) >= r.stock_on_hand / r.avg_daily_sales
               THEN r.stock_on_hand / r.avg_daily_sales
           ELSE DATE_DIFF('day', (SELECT d FROM snap), ob.eta)
                + (r.stock_on_hand - r.avg_daily_sales * DATE_DIFF('day', (SELECT d FROM snap), ob.eta)
                   + ob.inbound_qty) / r.avg_daily_sales
       END"""
        inbound_expr = "COALESCE(ob.inbound_qty, 0)"
        eta_expr = "ob.eta"
    else:
        inbound_cte = ""
        inbound_join = ""
        days_expr = "CASE WHEN r.avg_daily_sales > 0 THEN r.stock_on_hand / r.avg_daily_sales END"
        inbound_expr = "0"
        eta_expr = "CAST(NULL AS DATE)"

    return f"""
WITH snap AS (
    SELECT MAX(snapshot_date) AS d FROM fact_inventory_daily
),
sale AS (
    SELECT MAX(sale_date) AS d FROM fact_sales_line
),
{inv}
{vel}{inbound_cte}
rate AS (
    SELECT {inv_cols}, i.stock_on_hand, i.reorder_point,
           COALESCE(v.recent_qty, 0) AS recent_qty,
           CASE WHEN COALESCE(v.recent_qty, 0) > 0 THEN v.recent_qty / {float(win_days)}
                WHEN COALESCE(v.long_qty, 0) > 0 THEN v.long_qty / 90.0
                ELSE NULL END AS avg_daily_sales
    FROM inv AS i
    LEFT JOIN vel AS v ON i.product_id = v.product_id{' AND i.branch_id = v.branch_id' if not product_only_grain else ''}
),
scored AS (
    SELECT {sel_keys}, r.stock_on_hand, r.reorder_point, r.recent_qty,
           {inbound_expr} AS inbound_qty,
           {eta_expr} AS next_delivery_date,
           r.avg_daily_sales,
           {days_expr} AS estimated_days_remaining
    FROM rate AS r{inbound_join}
)
SELECT
    {branch_cols}s.product_id,
    p.sku,
    p.product_name,
    s.stock_on_hand,
    s.inbound_qty,
    s.next_delivery_date,
    s.reorder_point,
    ROUND(s.avg_daily_sales, 2) AS avg_daily_sales,
    ROUND(s.estimated_days_remaining, 1) AS estimated_days_remaining,
    CASE
        WHEN s.stock_on_hand <= 0 THEN 'OUT_OF_STOCK'
        WHEN s.recent_qty = 0 AND s.estimated_days_remaining IS NULL THEN 'NO_SALES'
        WHEN s.recent_qty = 0 THEN 'NO_RECENT_SALES'
        WHEN s.estimated_days_remaining IS NULL THEN 'NO_RATE'
        WHEN s.estimated_days_remaining <= {int(lead_days)} THEN 'RUNS_OUT_BEFORE_LEAD_TIME'
        WHEN s.estimated_days_remaining <= {int(lead_days) + 7} THEN 'CRITICAL'
        WHEN s.estimated_days_remaining <= {int(lead_days) + 18} THEN 'WATCH'
        ELSE 'OK'
    END AS risk_status
FROM scored AS s
LEFT JOIN dim_product AS p ON s.product_id = p.product_id{branch_join}
WHERE s.stock_on_hand > 0
ORDER BY
    CASE WHEN s.stock_on_hand <= 0 THEN 0 ELSE 1 END,
    s.estimated_days_remaining ASC NULLS LAST,
    s.stock_on_hand ASC
LIMIT {limit_n}
""".strip()


def run_deterministic_stockout_risk(db_engine: MultiDBEngine, request_text: str) -> dict[str, Any]:
    """Score stockout risk per pair: days of cover, incoming deliveries, and an honest status.

    Unlike a plain `stock / average_daily_sales`, this keeps every pair in the answer:
    pairs already at zero get status OUT_OF_STOCK, pairs with no recent sale get
    NO_RECENT_SALES (rate taken from the whole history), and a detected open-order table
    adds deliveries that are already on their way.
    """
    needed = {"fact_inventory_daily", "fact_sales_line", "dim_branch", "dim_product"}
    missing = sorted(needed - set(db_engine.schema.keys()))
    if missing:
        return {
            "ok": False,
            "error": "Required tables are not loaded: " + ", ".join(missing) + ".",
            "notes": ["Missing tables: " + ", ".join(missing) + "."],
        }

    required_cols = {
        "fact_inventory_daily": ("snapshot_date", "branch_id", "product_id", "stock_on_hand"),
        "fact_sales_line": ("sale_date", "branch_id", "product_id", "quantity"),
    }
    for tbl, cols in required_cols.items():
        have = {c["name"].lower() for c in (db_engine.schema.get(tbl, {}).get("columns") or [])}
        absent = [c for c in cols if c not in have]
        if have and absent:
            return {
                "ok": False,
                "error": f"Table {tbl} is missing column(s): {', '.join(absent)}.",
                "notes": [f"Table {tbl} has columns: {', '.join(sorted(have))}."],
            }

    m_lim = re.search(r"\b(?:top|limit|first)\s+(\d+)\b", request_text, re.I)
    limit_n = min(_RISK_LIMIT_MAX, max(1, int(m_lim.group(1)))) if m_lim else _RISK_LIMIT_DEFAULT

    m_days = re.search(r"\b(\d+)\s*[- ]?day", request_text, re.I)
    win_days = min(90, max(1, int(m_days.group(1)))) if m_days else 14

    m_lead = re.search(r"lead\s*time\s*(?:of|is|=|:)?\s*(\d+)\s*day", request_text, re.I)
    lead_days = min(60, max(0, int(m_lead.group(1)))) if m_lead else DEFAULT_LEAD_TIME_DAYS

    q_low = request_text.lower()
    product_only_grain = bool(re.search(r"\bbrand\b", q_low) and not re.search(r"\bbranch\b|\bstore\b", q_low))

    sales_cols = {c["name"].lower() for c in (db_engine.schema.get("fact_sales_line", {}).get("columns") or [])}
    has_return_flag = ("is_return" in sales_cols) if sales_cols else True
    orders = _detect_open_orders(db_engine)
    sql = _build_stockout_sql(
        win_days=win_days,
        limit_n=limit_n,
        lead_days=lead_days,
        orders=orders,
        product_only_grain=product_only_grain,
        has_return_flag=has_return_flag,
    )
    grain_label = (
        "brand + product (company-wide stock ÷ company-wide velocity)"
        if product_only_grain
        else "branch + product (branch stock ÷ branch velocity)"
    )

    ok, safe_sql, cols, rows, err = db_engine.guardrail_and_execute(sql)
    if not ok:
        return {"ok": False, "error": err, "sql": safe_sql, "notes": []}

    i_status = cols.index("risk_status") if "risk_status" in cols else len(cols) - 1
    n_quiet = sum(1 for r in rows if str(r[i_status]) in ("NO_RECENT_SALES", "NO_SALES"))
    n_out = _count_zero_stock(db_engine, product_only_grain)
    n_soon = sum(1 for r in rows if str(r[i_status]) == "RUNS_OUT_BEFORE_LEAD_TIME")
    n_crit = sum(1 for r in rows if str(r[i_status]) == "CRITICAL")

    notes: list[str] = []
    if orders:
        notes.append(
            f"Incoming deliveries were included from {orders['table']} "
            f"({orders['qty']} by {orders['eta']}), so days of cover counts stock plus stock on the way."
        )
    else:
        notes.append(
            "No open-order table was found, so incoming deliveries are not in this score. "
            "A delivery already on its way will look like it does not exist."
        )
    notes.append(f"Lead time assumed {lead_days} day(s); ask with 'lead time of N days' to change it.")
    if n_out:
        notes.append(
            f"{n_out} pair(s) are already at zero stock. They are not in this list: they need a "
            "restock now, not a forecast."
        )
    if n_quiet:
        notes.append(f"{n_quiet} pair(s) sold nothing in the window; their rate uses the full history instead of being dropped.")
    if n_soon:
        notes.append(f"{n_soon} pair(s) run out before a new order could arrive (status RUNS_OUT_BEFORE_LEAD_TIME).")
    corr = _stock_follows_sales(db_engine, has_return_flag)
    if corr is not None and abs(corr) < 0.1:
        notes.append(
            f"Stock in this file does not follow sales (correlation {corr:+.2f} between the daily stock "
            "change and the quantity sold). Days of cover is then a rough guess, not a forecast. Check "
            "that the snapshots hold closing stock and cover the same days as the sales."
        )
    if not n_out and not n_soon and not n_crit:
        notes.append("No pair is inside its lead time right now.")

    return {
        "ok": True,
        "sql": safe_sql,
        "columns": cols,
        "rows": rows,
        "grain": grain_label,
        "window_days": win_days,
        "lead_time_days": lead_days,
        "has_open_orders": bool(orders),
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Chart payloads
# ---------------------------------------------------------------------------

def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _looks_temporal_name(name: str) -> bool:
    return bool(_TEMPORAL_HINT_RE.search(name or ""))


def _as_date_str(v: Any) -> str | None:
    """Normalise a date-ish cell to YYYY-MM-DD (or YYYY-MM for month buckets)."""
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, str):
        s = v.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}([ T].*)?", s):
            return s[:10]
        if re.fullmatch(r"\d{4}-\d{2}", s):
            return s
    return None


def build_chart_from_results(
    cols: list[str],
    rows: list[list[Any]],
    *,
    title: str = "Query Chart",
    prefer_type: str = "line",
) -> dict[str, Any] | None:
    """Convert tabular query results into a readable structured chart payload.

    Column roles are resolved in this order:
      1. x-axis  = a real temporal column, else a low-cardinality categorical
                   column, else the first non-numeric column.
      2. series  = numeric measure columns, excluding identifiers, interval
                   bounds (lower/upper/CI) and all-null columns.

    A chart of IDs on the x-axis against four unrelated numeric columns (the old
    behaviour) is unreadable, so identifiers are never used as a measure and the
    x-axis prefers dates when the result set has them.
    """
    if not cols or not rows or len(rows) < 2:
        return None

    sample = rows[:400]
    n_cols = len(cols)
    temporal_idx: int | None = None
    text_cols: list[tuple[int, int]] = []      # (index, distinct count)
    num_idxs: list[int] = []
    col_dates: dict[int, list[str | None]] = {}

    for c in range(n_cols):
        vals = [r[c] if c < len(r) else None for r in sample]
        non_null = [v for v in vals if v is not None]
        if not non_null:
            continue
        num_share = sum(1 for v in non_null if _is_num(v)) / len(non_null)
        if num_share >= 0.8:
            num_idxs.append(c)
            continue
        dates = [_as_date_str(v) for v in non_null]
        if all(d is not None for d in dates) and len(dates) == len(non_null):
            if temporal_idx is None:
                temporal_idx = c
            col_dates[c] = [_as_date_str(r[c]) if c < len(r) else None for r in sample]
            continue
        text_cols.append((c, len({str(v) for v in non_null})))

    label_idx: int | None = None
    if temporal_idx is not None:
        label_idx = temporal_idx
    elif text_cols:
        # Prefer a genuine grouping column (2..80 values), then the lowest cardinality
        grouping = [c for c, k in text_cols if 2 <= k <= 80]
        pool = grouping or text_cols
        label_idx = min(pool, key=lambda t: t[1])[0]
    elif num_idxs:
        label_idx = num_idxs.pop(0)

    if label_idx is None or not num_idxs:
        return None

    # Measures: drop identifiers and interval bounds, keep at most 3
    measures = [c for c in num_idxs if not _ID_COL_RE.search(cols[c] or "")]
    if not measures:
        return None
    bounded = [c for c in measures if _INTERVAL_COL_RE.search(cols[c] or "")]
    if bounded and len(measures) - len(bounded) >= 1:
        measures = [c for c in measures if c not in bounded]
    measures = measures[:3]

    # Auto-pivot when 1 measure + a low-cardinality category column (e.g., month_name = 'June' | 'July')
    cat_cols = [c for c, k in text_cols if c != label_idx and 2 <= k <= 6]
    if len(measures) == 1 and cat_cols:
        cat_idx = cat_cols[0]
        val_idx = measures[0]
        cats = list(dict.fromkeys(str(r[cat_idx]) for r in rows if r[cat_idx] is not None))
        pivoted: dict[str, dict[str, float | None]] = {}
        for r in rows:
            raw_lbl = r[label_idx]
            lbl = _as_date_str(raw_lbl) or ("" if raw_lbl is None else str(raw_lbl))
            cval = str(r[cat_idx]) if r[cat_idx] is not None else ""
            v = round(float(r[val_idx]), 2) if (val_idx < len(r) and _is_num(r[val_idx])) else None
            pivoted.setdefault(lbl, {})[cval] = v
        labels = sorted(pivoted.keys()) if label_idx in col_dates else list(pivoted.keys())
        series = [{"name": c, "data": [pivoted[label].get(c) for label in labels]} for c in cats]
        x_key = cols[label_idx]
        data_objs = [{x_key: label, **{s["name"]: s["data"][i] for s in series}} for i, label in enumerate(labels)]
        return {
            "type": "line" if label_idx in col_dates else prefer_type,
            "title": title,
            "xKey": x_key,
            "x_label": x_key,
            "labels": labels,
            "series": series,
            "data": data_objs,
        }

    is_temporal = label_idx in col_dates
    ordered = rows
    if is_temporal:
        labels_all = [str(_as_date_str(r[label_idx]) or "") for r in rows]
        if len(labels_all) == len(set(labels_all)):
            ordered = sorted(rows, key=lambda r: str(_as_date_str(r[label_idx]) or ""))

    labels: list[str] = []
    series_data: dict[int, list[float | None]] = {c: [] for c in measures}
    for r in ordered:
        raw_label = r[label_idx]
        lbl = (_as_date_str(raw_label) or ("" if raw_label is None else str(raw_label)))
        labels.append(lbl)
        for c in measures:
            v = r[c] if c < len(r) else None
            series_data[c].append(round(float(v), 2) if _is_num(v) else None)

    series = [{"name": cols[c], "data": series_data[c]} for c in measures]

    chart_type = prefer_type
    if is_temporal:
        chart_type = "line"
    elif len(labels) <= 24 and prefer_type == "line":
        chart_type = "bar"

    x_key = cols[label_idx]
    data_objs = [
        {x_key: labels[i], **{s["name"]: s["data"][i] for s in series}}
        for i in range(len(labels))
    ]
    return {
        "type": chart_type,
        "title": title,
        "xKey": x_key,
        "x_label": x_key,
        "labels": labels,
        "series": series,
        "data": data_objs,
    }


def _forecast_chart(
    *,
    metric: str,
    labels: list[str],
    actual: list[float | None],
    fitted: list[float | None],
    forecast: list[float | None],
    forecast_start_index: int | None,
    title: str,
    lower: list[float | None] | None = None,
    upper: list[float | None] | None = None,
    rolling: list[float | None] | None = None,
) -> dict[str, Any]:
    """Actual history + in-sample fit + future forecast, aligned on one calendar."""
    series = [
        {"name": f"Actual ({metric})", "data": actual},
        {"name": f"Fitted ({metric})", "data": fitted},
        {"name": f"Forecast ({metric})", "data": forecast},
    ]
    if rolling and any(v is not None for v in rolling):
        # A 7-day mean of the actuals makes the underlying direction readable even
        # when day-to-day noise is as large as the trend.
        series.append({"name": f"7-day avg ({metric})", "data": rolling})
    data_objs = [
        {name: vals[i] for name, vals in (
            ("Actual", actual), ("Fitted", fitted), ("Forecast", forecast),
        )}
        for i in range(len(labels))
    ]
    if rolling:
        for i in range(len(data_objs)):
            data_objs[i]["7-day avg"] = rolling[i] if i < len(rolling) else None
    return {
        "type": "line",
        "title": title,
        "xKey": "date",
        "x_label": "Date",
        "labels": labels,
        "series": series,
        "data": data_objs,
        "forecast_start_index": forecast_start_index,
        "band_lower": lower or [],
        "band_upper": upper or [],
        "history_points": sum(1 for v in actual if v is not None),
        "forecast_points": sum(1 for v in forecast if v is not None),
    }


# ---------------------------------------------------------------------------
# Forecast window / horizon parsing
# ---------------------------------------------------------------------------

def _parse_forecast_window(request_text: str, last_actual_dt: date) -> tuple[int, date | None, date | None, int]:
    """Parse explicit horizons, relative back/forward windows, and calendar periods.
    Returns (horizon_days_from_last_actual, filter_start_dt, filter_end_dt, chart_back_days).
    """
    q = _normalise_word_numbers(request_text.lower())

    # 1. Relative back-to-forward window: "from 10 days ago to 10 days in future" / "3 months back to 3 months forward"
    m_rel = re.search(
        r"(\d+)\s+(day|week|month)s?\s+(?:ago|back)\s+to\s+(\d+)\s+(day|week|month)s?\s+(?:in\s+(?:the\s+)?future|forward|ahead)",
        q,
    )
    if m_rel:
        b_n, b_unit = int(m_rel.group(1)), m_rel.group(2)
        f_n, f_unit = int(m_rel.group(3)), m_rel.group(4)
        mult = {"day": 1, "week": 7, "month": 30}
        back_days = b_n * mult[b_unit]
        fwd_days = f_n * mult[f_unit]
        today = date.today()
        anchor_end = max(last_actual_dt + timedelta(days=1), today + timedelta(days=fwd_days))
        horizon = min(366, max(1, (anchor_end - last_actual_dt).days))
        start_dt = today - timedelta(days=back_days)
        return horizon, start_dt, anchor_end, max(30, back_days)

    # 2. Explicit numeric horizon: "next 14 days" / "for 6 weeks" / "upcoming 7 days"
    m_next = re.search(r"\b(?:next|for|following|upcoming)\s+(\d+)\s+(day|week|month|quarter|year)s?\b", q)
    if m_next:
        n_val, unit = int(m_next.group(1)), m_next.group(2)
        days = n_val * {"day": 1, "week": 7, "month": 30, "quarter": 91, "year": 365}[unit]
        horizon = min(366, max(1, days))
        return horizon, last_actual_dt + timedelta(days=1), last_actual_dt + timedelta(days=horizon), max(30, min(90, horizon))

    # 3. Explicit calendar month: "March", "April next year", "March 2027"
    # Guard ambiguous English verbs ("may", "march") unless capitalized or in explicit month context.
    month_pat = "|".join(sorted(MONTH_MAP.keys(), key=len, reverse=True))
    m_cal = re.search(rf"\b({month_pat})\b(?:\s+(?:(next\s+year)|(\d{{4}})))?", q)
    if m_cal and not re.search(r"\bnext\s+\d+", q):
        mon_word = m_cal.group(1)
        is_ambig = mon_word in ("may", "march")
        has_ctx = bool(
            m_cal.group(2)
            or m_cal.group(3)
            or re.search(rf"\b(?:in|for|during|of|through|until|month\s+of|next|this|coming)\s+{mon_word}\b", q)
            or re.search(rf"\b{mon_word.capitalize()}\b", request_text)
        )
        if not is_ambig or has_ctx:
            mon = MONTH_MAP[mon_word]
            if m_cal.group(3):
                yr = int(m_cal.group(3))
            elif m_cal.group(2):
                yr = last_actual_dt.year + 1
            else:
                yr = last_actual_dt.year if mon >= last_actual_dt.month else last_actual_dt.year + 1
            last_dom = calendar.monthrange(yr, mon)[1]
            t_start = date(yr, mon, 1)
            t_end = date(yr, mon, last_dom)
            horizon = min(400, max(1, (t_end - last_actual_dt).days))
            return horizon, t_start, t_end, 30

    # 4. Bare periods: "next month", "next week", "next quarter", "this month", "a month ahead"
    m_unit = re.search(
        r"\b(?:next|coming|this|following|the\s+next|a|one)\s+(day|week|month|quarter|year)\b", q
    )
    if m_unit:
        unit = m_unit.group(1)
        if unit == "week":
            # Next full Monday..Sunday block after the last actual date
            start = last_actual_dt + timedelta(days=1)
            start -= timedelta(days=start.weekday())
            end = start + timedelta(days=6)
            return 7, start, end, 28
        if unit == "month":
            # Next full calendar month after the last actual date
            yr, mon = last_actual_dt.year, last_actual_dt.month
            if "this" in m_unit.group(0) and last_actual_dt.day < calendar.monthrange(yr, mon)[1]:
                pass
            else:
                mon += 1
                if mon > 12:
                    mon, yr = 1, yr + 1
            start = date(yr, mon, 1)
            end = date(yr, mon, calendar.monthrange(yr, mon)[1])
            horizon = min(400, max(1, (end - last_actual_dt).days))
            return horizon, start, end, 45
        span = {"quarter": 91, "year": 365, "day": 1}[unit]
        start = last_actual_dt + timedelta(days=1)
        return span, start, start + timedelta(days=span - 1), max(45, min(120, span))

    return 14, last_actual_dt + timedelta(days=1), last_actual_dt + timedelta(days=14), 30


# ---------------------------------------------------------------------------
# Numeric helpers
# ---------------------------------------------------------------------------

def _quantile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = p * (len(sorted_vals) - 1)
    lo = int(math.floor(k))
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def _median(vals: list[float]) -> float:
    return _quantile(sorted(vals), 0.5) if vals else 0.0


def _trimmed_mean(vals: list[float], trim: int = 1) -> float:
    """Mean with the extreme low/high values dropped, so one bad day cannot shift the level."""
    s = sorted(vals)
    if not s:
        return 0.0
    if len(s) > 2 * trim:
        s = s[trim:-trim]
    return sum(s) / len(s)


def _despike(values: list[float], k: float = 5.0) -> tuple[list[float], int]:
    """Replace isolated spikes using a rolling median/MAD test.

    Only points that deviate by more than k robust sigmas **and** more than 50%
    of the local median are replaced, so normal weekday/weekend variation (and
    genuine trend changes) are preserved while data-entry spikes cannot drag the
    level or inflate the forecast.
    """
    n = len(values)
    out = list(values)
    replaced = 0
    for i in range(n):
        window = values[max(0, i - 3): min(n, i + 4)]
        if len(window) < 4:
            continue
        med = _median(window)
        mad = _median([abs(x - med) for x in window]) * 1.4826
        if mad <= 0:
            continue
        dev = abs(values[i] - med)
        if dev > k * mad and dev > 0.5 * max(1.0, abs(med)):
            out[i] = med
            replaced += 1
    return out, replaced


def _fill_daily(dates: list[date], values: list[float]) -> tuple[list[date], list[float]]:
    """Build a gap-free daily calendar, linearly interpolating missing days."""
    if not dates:
        return [], []
    by_day: dict[date, float] = {}
    for d, v in zip(dates, values):
        by_day[d] = by_day.get(d, 0.0) + float(v)
    start, end = min(by_day), max(by_day)
    span = (end - start).days + 1
    if span > 3660:  # absurd range guard
        return sorted(by_day), [by_day[d] for d in sorted(by_day)]

    days = [start + timedelta(days=i) for i in range(span)]
    raw: list[float | None] = [by_day.get(d) for d in days]

    # Interpolate interior gaps; carry the nearest known value at the edges
    out = list(raw)
    i = 0
    while i < span:
        if out[i] is not None:
            i += 1
            continue
        j = i
        while j < span and out[j] is None:
            j += 1
        left = out[i - 1] if i > 0 else None
        right = out[j] if j < span else None
        gap = j - i
        for t in range(gap):
            if left is not None and right is not None:
                out[i + t] = left + (right - left) * (t + 1) / (gap + 1)
            elif left is not None:
                out[i + t] = left
            elif right is not None:
                out[i + t] = right
            else:
                out[i + t] = 0.0
        i = j
    return days, [float(v) for v in out]


def _weekday_factors(dates: list[date], values: list[float], window: int = 56) -> dict[int, float]:
    """Median weekday multiplier (Mon=0..Sun=6), normalised so the mean is 1.0."""
    tail = list(zip(dates, values))[-max(14, window):]
    vals = [v for _, v in tail]
    mean = sum(vals) / len(vals) if vals else 0.0
    if mean <= 0:
        return {i: 1.0 for i in range(7)}
    buckets: dict[int, list[float]] = {i: [] for i in range(7)}
    for d, v in tail:
        buckets[d.weekday()].append(v / mean)
    fac = {i: (_median(sorted(b)) if b else 1.0) for i, b in buckets.items()}
    avg = sum(fac.values()) / 7.0
    if avg <= 0:
        return {i: 1.0 for i in range(7)}
    return {i: max(0.2, min(3.0, v / avg)) for i, v in fac.items()}


def _holt_damped(
    y: list[float], alpha: float, beta: float, phi: float
) -> tuple[float, float, float, list[float]] | None:
    """Damped-trend Holt filter. Returns (level, trend, sse, one-step fitted path)."""
    n = len(y)
    first = y[: min(7, n)]
    level = sum(first) / len(first)
    half = max(1, min(7, n) // 2)
    trend = (sum(y[-half:]) / half - sum(y[:half]) / half) / max(1, n)
    fitted: list[float] = []
    sse = 0.0
    for i in range(n):
        f = level + (phi * trend if i else 0.0)
        fitted.append(f)
        if i:
            e = y[i] - f
            sse += e * e
            prev_level = level
            level = alpha * y[i] + (1.0 - alpha) * (level + phi * trend)
            trend = beta * (level - prev_level) + (1.0 - beta) * phi * trend
            if not (math.isfinite(level) and math.isfinite(trend)):
                return None
    return level, trend, sse, fitted


def _fit_holt(y: list[float]) -> tuple[float, float, float, list[float], dict[str, float]]:
    """Grid-search damped Holt smoothing parameters by one-step SSE."""
    best: tuple[float, float, float, float, float, float, list[float]] | None = None
    for alpha in (0.03, 0.07, 0.12, 0.18, 0.25, 0.35, 0.5, 0.65, 0.8):
        for beta in (0.002, 0.01, 0.03, 0.07, 0.15):
            for phi in (0.8, 0.88, 0.93, 0.97, 1.0):
                res = _holt_damped(y, alpha, beta, phi)
                if res is None:
                    continue
                level, trend, sse, fitted = res
                if best is None or sse < best[0]:
                    best = (sse, level, trend, alpha, beta, phi, fitted)
    if best is None:
        level, trend, sse, fitted = _holt_damped(y, 0.2, 0.03, 0.9) or (0.0, 0.0, 0.0, [0.0] * len(y))
        return level, trend, sse, fitted, {"alpha": 0.2, "beta": 0.03, "phi": 0.9}
    sse, level, trend, alpha, beta, phi, fitted = best
    return level, trend, sse, fitted, {"alpha": alpha, "beta": beta, "phi": phi}


def _metrics(actual: list[float], pred: list[float]) -> dict[str, float]:
    pairs = [(a, p) for a, p in zip(actual, pred) if p is not None and math.isfinite(p)]
    n = len(pairs)
    if not n:
        return {"mae": 0.0, "rmse": 0.0, "r2": 0.0, "mape": 0.0, "n": 0}
    errs = [a - p for a, p in pairs]
    mae = sum(abs(e) for e in errs) / n
    rmse = math.sqrt(sum(e * e for e in errs) / n)
    mean = sum(a for a, _ in pairs) / n
    ss_tot = sum((a - mean) ** 2 for a, _ in pairs)
    r2 = 1.0 - (sum(e * e for e in errs) / ss_tot) if ss_tot > 0 else 0.0
    rel = [abs(a - p) / abs(a) for a, p in pairs if abs(a) > 1e-9]
    mape = 100.0 * sum(rel) / len(rel) if rel else 0.0
    return {
        "mae": round(mae, 2),
        "rmse": round(rmse, 2),
        "r2": round(r2, 4),
        "mape": round(mape, 2),
        "n": n,
    }


def _rolling_series(actual: list[float | None], k: int = 7) -> list[float | None]:
    """Trailing k-day mean of the actual values (None where no actual exists)."""
    out: list[float | None] = [None] * len(actual)
    buf: list[float] = []
    for i, v in enumerate(actual):
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            buf = []
            continue
        buf.append(float(v))
        if len(buf) > k:
            buf.pop(0)
        out[i] = round(sum(buf) / len(buf), 2)
    return out


def _trend_stats(values: list[float]) -> dict[str, Any]:
    """Least-squares daily slope with a significance test (no scipy needed)."""
    n = len(values)
    empty = {"slope": 0.0, "pct_30d": 0.0, "t": 0.0, "significant": False}
    if n < 10:
        return empty
    mx = (n - 1) / 2.0
    my = sum(values) / n
    sxx = sum((i - mx) ** 2 for i in range(n))
    if sxx <= 0 or my == 0:
        return empty
    sxy = sum((i - mx) * (v - my) for i, v in enumerate(values))
    slope = sxy / sxx
    intercept = my - slope * mx
    sse = sum((v - (intercept + slope * i)) ** 2 for i, v in enumerate(values))
    dof = max(1, n - 2)
    se = math.sqrt((sse / dof) / sxx)
    t = abs(slope) / se if se > 0 else 0.0
    crit = 1.96 if dof >= 60 else (2.04 if dof >= 30 else 2.2)
    return {
        "slope": slope,
        "pct_30d": slope * 30 / my * 100.0,
        "t": round(t, 2),
        "significant": bool(t >= crit),
    }


def _weekday_profile(dates: list[date], values: list[float]) -> dict[str, Any]:
    """Average level per weekday, expressed as % above/below the overall mean."""
    if not dates or not values:
        return {}
    mean = sum(values) / len(values)
    if mean <= 0:
        return {}
    buckets: dict[int, list[float]] = {i: [] for i in range(7)}
    for d, v in zip(dates, values):
        buckets[d.weekday()].append(v)
    avg = {i: sum(b) / len(b) for i, b in buckets.items() if b}
    if not avg:
        return {}
    best = max(avg, key=avg.get)
    worst = min(avg, key=avg.get)
    return {
        "best_day": calendar.day_name[best],
        "best_pct": (avg[best] / mean - 1.0) * 100.0,
        "worst_day": calendar.day_name[worst],
        "worst_pct": (avg[worst] / mean - 1.0) * 100.0,
        "spread_pct": (avg[best] - avg[worst]) / mean * 100.0,
    }


def _naive_mae(values: list[float], holdout: int = 28) -> float | None:
    """Out-of-sample MAE of "repeat the same weekday last week" (the honest baseline)."""
    if len(values) < holdout + 8:
        return None
    errs = [abs(values[i] - values[i - 7]) for i in range(len(values) - holdout, len(values))]
    return sum(errs) / len(errs) if errs else None


# Keys are the model names emitted by _fit_core (kept as literals so this table can be
# declared before the MODEL_* constants below).
MODEL_LABELS: dict[str, str] = {
    "DampedHolt_WeeklySeasonal": "damped trend + weekly seasonality",
    "Level7_Seasonal": "7-day level + weekly seasonality",
    "Level28_Seasonal": "28-day level + weekly seasonality",
    "Level7_Flat": "flat 7-day level (no trend or weekday signal)",
    "SeasonalNaive_Weekly": "seasonal naive (same weekday last week)",
    "SeasonalNaive_Fallback": "short-history seasonal naive",
}


def model_label(name: str) -> str:
    return MODEL_LABELS.get(name, name)


def _build_insights(
    *, metric: str, dates: list[date], values: list[float], fit: dict[str, Any], horizon: int
) -> tuple[list[str], dict[str, Any]]:
    """Plain-English findings that explain the forecast, not just its error numbers."""
    n = len(values)
    if n == 0:
        return [], {}
    mean = sum(values) / n
    trend = _trend_stats(values)
    prof = _weekday_profile(dates, values)
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / n)
    cv = (sd / mean * 100.0) if mean else 0.0

    fc = [float(v) for v in (fit.get("forecast") or [])]
    lo = [float(v) for v in (fit.get("lower") or []) if v is not None]
    hi = [float(v) for v in (fit.get("upper") or []) if v is not None]
    fc_mean = sum(fc) / len(fc) if fc else mean
    fc_total = sum(fc)
    band_half = (hi[0] - lo[0]) / 2.0 if lo and hi else 0.0
    band_pct = (band_half / fc_mean * 100.0) if fc_mean else 0.0
    f_dates = fit.get("forecast_dates") or []
    start = f_dates[0].isoformat() if f_dates else "?"
    end = f_dates[-1].isoformat() if f_dates else "?"

    insights: list[str] = []
    pct30 = trend["pct_30d"]
    if trend["significant"]:
        direction = "growing" if pct30 > 0 else "declining"
        insights.append(
            f"Trend: {metric} is {direction} about {abs(trend['slope']):,.1f}/day "
            f"({pct30:+.1f}% per 30 days) and the slope is statistically significant (t={trend['t']})."
        )
    else:
        insights.append(
            f"Trend: {abs(trend['slope']):,.1f}/day ({pct30:+.1f}% per 30 days), but that is inside the "
            f"noise (t={trend['t']}), so the model holds the level instead of projecting a fake slope."
        )

    if n >= 60:
        recent = sum(values[-30:]) / 30.0
        prior = sum(values[-60:-30]) / 30.0
        if prior > 0:
            mom = (recent / prior - 1.0) * 100.0
            insights.append(
                f"Momentum: the last 30 days average {recent:,.0f}/day vs {prior:,.0f}/day in the 30 days "
                f"before ({mom:+.1f}%)."
            )

    if prof:
        if "weekday_seasonal" in (fit.get("features") or []):
            verdict = "the model applies this weekly shape to every forecast day"
        elif prof["spread_pct"] < 8.0:
            verdict = "smaller than normal day-to-day noise, so the model does not apply it"
        else:
            verdict = "not applied, because a weekday-varying model scored worse out of sample"
        insights.append(
            f"Weekday pattern: {prof['best_day']} runs {prof['best_pct']:+.1f}% and {prof['worst_day']} "
            f"{prof['worst_pct']:+.1f}% vs the daily average (a {prof['spread_pct']:.1f}% spread — {verdict})."
        )

    insights.append(
        f"Volatility: a typical day sits ±{sd:,.0f} ({cv:.1f}%) around the {mean:,.0f} average, which is why the "
        f"95% band is ±{band_half:,.0f}/day (±{band_pct:.0f}%)."
    )
    insights.append(
        f"Forecast: {fc_mean:,.0f}/day from {start} to {end} ({len(fc)} day(s), total ≈ {fc_total:,.0f}); "
        f"95% range {lo[0]:,.0f}–{hi[0]:,.0f}/day at the start of the horizon."
    )

    if n >= horizon >= 7:
        prev_total = sum(values[-horizon:])
        if prev_total > 0:
            d_pct = (fc_total / prev_total - 1.0) * 100.0
            insights.append(
                f"Versus the last {horizon} actual day(s) ({prev_total:,.0f} total), the forecast is "
                f"{d_pct:+.1f}%."
            )

    val = fit.get("validation") or {}
    if val:
        line = (
            f"Backtest: held-out last {val.get('holdout_days', '?')} day(s) missed by "
            f"{val.get('mae', 0):,.0f}/day on average ({val.get('mape', 0):.1f}% MAPE)."
        )
        nv = _naive_mae(values)
        if nv:
            better = "better" if val.get("mae", 0) <= nv else "worse"
            line += f" A same-weekday-last-week baseline misses {nv:,.0f}/day, so this model is {better}."
        insights.append(line)

    spread = ((max(fc) - min(fc)) / fc_mean * 100.0) if fc and fc_mean else 0.0
    if spread < 1.0:
        scores = fit.get("model_scores") or {}
        flat_s = scores.get(MODEL_FLAT_7)
        seas_s = scores.get(MODEL_LEVEL_7)
        why = ""
        if flat_s is not None and seas_s is not None and seas_s > flat_s:
            why = (
                f" A weekday-varying model scored worse out of sample ({seas_s:,.0f} vs {flat_s:,.0f} MAE), "
                "so weekday swings would be invented rather than measured."
            )
        insights.append(
            "Why the forecast line is flat: this series is level plus noise — no trend and no weekday "
            "effect cleared the noise threshold." + why + " The flat line IS the model's answer, and the "
            "shaded 95% band is the range to plan against."
        )

    if horizon > 90:
        insights.append(
            f"Horizon warning: {horizon} days is beyond the ~90-day reliable range for daily retail data. "
            "Treat month 4 onward as directional only, and re-forecast as new actuals arrive."
        )

    diagnostics = {
        "avg_daily": round(mean, 2),
        "sd": round(sd, 2),
        "cv_pct": round(cv, 2),
        "trend_per_day": round(trend["slope"], 2),
        "trend_pct_30d": round(pct30, 2),
        "trend_significant": trend["significant"],
        "weekday": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in prof.items()},
        "forecast_mean": round(fc_mean, 2),
        "forecast_total": round(fc_total, 2),
        "band_half": round(band_half, 2),
        "band_pct": round(band_pct, 2),
        "forecast_spread_pct": round(spread, 2),
        "is_flat": spread < 1.0,
        "naive_mae": round(_naive_mae(values) or 0.0, 2),
        "holdout": val,
    }
    return insights, diagnostics


MODEL_HOLT = "DampedHolt_WeeklySeasonal"
MODEL_LEVEL_7 = "Level7_Seasonal"
MODEL_LEVEL_28 = "Level28_Seasonal"
MODEL_FLAT_7 = "Level7_Flat"
MODEL_NAIVE = "SeasonalNaive_Weekly"
MODEL_SHORT = "SeasonalNaive_Fallback"

# Simpler candidates first: a complex model is only chosen when it beats the
# simplest one by a clear margin out of sample.
CANDIDATE_ORDER = (MODEL_FLAT_7, MODEL_LEVEL_7, MODEL_LEVEL_28, MODEL_HOLT, MODEL_NAIVE)
_LEVEL_WINDOW = {MODEL_FLAT_7: 7, MODEL_LEVEL_7: 7, MODEL_LEVEL_28: 28}


def _forecast_band(pred: float, sigma: float, h: int, *, allow_negative: bool = False) -> tuple[float, float]:
    """95% interval widening with sqrt(h), kept inside a physically plausible range."""
    band = 1.96 * sigma * min(math.sqrt(max(1, h)), 3.0)
    scale_ref = abs(pred) if allow_negative else max(0.0, pred)
    band = min(band, max(1.0 if allow_negative else 0.0, scale_ref * 0.6))
    lo = pred - band if allow_negative else max(0.0, pred - band)
    return round(lo, 2), round(pred + band, 2)


def _fit_core(dates: list[date], values: list[float], horizon: int, model: str = MODEL_HOLT) -> dict[str, Any]:
    """Fit one series with the requested model and return fitted history + forecast + intervals."""
    n = len(values)
    if n == 0:
        return {
            "model_name": "Empty", "features": [], "fitted": [], "forecast_dates": [],
            "forecast": [], "lower": [], "upper": [], "sigma": 0.0, "params": {}, "outliers": 0,
        }

    allow_negative = min(values) < 0.0
    factor = _weekday_factors(dates, values)
    clean, outliers = _despike(values)
    y_mean = sum(clean) / n if n else 0.0

    def _clamp(v: float) -> float:
        return v if allow_negative else max(0.0, v)

    if n < 14 or (not allow_negative and y_mean <= 0):
        # Seasonal-naive fallback for very short histories or all-zero non-negative series
        fitted = [round(_clamp(y_mean * factor.get(d.weekday(), 1.0)), 2) for d in dates]
        errors = [v - f for v, f in zip(values, fitted)]
        sigma = 1.4826 * _median([abs(e) for e in errors]) if errors else 0.0
        recent = sum(clean[-min(7, n):]) / min(7, n) if n else 0.0
        f_dates = [dates[-1] + timedelta(days=h) for h in range(1, horizon + 1)]
        f_vals = [round(_clamp(recent * factor.get(d.weekday(), 1.0)), 2) for d in f_dates]
        return {
            "model_name": MODEL_SHORT,
            "features": ["weekday_seasonal", "recent_level"],
            "fitted": fitted,
            "forecast_dates": f_dates,
            "forecast": f_vals,
            "lower": [round(v - 1.96 * sigma if allow_negative else max(0.0, v - 1.96 * sigma), 2) for v in f_vals],
            "upper": [round(v + 1.96 * sigma, 2) for v in f_vals],
            "sigma": round(sigma, 2),
            "params": {},
            "outliers": outliers,
        }

    f_dates = [dates[-1] + timedelta(days=h) for h in range(1, horizon + 1)]
    params: dict[str, float] = {}

    if model == MODEL_NAIVE:
        fitted = []
        for i, d in enumerate(dates):
            base = values[i - 7] if i >= 7 else y_mean
            fitted.append(round(_clamp(base), 2))
        f_vals = [round(_clamp(values[-7 + ((h - 1) % 7)] if n >= 7 else y_mean), 2) for h in range(1, horizon + 1)]
        features = ["weekday_seasonal", "lag_7"]
        name = MODEL_NAIVE
    elif model in _LEVEL_WINDOW:
        window = _LEVEL_WINDOW[model]
        seasonal = model != MODEL_FLAT_7
        level = _trimmed_mean(clean[-min(window, n):])
        params = {"window": float(window), "seasonal": 1.0 if seasonal else 0.0}
        fitted = []
        for i, d in enumerate(dates):
            w = values[max(0, i - window + 1): i + 1] or [y_mean]
            lvl = _trimmed_mean(w)
            fitted.append(round(_clamp(lvl * (factor.get(d.weekday(), 1.0) if seasonal else 1.0)), 2))
        f_vals = [
            round(_clamp(level * (factor.get(fdt.weekday(), 1.0) if seasonal else 1.0)), 2)
            for fdt in f_dates
        ]
        features = (["weekday_seasonal"] if seasonal else []) + [f"recent_level_{window}d"]
        name = model
    else:
        adjusted = [
            (clean[i] / factor.get(dates[i].weekday(), 1.0)) if factor.get(dates[i].weekday(), 1.0) > 0 else clean[i]
            for i in range(n)
        ]
        level, trend, _sse, fitted_adj, params = _fit_holt(adjusted)
        fitted = [
            round(_clamp(fitted_adj[i] * factor.get(dates[i].weekday(), 1.0)), 2)
            for i in range(n)
        ]
        phi = float(params.get("phi", 0.9))
        cap = max(1.0, max(abs(v) for v in values) * 5.0)
        lo_cap = -cap if allow_negative else 0.0
        cumulative = 0.0
        f_vals = []
        for h in range(1, horizon + 1):
            cumulative += phi ** h
            fdt = f_dates[h - 1]
            pred = (level + trend * cumulative) * factor.get(fdt.weekday(), 1.0)
            f_vals.append(round(min(max(lo_cap, pred), cap), 2))
        features = ["weekday_seasonal", "damped_level", "damped_trend"]
        name = MODEL_HOLT

    errors = [v - f for v, f in zip(values, fitted)]
    sigma = math.sqrt(sum(e * e for e in errors) / n)
    robust_sigma = 1.4826 * _median([abs(e) for e in errors])
    if robust_sigma > 0:
        sigma = min(sigma, robust_sigma * 2.0)

    bands = [_forecast_band(v, sigma, h, allow_negative=allow_negative) for h, v in enumerate(f_vals, start=1)]
    return {
        "model_name": name,
        "features": features,
        "fitted": fitted,
        "forecast_dates": f_dates,
        "forecast": f_vals,
        "lower": [b[0] for b in bands],
        "upper": [b[1] for b in bands],
        "sigma": round(sigma, 2),
        "params": params,
        "outliers": outliers,
    }


def _cv_folds(n: int) -> list[tuple[int, int]]:
    """Rolling-origin holdout windows (train_end, test_end)."""
    fold = min(28, max(14, n // 6))
    folds: list[tuple[int, int]] = []
    if n - fold >= 21:
        folds.append((n - fold, n))
    if n - 2 * fold >= 21:
        folds.append((n - 2 * fold, n - fold))
    return folds


def _select_model(dates: list[date], values: list[float], horizon: int) -> tuple[str, dict[str, float], dict[str, Any]]:
    """Pick the model with the lowest rolling-origin MAE, and report its holdout accuracy.

    This is what makes the forecast trustworthy: a trend model is only used when it
    actually beats a flat seasonal level out of sample. On noisy retail series the
    level model wins, instead of a trend drifting away from reality.
    """
    n = len(values)
    folds = _cv_folds(n)
    if not folds:
        return MODEL_LEVEL_7, {}, {}

    candidates = CANDIDATE_ORDER
    scores: dict[str, float] = {}
    last_metrics: dict[str, dict[str, Any]] = {}
    for model in candidates:
        fold_maes: list[float] = []
        for f_idx, (a, b) in enumerate(folds):
            core = _fit_core(dates[:a], values[:a], b - a, model)
            met = _metrics(values[a:b], core["forecast"][: b - a])
            if not met["n"]:
                continue
            fold_maes.append(met["mae"])
            if f_idx == 0:  # report the most recent holdout window only
                last_metrics[model] = {
                    "holdout_days": b - a,
                    "start": dates[a].isoformat(),
                    "end": dates[b - 1].isoformat(),
                    **met,
                }
        scores[model] = round(sum(fold_maes) / len(fold_maes), 2) if fold_maes else float("inf")

    best_score = min(scores.values())
    best = next(
        (k for k in CANDIDATE_ORDER if scores.get(k, float("inf")) <= best_score * 1.02),
        min(scores, key=scores.get),
    )
    return best, scores, last_metrics.get(best, {})


def _fit_series_model(dates: list[date], values: list[float], horizon: int) -> dict[str, Any]:
    """Select the model by cross-validation, fit it, and report honest accuracy."""
    model, scores, validation = _select_model(dates, values, horizon)
    core = _fit_core(dates, values, horizon, model)
    metrics = _metrics(values, core["fitted"])

    return {
        "model_name": core["model_name"],
        "features": core["features"],
        "fitted": core["fitted"],
        "forecast_dates": core["forecast_dates"],
        "forecast": core["forecast"],
        "lower": core["lower"],
        "upper": core["upper"],
        "outliers": core["outliers"],
        "params": core["params"],
        "mae": metrics["mae"],
        "rmse": metrics["rmse"],
        "r2": metrics["r2"],
        "mape": metrics["mape"],
        "model_scores": scores,
        "validation": validation,
    }


# ---------------------------------------------------------------------------
# Source selection
# ---------------------------------------------------------------------------

def _pick_col(columns: list[dict[str, Any]], preferred: tuple[str, ...], *, numeric: bool = False) -> str | None:
    """Pick a column by name preference first, then by type."""
    names = [c.get("name", "") for c in columns]
    lowered = {n.lower(): n for n in names}
    if numeric:
        for pref in preferred:
            for low, orig in lowered.items():
                if low == pref and not _ID_COL_RE.search(low):
                    return orig
        for pref in preferred:
            for low, orig in lowered.items():
                if pref in low and not _ID_COL_RE.search(low):
                    return orig
        for c in columns:
            nm = str(c.get("name", "")).lower()
            typ = str(c.get("type", "")).upper()
            if typ in ("DOUBLE", "FLOAT", "REAL", "DECIMAL", "BIGINT", "INTEGER", "HUGEINT", "NUMERIC") \
                    and not _ID_COL_RE.search(nm):
                return c.get("name")
        return None

    for pref in preferred:
        if pref in lowered:
            return lowered[pref]
    for pref in preferred:
        for low, orig in lowered.items():
            if pref in low:
                return orig
    for c in columns:
        typ = str(c.get("type", "")).upper()
        nm = str(c.get("name", ""))
        if typ in ("DATE", "TIMESTAMP", "DATETIME") or _looks_temporal_name(nm):
            return nm
    return None


def _source_sql(db_engine: MultiDBEngine, request_text: str, source_table: str | None, pred_table: str) -> tuple[str | None, str, str | None]:
    """Return (sql, metric, error). SQL aggregates to one row per (date, group)."""
    metric = "net_sales"
    for cand in ("total_net_sales", "net_sales", "gross_sales", "revenue", "amount", "gross_units", "receipt_count", "cogs"):
        if cand in request_text.lower():
            metric = cand
            break
    by_branch = bool(re.search(r"\bby\s+branch\b", request_text, re.I))

    use_staged_src = (
        source_table
        and source_table in db_engine.staging_tables
        and source_table != pred_table
        and db_engine.staging_tables[source_table].get("source_type") != "ml_forecast"
    )

    if use_staged_src:
        cols_info = db_engine.staging_tables[source_table]["columns"]
        dt_col = _pick_col(cols_info, _DATE_PREFERENCE)
        num_col = _pick_col(cols_info, _METRIC_PREFERENCE + ("budget", "profit", "margin", "cost", "spend"), numeric=True)
        if not dt_col or not num_col:
            return None, metric, (
                f"Staged table staging.{source_table} needs a date column and a numeric measure column "
                f"to train on (found date={dt_col or 'none'}, measure={num_col or 'none'})."
            )
        metric = num_col
        grp_expr = "'ALL'"
        for cand in ("branch_code", "branch_name", "branch_id", "region", "category", "store_tier", "dept", "department"):
            if any(str(c.get("name", "")).lower() == cand for c in cols_info):
                picked_grp = _pick_col(cols_info, (cand,))
                if picked_grp:
                    grp_expr = f"CAST({quote_ident(picked_grp)} AS VARCHAR)"
                if by_branch:
                    break
        if not by_branch:
            grp_expr = "'ALL'"
        sql = (
            f"SELECT TRY_CAST({quote_ident(dt_col)} AS DATE) AS dt, {grp_expr} AS grp, "
            f"ROUND(SUM(COALESCE(TRY_CAST({quote_ident(num_col)} AS DOUBLE), 0.0)), 2) AS val "
            f"FROM staging.{quote_ident(source_table)} WHERE TRY_CAST({quote_ident(dt_col)} AS DATE) IS NOT NULL "
            f"GROUP BY 1, 2 ORDER BY 1, 2"
        )
        return sql, metric, None

    if "agg_daily_branch_kpi" in db_engine.schema:
        if by_branch:
            sql = (
                f"SELECT CAST(k.sale_date AS DATE) AS dt, b.branch_code AS grp, "
                f"ROUND(SUM(COALESCE(k.{quote_ident(metric)}, 0.0)), 2) AS val "
                f"FROM agg_daily_branch_kpi k JOIN dim_branch b ON b.branch_id = k.branch_id "
                f"GROUP BY 1, 2 ORDER BY 2, 1"
            )
        else:
            sql = (
                f"SELECT CAST(sale_date AS DATE) AS dt, 'ALL' AS grp, "
                f"ROUND(SUM(COALESCE({quote_ident(metric)}, 0.0)), 2) AS val "
                f"FROM agg_daily_branch_kpi GROUP BY 1 ORDER BY 1"
            )
        return sql, metric, None

    # Generic domain-agnostic discovery across attached non-staging DB tables
    q_low = request_text.lower()
    ext_prefs = _METRIC_PREFERENCE + ("budget", "profit", "margin", "cost", "spend", "balance", "price")
    candidates: list[tuple[int, str, str, str]] = []
    for tbl, info in db_engine.schema.items():
        if tbl.startswith("staging."):
            continue
        tcols = info.get("columns") or []
        dt_col = _pick_col(tcols, _DATE_PREFERENCE)
        if not dt_col:
            continue
        # Prefer column explicitly requested in prompt
        req_num = next(
            (c["name"] for c in tcols if c["name"].lower() in q_low and not _ID_COL_RE.search(c["name"])),
            None,
        )
        num_col = req_num or _pick_col(tcols, ext_prefs, numeric=True)
        if not num_col:
            continue
        score = 0
        if tbl.lower() in q_low:
            score += 50
        if req_num:
            score += 40
        if any(k in tbl.lower() for k in ("agg", "daily", "kpi", "fact", "sales", "budget", "revenue", "ledger")):
            score += 10
        candidates.append((score, tbl, dt_col, num_col))

    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        _, best_tbl, dt_col, num_col = candidates[0]
        sql = (
            f"SELECT TRY_CAST({quote_ident(dt_col)} AS DATE) AS dt, 'ALL' AS grp, "
            f"ROUND(SUM(COALESCE(TRY_CAST({quote_ident(num_col)} AS DOUBLE), 0.0)), 2) AS val "
            f"FROM {quote_ident(best_tbl)} WHERE TRY_CAST({quote_ident(dt_col)} AS DATE) IS NOT NULL "
            f"GROUP BY 1 ORDER BY 1"
        )
        return sql, num_col, None

    return None, metric, "No time-series source table with a date and numeric column is available."


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def run_ds_pipeline(
    db_engine: MultiDBEngine,
    request_text: str,
    *,
    source_table: str | None = None,
) -> dict[str, Any]:
    """Execute the 6-step DS & ML forecasting workflow and persist idempotently in staging.<pred_table>."""
    m_out = re.search(r"\binto\s+(?:staging\.)?([a-zA-Z0-9_]+)\b", request_text, re.I)
    pred_table = m_out.group(1) if m_out else "sales_forecast"

    src_sql, metric, src_err = _source_sql(db_engine, request_text, source_table, pred_table)
    if src_sql is None:
        return {"ok": False, "error": src_err or "No usable time-series source."}

    ok, _, _, raw_rows, err = db_engine.guardrail_and_execute(src_sql, max_rows=500000)
    if not ok or not raw_rows:
        return {"ok": False, "error": err or "Source query returned 0 rows for DS pipeline."}

    grouped: dict[str, list[tuple[date, float]]] = {}
    for r in raw_rows:
        dt_val = r[0]
        if isinstance(dt_val, str):
            dt_val = datetime.strptime(dt_val[:10], "%Y-%m-%d").date()
        elif isinstance(dt_val, datetime):
            dt_val = dt_val.date()
        if dt_val is None:
            continue
        grp = str(r[1] or "ALL")
        grouped.setdefault(grp, []).append((dt_val, float(r[2] or 0.0)))

    grouped = {g: sorted(pairs) for g, pairs in grouped.items() if pairs}
    if not grouped:
        return {"ok": False, "error": "No usable dated rows for DS pipeline."}

    # Per-series gap filling invents days a series never reported. With 149 branches that
    # each appear on only ~17% of days, every branch was stretched over the full calendar
    # and summed, which inflated the daily total from ~27.1k to ~62.7k. Only series with
    # real daily coverage may be modelled individually; otherwise forecast the total.
    sparse_note = ""
    requested_series = len(grouped)
    if len(grouped) > 1:
        def _coverage(pairs: list[tuple[date, float]]) -> float:
            days = [p[0] for p in pairs]
            span = (max(days) - min(days)).days + 1
            return len(set(days)) / span if span > 0 else 0.0

        coverages = {g: _coverage(p) for g, p in grouped.items()}
        median_cov = sorted(coverages.values())[len(coverages) // 2] * 100.0
        if min(coverages.values()) < 0.5:
            combined: dict[date, float] = {}
            for pairs in grouped.values():
                for d_v, v_v in pairs:
                    combined[d_v] = combined.get(d_v, 0.0) + v_v
            sparse_note = (
                f"{requested_series} series were requested, but they cover only ~{median_cov:.0f}% of "
                f"their calendar days, so a per-series daily model would be mostly interpolated. "
                f"This forecast is for the combined total instead."
            )
            grouped = {"ALL": sorted(combined.items())}

    max_hist_dt = max(p[0] for pairs in grouped.values() for p in pairs)
    horizon, win_start, win_end, chart_back_days = _parse_forecast_window(request_text, max_hist_dt)

    out_rows: list[list[Any]] = []
    all_maes: list[float] = []
    all_rmses: list[float] = []
    all_r2s: list[float] = []
    model_used = "DampedHolt_WeeklySeasonal"
    features_used: list[str] = []
    train_row_count = 0
    forecast_row_count = 0
    outlier_total = 0
    validations: list[dict[str, Any]] = []
    primary: tuple[str, list[date], list[float], dict[str, Any]] | None = None

    for grp, pairs in sorted(grouped.items()):
        dts, vals = _fill_daily([p[0] for p in pairs], [p[1] for p in pairs])
        if len(vals) < 3:
            continue
        train_row_count += len(vals)
        fit = _fit_series_model(dts, vals, horizon)
        if primary is None:
            primary = (grp, dts, vals, fit)
        model_used = fit["model_name"]
        features_used = fit["features"]
        outlier_total += int(fit.get("outliers") or 0)
        all_maes.append(fit["mae"])
        all_rmses.append(fit["rmse"])
        all_r2s.append(fit["r2"])
        if fit.get("validation"):
            validations.append(fit["validation"])

        for dt_v, act_v, pred_v in zip(dts, vals, fit["fitted"]):
            out_rows.append([dt_v, grp, round(act_v, 2), pred_v, None, None, False, model_used])
        for f_dt, f_val, f_lo, f_hi in zip(fit["forecast_dates"], fit["forecast"], fit["lower"], fit["upper"]):
            out_rows.append([f_dt, grp, None, f_val, f_lo, f_hi, True, model_used])
            forecast_row_count += 1

    if not out_rows:
        return {"ok": False, "error": "Not enough history to fit a forecast model (need at least 3 dated points)."}

    # --- Chart series: actual history | in-sample fit | future forecast ------
    by_dt_act: dict[str, float] = {}
    by_dt_fit: dict[str, float] = {}
    by_dt_fc: dict[str, float] = {}
    by_dt_low: dict[str, float] = {}
    by_dt_high: dict[str, float] = {}
    for r in out_rows:
        k = r[0].isoformat() if hasattr(r[0], "isoformat") else str(r[0])
        if r[6]:  # is_forecast
            by_dt_fc[k] = round(by_dt_fc.get(k, 0.0) + float(r[3] or 0.0), 2)
            if r[4] is not None and r[5] is not None:
                by_dt_low[k] = round(by_dt_low.get(k, 0.0) + float(r[4]), 2)
                by_dt_high[k] = round(by_dt_high.get(k, 0.0) + float(r[5]), 2)
        else:
            if r[2] is not None:
                by_dt_act[k] = round(by_dt_act.get(k, 0.0) + float(r[2]), 2)
            if r[3] is not None:
                by_dt_fit[k] = round(by_dt_fit.get(k, 0.0) + float(r[3]), 2)

    hist_keys = sorted(by_dt_act.keys())[-max(28, min(120, chart_back_days + 14)):]
    fc_keys = sorted(by_dt_fc.keys())
    if win_end:
        fc_keys = [k for k in fc_keys if k <= win_end.isoformat()]
    chart_labels = sorted(set(hist_keys + fc_keys))
    if len(chart_labels) < 2:
        chart_labels = sorted(set(by_dt_act) | set(by_dt_fc))[-60:]

    chart_actual = [by_dt_act.get(k) for k in chart_labels]
    chart_fitted = [by_dt_fit.get(k) for k in chart_labels]
    chart_forecast = [by_dt_fc.get(k) for k in chart_labels]
    chart_avg7 = _rolling_series(chart_actual)
    first_fc = next((i for i, k in enumerate(chart_labels) if k in by_dt_fc), None)
    chart_title_range = (
        f"{win_start.isoformat()} to {win_end.isoformat()}" if win_start and win_end else f"next {horizon} days"
    )

    chart = _forecast_chart(
        metric=metric,
        labels=chart_labels,
        actual=chart_actual,
        fitted=chart_fitted,
        forecast=chart_forecast,
        forecast_start_index=first_fc,
        title=f"{metric} — actual history vs forecast ({chart_title_range} · {model_used})",
        lower=[by_dt_low.get(k) for k in chart_labels],
        upper=[by_dt_high.get(k) for k in chart_labels],
        rolling=chart_avg7,
    )

    insights: list[str] = []
    diagnostics: dict[str, Any] = {}
    if primary is not None:
        p_grp, p_dts, p_vals, p_fit = primary
        insights, diagnostics = _build_insights(
            metric=metric, dates=p_dts, values=p_vals, fit=p_fit, horizon=horizon,
        )
        diagnostics["series"] = p_grp
        diagnostics["requested_series"] = requested_series
        diagnostics["sparse_series_fallback"] = bool(sparse_note)
        if sparse_note:
            insights.insert(0, sparse_note)
        if len(grouped) > 1:
            # The chart and result table SUM every series per date, so the headline must
            # describe that aggregate — otherwise "X/day" described one branch while the
            # plot showed all of them.
            fc_vals = [v for v in chart_forecast if v is not None]
            if fc_vals:
                diagnostics["forecast_mean"] = round(sum(fc_vals) / len(fc_vals), 2)
                diagnostics["forecast_total"] = round(sum(fc_vals), 2)
            first_fc_key = next((k for k in chart_labels if k in by_dt_fc), None)
            if first_fc_key and first_fc_key in by_dt_low and first_fc_key in by_dt_high:
                diagnostics["band_half"] = round(
                    (by_dt_high[first_fc_key] - by_dt_low[first_fc_key]) / 2.0, 2
                )
            diagnostics["aggregated_series"] = len(grouped)
            insights.insert(
                0,
                f"Figures combine {len(grouped)} series per date (trend, weekday and backtest "
                f"figures below refer to {p_grp}); every series was fitted separately.",
            )

    # --- Step 6: idempotent overwrite into staging.<pred_table> --------------
    col_defs = [
        ("forecast_date", "DATE"),
        ("series_group", "VARCHAR"),
        ("actual_value", "DOUBLE"),
        ("predicted_value", "DOUBLE"),
        ("lower_ci", "DOUBLE"),
        ("upper_ci", "DOUBLE"),
        ("is_forecast", "BOOLEAN"),
        ("model_name", "VARCHAR"),
    ]
    info = db_engine.register_staging_table(
        pred_table, col_defs, out_rows, source_name="ds_pipeline", source_type="ml_forecast", area="staging"
    )

    # Result table MUST include real history, not forecast rows alone
    view_start = chart_labels[0] if chart_labels else None
    view_end = win_end.isoformat() if win_end else (chart_labels[-1] if chart_labels else None)
    where = (
        f"WHERE forecast_date BETWEEN DATE '{view_start}' AND DATE '{view_end}' "
        if view_start and view_end else ""
    )
    if len(grouped) > 1:
        # Several real series: the chart sums them per date, so the table must too.
        # A raw LIMIT 1000 slice used to show only the first few dates and no forecast
        # rows at all. Full per-series detail stays in staging.<table> for inspection.
        view_sql = (
            f"SELECT CAST(forecast_date AS DATE) AS forecast_date, 'ALL' AS series_group, "
            f"ROUND(SUM(actual_value), 2) AS actual_value, ROUND(SUM(predicted_value), 2) AS predicted_value, "
            f"ROUND(SUM(lower_ci), 2) AS lower_ci, ROUND(SUM(upper_ci), 2) AS upper_ci, "
            f"BOOL_OR(is_forecast) AS is_forecast, ANY_VALUE(model_name) AS model_name "
            f"FROM staging.{quote_ident(pred_table)} {where}GROUP BY 1 ORDER BY 1 LIMIT 1000"
        )
    else:
        view_sql = (
            f"SELECT * FROM staging.{quote_ident(pred_table)} {where}ORDER BY forecast_date, series_group LIMIT 1000"
        )
    _, safe_sql, view_cols, view_rows, _ = db_engine.guardrail_and_execute(view_sql)
    view_forecast_rows = sum(1 for r in view_rows if len(r) > 6 and r[6]) if view_rows else 0

    avg_mae = round(sum(all_maes) / len(all_maes), 2) if all_maes else 0.0
    avg_rmse = round(sum(all_rmses) / len(all_rmses), 2) if all_rmses else 0.0
    avg_r2 = round(sum(all_r2s) / len(all_r2s), 4) if all_r2s else 0.0
    avg_mape = round(sum(m["mape"] for m in validations) / len(validations), 2) if validations else 0.0
    target_range = (
        f"{win_start.isoformat()} to {win_end.isoformat()}" if win_start and win_end else f"next {horizon} days"
    )

    return {
        "ok": True,
        "table": f"staging.{pred_table}",
        "table_name": pred_table,
        "row_count": info["row_count"],
        "train_rows": train_row_count,
        "forecast_rows": forecast_row_count,
        "requested_series": requested_series,
        "coverage_note": sparse_note,
        # Count forecast rows in the returned view, not across every series, so the
        # split always matches the rows actually shown (and can never go negative).
        "history_rows": max(0, len(view_rows) - view_forecast_rows) if view_rows else 0,
        "horizon": horizon,
        "target_date_range": target_range,
        "metric": metric,
        "series_count": len(grouped),
        "model_name": model_used,
        "model_label": model_label(model_used),
        "insights": insights,
        "diagnostics": diagnostics,
        "features": features_used,
        "outlier_points": outlier_total,
        "metrics": {"mae": avg_mae, "rmse": avg_rmse, "r2": avg_r2, "mape": avg_mape},
        "validation": validations[0] if validations else {},
        "sql": safe_sql,
        "columns": view_cols,
        "rows": view_rows,
        "chart": chart,
    }


def answer_trend_question(db_engine: MultiDBEngine, pred_table: str = "sales_forecast") -> dict[str, Any] | None:
    """Answer "are sales growing?" from the persisted forecast table with a SMALL aggregate.

    The old path let the SQL LLM dump the entire forecast table (545 rows) for this
    question. Here the monthly averages are computed deterministically in DuckDB and
    only a handful of rows reach the UI, together with a plain-English verdict.
    """
    if pred_table not in db_engine.staging_tables:
        return None
    sql = (
        f"SELECT strftime(CAST(forecast_date AS DATE), '%Y-%m') AS month, "
        f"ROUND(AVG(COALESCE(actual_value, predicted_value)), 2) AS avg_daily_sales, "
        f"COUNT(*) FILTER (WHERE actual_value IS NOT NULL) AS actual_days, "
        f"COUNT(*) FILTER (WHERE is_forecast) AS forecast_days "
        f"FROM staging.{quote_ident(pred_table)} "
        f"GROUP BY 1 ORDER BY 1 LIMIT 24"
    )
    ok, safe_sql, cols, rows, _err = db_engine.guardrail_and_execute(sql)
    if not ok or len(rows) < 2:
        return None

    months = [str(r[0]) for r in rows]
    avgs = [float(r[1] or 0.0) for r in rows]
    any_measured = [i for i, r in enumerate(rows) if int(r[2] or 0) > 0]
    # A month that is only partly measured (the forecast starts mid-month) averages
    # actuals together with predictions, which would distort the growth verdict, so
    # prefer the last two months that are essentially complete.
    complete = [i for i in any_measured if int(rows[i][2] or 0) >= 20]
    measured_idx = complete if len(complete) >= 2 else any_measured
    forecast_idx = [i for i, r in enumerate(rows) if int(r[3] or 0) > 0]
    parts: list[str] = []
    verdict = ""

    if len(measured_idx) >= 2:
        a, b = measured_idx[-2], measured_idx[-1]
        pct = ((avgs[b] / avgs[a] - 1.0) * 100.0) if avgs[a] else 0.0
        verdict = "essentially flat" if abs(pct) < 1.0 else (f"up {pct:.1f}%" if pct > 0 else f"down {abs(pct):.1f}%")
        parts.append(
            f"Measured: average daily sales went from {avgs[a]:,.0f} in {months[a]} to "
            f"{avgs[b]:,.0f} in {months[b]} ({verdict})."
        )

    if forecast_idx and measured_idx:
        f_avg = sum(avgs[i] for i in forecast_idx) / len(forecast_idx)
        last_meas = avgs[measured_idx[-1]]
        fpct = ((f_avg / last_meas - 1.0) * 100.0) if last_meas else 0.0
        parts.append(
            f"Forecast: {months[forecast_idx[0]]}–{months[forecast_idx[-1]]} averages {f_avg:,.0f}/day "
            f"({fpct:+.1f}% vs {months[measured_idx[-1]]})."
        )
        if not verdict:
            verdict = "essentially flat" if abs(fpct) < 1.0 else (f"up {fpct:.1f}%" if fpct > 0 else f"down {abs(fpct):.1f}%")
    elif not forecast_idx:
        parts.append("No forecast months in the table yet — run a prediction to see where sales are heading.")

    if not parts:
        return None
    chat = " ".join(parts)
    if verdict:
        chat += f" Verdict: sales are {verdict}."

    chart = {
        "type": "bar" if len(months) <= 24 else "line",
        "title": f"Average daily sales by month ({pred_table})",
        "xKey": "month",
        "x_label": "Month",
        "labels": months,
        "series": [{"name": "Avg daily sales", "data": [round(v, 2) for v in avgs]}],
        "data": [{"month": months[i], "Avg daily sales": round(avgs[i], 2)} for i in range(len(months))],
    }
    return {
        "ok": True,
        "sql": safe_sql,
        "columns": cols,
        "rows": rows,
        "chart": chart,
        "chat": chat,
        "verdict": verdict,
    }
