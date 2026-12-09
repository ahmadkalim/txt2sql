"""Deterministic, LOCAL reading of DuckDB query results.

Computed entirely locally with zero LLM data access. Automatically adapts time-series
units (/day, /week, /month) and handles mixed-sign/negative comparisons accurately.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Any

_ID_RE = re.compile(r"(^id$|_id$|^s_?no$|^no$|^index$|^row_?num$|^rank$|^code$|_code$)", re.I)
_MEASURE_HINT = re.compile(
    r"(sales|net_amt|amt|amount|revenue|units?|qty|quantity|count|margin|profit|total|"
    r"value|price|cost|spend|target|pct|percent|rate|budget)",
    re.I,
)
_CHANGE_HINT = re.compile(r"(change|delta|diff|variance|growth|pct|percent|rate_of)", re.I)
_PERCENT_NAME = re.compile(r"(pct|percent|_rate$|^rate|growth|share)", re.I)
_CHANGE_INTENT = re.compile(
    r"(declin\w*|grow\w*|lost|lose|loss|gain\w*|drop\w*|fell|fall\w*|increas\w*|decreas\w*|"
    r"change|improv\w*|worse|better|down|up\b|momentum)",
    re.I,
)
_BOTTOM_INTENT = re.compile(
    r"(bottom|lowest|smallest|fewest|least|worst|weakest|slowest|underperform\w*)",
    re.I,
)
# A limited list cannot state a true share of the whole, so only say it when asked.
_SHARE_INTENT = re.compile(
    r"(share|percent|proportion|mix|split|contribution)",
    re.I,
)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _cell(row: list[Any], i: int | None) -> Any:
    return row[i] if isinstance(i, int) and 0 <= i < len(row) else None


def _fmt(v: Any) -> str:
    if not _is_num(v):
        return "" if v is None else str(v)
    x = float(v)
    a = abs(x)
    if a >= 1e9:
        return f"{x / 1e9:,.2f}B"
    if a >= 1e6:
        return f"{x / 1e6:,.2f}M"
    if a >= 1e4:
        return f"{x / 1e3:,.1f}k"
    s = f"{x:,.2f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def _pct(x: float) -> str:
    return f"{x:+.1f}%"


def _iso_date(v: Any) -> str | None:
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


def _classify(columns: list[str], rows: list[list[Any]]) -> tuple[list[int], int | None, list[int]]:
    numeric: list[int] = []
    text: list[int] = []
    temporal: int | None = None
    for c in range(len(columns)):
        vals = [r[c] for r in rows if c < len(r) and r[c] is not None]
        if not vals:
            continue
        if all(_is_num(v) for v in vals):
            numeric.append(c)
            continue
        if all(_iso_date(v) for v in vals):
            if temporal is None:
                temporal = c
            continue
        text.append(c)
    return numeric, temporal, text


_FINANCIAL_HINT = re.compile(r"(sales|net_amt|revenue|profit|margin|amount|amt|cost|spend|value|budget)", re.I)
_COUNT_HINT = re.compile(r"(^count$|_count$|days_count|receipt_count|row_count)", re.I)


def _pick_measure(columns: list[str], numeric: list[int], question: str = "") -> int | None:
    pool = [i for i in numeric if not _ID_RE.search(columns[i] or "")]
    if not pool:
        return None
    q = (question or "").lower()
    wants_total = bool(re.search(r"\btotal\b", q))
    wants_avg = bool(re.search(r"\b(avg|average|mean)\b", q))
    wants_net = "net" in q

    def score(i: int) -> tuple[int, int, int, int, int]:
        col = (columns[i] or "").lower()
        is_fin = 1 if _FINANCIAL_HINT.search(col) else 0
        not_cnt = 0 if _COUNT_HINT.search(col) else 1
        q_match = 0
        if wants_total and "total" in col:
            q_match += 2
        if wants_avg and ("avg" in col or "average" in col):
            q_match += 2
        if wants_net and "net" in col:
            q_match += 2
        is_hint = 1 if _MEASURE_HINT.search(col) else 0
        return (is_fin, not_cnt, q_match, is_hint, -i)

    return max(pool, key=score)


def _pick_change(columns: list[str], numeric: list[int]) -> int | None:
    for i in numeric:
        if _CHANGE_HINT.search(columns[i] or "") and not _ID_RE.search(columns[i] or ""):
            return i
    return None


def _direction(v: float) -> str:
    if v > 0:
        return "rose"
    if v < 0:
        return "fell"
    return "was flat"


def _rank(
    columns: list[str],
    rows: list[list[Any]],
    label: int,
    key: int,
    change: bool,
    bottom: bool = False,
    share: bool = False,
) -> str:
    """Top 3 by `key`, with share of total (only when asked) and lead over #2."""
    name = columns[key]
    is_pct = bool(_PERCENT_NAME.search(name or ""))
    pairs = [(str(_cell(r, label)), float(_cell(r, key))) for r in rows if _is_num(_cell(r, key))]
    if len(pairs) < 2:
        return ""
    losses = change and all(v <= 0 for _, v in pairs)
    # Respect a bottom-N question: the engine returns those rows in ascending order.
    ascending = (
        bottom
        and not losses
        and len(pairs) >= 2
        and all(pairs[i][1] <= pairs[i + 1][1] for i in range(len(pairs) - 1))
        and pairs[0][1] < pairs[-1][1]
    )
    ordered = pairs if ascending else sorted(pairs, key=lambda p: p[1], reverse=not losses)
    head = ordered[:3]
    total = sum(v for _, v in pairs)
    all_non_neg = all(v >= 0 for _, v in pairs)
    if is_pct:
        shown = " · ".join(f"{nm} {_pct(v)}" for nm, v in head)
    elif change or not all_non_neg or total <= 0 or not share:
        shown = " · ".join(f"{nm} {_fmt(v)}" for nm, v in head)
    else:
        shown = " · ".join(
            f"{nm} {_fmt(v)} ({(v / total * 100.0):.0f}% of total)" for nm, v in head
        )
    if ascending:
        verb = f"Smallest {name}"
    else:
        verb = "Biggest drop" if losses else ("Biggest gain" if change else f"Largest {name}")
    out = f"{verb}: {shown}."
    if not change and not is_pct and all_non_neg and len(ordered) >= 2:
        if ascending and ordered[0][1] > 0:
            gap = (ordered[1][1] / ordered[0][1] - 1.0) * 100.0
            out += f" {ordered[1][0]} is above {ordered[0][0]} by {gap:.1f}%."
        elif ordered[1][1] > 0:
            gap = (ordered[0][1] / ordered[1][1] - 1.0) * 100.0
            out += f" {ordered[0][0]} leads {ordered[1][0]} by {gap:.1f}%."
    return out


def _detect_period_unit(sorted_date_strs: list[str]) -> tuple[str, str]:
    """Return (unit_suffix, singular_period_noun) from ISO dates/months."""
    if all(len(d) == 7 for d in sorted_date_strs):
        return "/month", "month"
    try:
        parsed = [date.fromisoformat(d[:10]) for d in sorted_date_strs]
        gaps = sorted((parsed[i + 1] - parsed[i]).days for i in range(len(parsed) - 1) if parsed[i + 1] > parsed[i])
        if gaps:
            med_gap = gaps[len(gaps) // 2]
            if med_gap >= 25:
                return "/month", "month"
            if 6 <= med_gap <= 8:
                return "/week", "week"
    except Exception:
        pass
    return "/day", "day"


def _timeseries(columns: list[str], rows: list[list[Any]], dt: int, measure: int) -> str:
    """First-vs-last reading using k-period means with accurate time granularity."""
    pairs: list[tuple[str, float]] = []
    for r in rows:
        d = _iso_date(r[dt]) if dt < len(r) else None
        v = r[measure] if measure < len(r) else None
        if d and _is_num(v):
            pairs.append((d, float(v)))
    if len(pairs) < 5 or len(pairs) != len(rows):
        return ""
    pairs.sort(key=lambda p: p[0])
    n = len(pairs)
    vals = [v for _, v in pairs]
    unit_suffix, unit_noun = _detect_period_unit([d for d, _ in pairs])
    k = max(1, min(7, n // 6))
    first = sum(vals[:k]) / k
    last = sum(vals[-k:]) / k
    mean = sum(vals) / n
    name = columns[measure]
    change = ((last / first - 1.0) * 100.0) if first else 0.0
    start, end = pairs[0][0], pairs[-1][0]
    lo, hi = min(vals), max(vals)

    def _per_period(v: float) -> str:
        return f"{_fmt(v)}{unit_suffix}" if not _PERCENT_NAME.search(name or "") else _fmt(v)

    plural = f"{unit_noun}s"
    first_w = f"first {k} {plural}" if k > 1 else f"first {unit_noun}"
    last_w = f"last {k} {plural}" if k > 1 else f"last {unit_noun}"
    return (
        f"{start} → {end}: {name} averaged {_per_period(mean)} (range {_fmt(lo)}–{_fmt(hi)}); "
        f"the {first_w} averaged {_per_period(first)} and the {last_w} {_per_period(last)} ({_pct(change)})."
    )


def _single(columns: list[str], row: list[Any]) -> str:
    order = [i for i in range(len(columns)) if i < len(row)]
    ordered = [i for i in order if not _is_num(row[i])] + [i for i in order if _is_num(row[i])]
    parts = []
    for i in ordered[:4]:
        val = row[i]
        if val is None:
            continue
        parts.append(f"{columns[i]} = {_fmt(val) if _is_num(val) else str(val).strip()}")
    if not parts:
        return ""
    return "Result: " + "; ".join(parts) + "."


def _two_way(columns: list[str], rows: list[list[Any]], label: int, measure: int | None, change: int | None) -> str:
    a, b = rows[0], rows[1]
    name_a = str(_cell(a, label)).strip()
    name_b = str(_cell(b, label)).strip()
    if not name_a or not name_b:
        return ""
    if change is not None and _is_num(_cell(a, change)) and _is_num(_cell(b, change)):
        va, vb = float(_cell(a, change)), float(_cell(b, change))
        is_pct = bool(_PERCENT_NAME.search(columns[change] or ""))
        fa = _pct(va) if is_pct else _fmt(va)
        fb = _pct(vb) if is_pct else _fmt(vb)
        out = f"{name_a} {_direction(va)} ({fa}) and {name_b} {_direction(vb)} ({fb})."
        if va and vb and (va > 0) == (vb > 0):
            faster = name_a if abs(va) > abs(vb) else name_b
            word = "growing" if va > 0 else "falling"
            out += f" {faster} is {word} faster ({fa} vs {fb})."
        elif va and vb:
            out += " They moved in opposite directions."
        return out
    if measure is None:
        return ""
    va = float(_cell(a, measure)) if _is_num(_cell(a, measure)) else None
    vb = float(_cell(b, measure)) if _is_num(_cell(b, measure)) else None
    if va is None or vb is None:
        return ""
    name = columns[measure]
    out = f"{name}: {name_a} = {_fmt(va)}, {name_b} = {_fmt(vb)}."
    if vb != 0 and (va >= 0) == (vb > 0):
        out += f" {name_a} is {abs(va / vb - 1.0) * 100.0:.1f}% {'higher' if va >= vb else 'lower'} than {name_b}."
    elif va != vb:
        out += f" {name_a} is {_fmt(abs(va - vb))} {'higher' if va > vb else 'lower'} than {name_b}."
    return out


def interpret_results(question: str, columns: list[str], rows: list[list[Any]]) -> str:
    """Return one short, factual sentence about the rows, or "" when unsure."""
    if not columns or not rows:
        return ""
    n = len(rows)
    numeric, temporal, text = _classify(columns, rows)
    if not numeric:
        return ""

    measure = _pick_measure(columns, numeric, question)
    change = _pick_change(columns, numeric)
    label = temporal if temporal is not None else (text[0] if text else None)

    out = ""
    if n == 1:
        out = _single(columns, rows[0])
    elif n == 2 and label is not None:
        out = _two_way(columns, rows, label, measure if measure != label else None, change)
    elif 2 <= n <= 25 and label is not None and temporal is None and measure is not None:
        intent = bool(_CHANGE_INTENT.search(question or ""))
        key = change if (intent and change is not None) else measure
        bottom = bool(_BOTTOM_INTENT.search(question or ""))
        share = bool(_SHARE_INTENT.search(question or ""))
        out = _rank(columns, rows, label, key, change=(key == change), bottom=bottom, share=share)
    elif temporal is not None and measure is not None:
        uniq = len({_iso_date(r[temporal]) for r in rows if temporal < len(r)})
        if uniq == n:
            out = _timeseries(columns, rows, temporal, measure)
    if not out and measure is not None and n >= 3:
        vals = [float(r[measure]) for r in rows if _is_num(r[measure] if measure < len(r) else None)]
        if len(vals) == n:
            mean = sum(vals) / n
            out = (
                f"{columns[measure]}: average {_fmt(mean)}, "
                f"range {_fmt(min(vals))}–{_fmt(max(vals))} across {n} rows."
            )

    out = re.sub(r"\s+", " ", out).strip()
    if len(out) > 420:
        out = out[:417].rsplit(" ", 1)[0] + "…"
    return out
