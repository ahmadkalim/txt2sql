"""Deterministic bilingual (EN / AR) executive result narration computed locally without any LLM.

The text is written for speech: short natural sentences, full number words
("1.2 million", "12.5 percent") and business names instead of column codes.
It always carries the ``contains_data`` scope, so it only goes to local TTS.
"""
from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any

from result_interpreter import _classify, _iso_date, _is_num, _pick_measure
from voice.privacy import TTS_SCOPE_CONTAINS_DATA

_AR_MONTHS = {
    1: "يناير", 2: "فبراير", 3: "مارس", 4: "أبريل", 5: "مايو", 6: "يونيو",
    7: "يوليو", 8: "أغسطس", 9: "سبتمبر", 10: "أكتوبر", 11: "نوفمبر", 12: "ديسمبر",
}

_EN_LABELS = {
    "net": "net sales", "net sales": "net sales", "gross": "gross sales",
    "gross sales": "gross sales", "disc": "discount", "discount": "discount",
    "tot amt paid": "total paid", "total paid": "total paid", "total amount paid": "total paid",
    "invoice no": "invoice count", "invoice count": "invoice count", "invoices": "invoice count",
    "invoice count distinct invoice no": "invoice count", "count": "count",
    "branch name": "branch", "branch": "branch", "branch code": "branch",
    "am name": "area manager", "area manager": "area manager",
    "user name": "cashier", "cashier": "cashier",
    "business date": "day", "business day": "day", "invoice date": "date",
    "account name": "revenue account", "sales": "sales", "revenue": "revenue",
    "sales channel": "sales channel", "channel type": "sales channel",
    "gross margin": "gross margin", "total sales": "total sales",
    "member code": "loyalty member", "loyalty tier": "loyalty tier",
    "points redeemed": "points redeemed", "points gained": "points gained",
}

_AR_LABELS = {
    "net": "صافي المبيعات", "net sales": "صافي المبيعات", "gross": "إجمالي المبيعات",
    "gross sales": "إجمالي المبيعات", "disc": "الخصومات", "discount": "الخصومات",
    "tot amt paid": "إجمالي المدفوع", "total paid": "إجمالي المدفوع",
    "total amount paid": "إجمالي المدفوع", "invoice no": "عدد الفواتير",
    "invoice count": "عدد الفواتير", "invoices": "عدد الفواتير",
    "invoice count distinct invoice no": "عدد الفواتير", "count": "العدد",
    "branch name": "الفرع", "branch": "الفرع", "branch code": "الفرع",
    "am name": "مدير المنطقة", "area manager": "مدير المنطقة",
    "user name": "الكاشير", "cashier": "الكاشير", "business date": "اليوم",
    "business day": "اليوم", "invoice date": "التاريخ", "account name": "حساب الإيراد",
    "sales": "المبيعات", "revenue": "الإيرادات", "sales channel": "قناة البيع",
    "channel type": "قناة البيع", "total sales": "إجمالي المبيعات",
    "member code": "عضو الولاء", "loyalty tier": "فئة الولاء",
    "points redeemed": "النقاط المستبدلة", "points gained": "النقاط المكتسبة",
}

_ABBREV = {
    "amt": "amount", "disc": "discount", "tot": "total", "no": "number",
    "cnt": "count", "qty": "quantity", "pct": "percent", "avg": "average",
}

_PERCENT_COL_RE = re.compile(r"(pct|percent|_rate$|^rate|growth|share|margin)", re.I)
_BOTTOM_RE = re.compile(r"\b(bottom|lowest|smallest|fewest|least|worst|weakest)\b", re.I)
_BOTTOM_AR_RE = re.compile(r"أقل|أدنى|الأضعف")


def _split_col(col: str) -> list[str]:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", col or "")
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    s = s.replace("_", " ").lower()
    return [w for w in re.findall(r"[a-z0-9]+", s) if w]


def _friendly_key(col: str) -> str:
    words = [_ABBREV.get(w, w) for w in _split_col(col)]
    base = " ".join(words).strip()
    for prefix in ("sum ", "average ", "total "):
        if base.startswith(prefix) and base not in _EN_LABELS:
            trimmed = base[len(prefix):].strip()
            if trimmed in _EN_LABELS:
                return trimmed
    return base


def _friendly_col(col: str, lang: str = "en") -> str:
    key = _friendly_key(col)
    if lang == "ar":
        return _AR_LABELS.get(key, key or "القيمة")
    return _EN_LABELS.get(key, key or "value")


def _plural_en(noun: str) -> str:
    w = (noun or "item").strip()
    if not w:
        return "items"
    if w.endswith(("ch", "sh", "s", "x", "z")):
        return w + "es"
    if w.endswith("y") and not w.endswith(("ay", "ey", "oy", "uy")) and len(w) > 1:
        return w[:-1] + "ies"
    if w.endswith("s"):
        return w
    return w + "s"


def format_number(val: Any, lang: str = "en") -> str:
    """Compact numeric format for on-screen labels."""
    if not _is_num(val):
        return "" if val is None else str(val)
    x = float(val)
    if lang == "ar":
        if abs(x) >= 1e9:
            return f"{x / 1e9:,.2f} مليار"
        if abs(x) >= 1e6:
            return f"{x / 1e6:,.2f} مليون"
        return f"{x:,.2f}".rstrip("0").rstrip(".")
    if abs(x) >= 1e9:
        return f"{x / 1e9:,.2f}B"
    if abs(x) >= 1e6:
        return f"{x / 1e6:,.2f}M"
    if abs(x) >= 1e4:
        return f"{x / 1e3:,.1f}k"
    return f"{x:,.2f}".rstrip("0").rstrip(".")


def _trim(x: float, digits: int = 2) -> str:
    s = f"{x:,.{digits}f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def _spoken_number(val: Any, lang: str = "en") -> str:
    """Speech-friendly number: full magnitude words, never k/M/B symbols."""
    if not _is_num(val):
        return "" if val is None else str(val)
    x = float(val)
    a = abs(x)
    if lang == "ar":
        if a >= 1e9:
            return f"{_trim(x / 1e9)} مليار"
        if a >= 1e6:
            return f"{_trim(x / 1e6)} مليون"
        if a >= 1e4:
            return f"{_trim(x / 1e3, 1)} ألف"
        return f"{x:,.2f}".rstrip("0").rstrip(".")
    if a >= 1e9:
        return f"{_trim(x / 1e9)} billion"
    if a >= 1e6:
        return f"{_trim(x / 1e6)} million"
    if a >= 1e4:
        return f"{_trim(x / 1e3, 1)} thousand"
    return f"{x:,.2f}".rstrip("0").rstrip(".")


def _spoken_value(val: Any, lang: str = "en", *, percent: bool = False) -> str:
    if _is_num(val):
        num = _spoken_number(val, lang)
        if percent:
            return f"{num} بالمائة" if lang == "ar" else f"{num} percent"
        return num
    if _iso_date(val):
        return format_date_str(val, lang)
    return "" if val is None else str(val).strip()


def format_date_str(val: Any, lang: str = "en") -> str:
    iso = _iso_date(val)
    if not iso:
        return str(val)
    if lang == "ar":
        try:
            parts = iso.split("-")
            yr, mo = int(parts[0]), int(parts[1])
            mo_name = _AR_MONTHS.get(mo, str(mo))
            if len(parts) == 3:
                return f"{int(parts[2])} {mo_name} {yr}"
            return f"{mo_name} {yr}"
        except Exception:
            return iso
    try:
        if len(iso) == 10:
            dt = datetime.strptime(iso, "%Y-%m-%d")
            return f"{dt.strftime('%B')} {dt.day}, {dt.year}"
        if len(iso) == 7:
            return datetime.strptime(iso, "%Y-%m").strftime("%B %Y")
    except Exception:
        pass
    return iso


def _join_list(items: list[str], lang: str = "en") -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if lang == "ar":
        return "، ".join(items[:-1]) + f" و{items[-1]}"
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def _is_percent_col(columns: list[str], idx: int | None) -> bool:
    if idx is None or idx >= len(columns):
        return False
    return bool(_PERCENT_COL_RE.search(columns[idx] or ""))


def _label_for_cell(val: Any, lang: str) -> str:
    if val is None:
        return "غير محدد" if lang == "ar" else "unknown"
    if _iso_date(val):
        return format_date_str(val, lang)
    return str(val).strip()


def _speak_time_series(
    rows_sorted: list[list[Any]],
    temporal: int,
    meas_idx: int,
    columns: list[str],
    lang: str,
) -> str:
    pairs = []
    for r in rows_sorted:
        d = _iso_date(r[temporal]) if temporal < len(r) else None
        v = r[meas_idx] if meas_idx < len(r) else None
        if d and _is_num(v):
            pairs.append((d, float(v)))
    if len(pairs) < 2:
        return ""
    first_d, first_v = pairs[0]
    last_d, last_v = pairs[-1]
    vals = [v for _, v in pairs]
    total = sum(vals)
    avg = total / len(vals)
    measure = _friendly_col(columns[meas_idx], lang)
    pct = _is_percent_col(columns, meas_idx)
    if lang == "ar":
        parts = [
            f"خلال الفترة من {_label_for_cell(first_d, lang)} إلى {_label_for_cell(last_d, lang)}، "
            f"انتقل {measure} من {_spoken_value(first_v, lang, percent=pct)} "
            f"إلى {_spoken_value(last_v, lang, percent=pct)}."
        ]
        if abs(first_v) > 1e-9 and (first_v > 0) == (last_v > 0):
            change = (last_v - first_v) / abs(first_v) * 100.0
            if change > 0.05:
                parts.append(f"أي بزيادة قدرها {_trim(abs(change), 1)} بالمائة.")
            elif change < -0.05:
                parts.append(f"أي بانخفاض قدرها {_trim(abs(change), 1)} بالمائة.")
            else:
                parts.append("أي دون تغيير يُذكر.")
        elif first_v == 0 and last_v != 0:
            parts.append("بدايةً من الصفر.")
        if len(pairs) >= 3:
            hi_d, hi_v = max(pairs, key=lambda p: p[1])
            lo_d, lo_v = min(pairs, key=lambda p: p[1])
            parts.append(
                f"أعلى قيمة كانت {_spoken_value(hi_v, lang, percent=pct)} في {_label_for_cell(hi_d, lang)}، "
                f"وأدنى قيمة {_spoken_value(lo_v, lang, percent=pct)} في {_label_for_cell(lo_d, lang)}، "
                f"بمتوسط {_spoken_value(avg, lang, percent=pct)}."
            )
        else:
            parts.append(f"المتوسط هو {_spoken_value(avg, lang, percent=pct)}.")
        return " ".join(parts)

    parts = [
        f"From {_label_for_cell(first_d, lang)} to {_label_for_cell(last_d, lang)}, "
        f"{measure} moved from {_spoken_value(first_v, lang, percent=pct)} "
        f"to {_spoken_value(last_v, lang, percent=pct)}."
    ]
    if abs(first_v) > 1e-9 and (first_v > 0) == (last_v > 0):
        change = (last_v - first_v) / abs(first_v) * 100.0
        if math.isfinite(change):
            if change > 0.05:
                parts.append(f"That's an increase of {_trim(abs(change), 1)} percent.")
            elif change < -0.05:
                parts.append(f"That's a decrease of {_trim(abs(change), 1)} percent.")
            else:
                parts.append("That's essentially flat.")
    elif first_v == 0 and last_v != 0:
        parts.append("It started from zero.")
    if len(pairs) >= 3:
        hi_d, hi_v = max(pairs, key=lambda p: p[1])
        lo_d, lo_v = min(pairs, key=lambda p: p[1])
        parts.append(
            f"The high point was {_spoken_value(hi_v, lang, percent=pct)} on {_label_for_cell(hi_d, lang)}, "
            f"and the low point was {_spoken_value(lo_v, lang, percent=pct)} on {_label_for_cell(lo_d, lang)}."
        )
    parts.append(f"The average over the period is {_spoken_value(avg, lang, percent=pct)}.")
    return " ".join(parts)


def _speak_ranked(
    rows_in: list[list[Any]],
    lbl_idx: int,
    meas_idx: int,
    columns: list[str],
    lang: str,
    *,
    bottom: bool,
) -> str:
    pct_col = _is_percent_col(columns, meas_idx)
    pairs: list[tuple[str, float]] = []
    for r in rows_in:
        if meas_idx < len(r) and _is_num(r[meas_idx]) and lbl_idx < len(r):
            label = _label_for_cell(r[lbl_idx], lang)
            if label:
                pairs.append((label, float(r[meas_idx])))
    if len(pairs) < 2:
        return ""
    vals_in_order = [v for _, v in pairs]
    already_asc = all(vals_in_order[i] <= vals_in_order[i + 1] for i in range(len(vals_in_order) - 1))
    if bottom:
        ordered = pairs if already_asc else sorted(pairs, key=lambda p: p[1])
    else:
        ordered = sorted(pairs, key=lambda p: p[1], reverse=True)

    group_noun = _friendly_col(columns[lbl_idx], lang)
    measure = _friendly_col(columns[meas_idx], lang)
    n = len(ordered)
    total = sum(v for _, v in ordered)
    avg = total / n
    countable = not pct_col and not re.search(r"\b(avg|average|rate|ratio)\b", measure)

    top_label, top_val = ordered[0]
    second_label, second_val = ordered[1]

    def fv(v: float) -> str:
        return _spoken_value(v, lang, percent=pct_col)

    if lang == "ar":
        dir_word = "في الأدنى" if bottom else "في الصدارة"
        parts = [
            f"إذا نظرنا إلى {measure} حسب {group_noun}، "
            f"يأتي {top_label} {dir_word} بقيمة {fv(top_val)}."
        ]
        if n == 2:
            parts.append(f"ويليه {second_label} بقيمة {fv(second_val)}.")
        else:
            third_label, third_val = ordered[2]
            parts.append(
                f"ويليه {second_label} بقيمة {fv(second_val)}، ثم {third_label} بقيمة {fv(third_val)}."
            )
            if n >= 4:
                last_label, last_val = ordered[-1]
                if bottom:
                    parts.append(f"وفي المقابل يأتي {last_label} في الأعلى بقيمة {fv(last_val)}.")
                else:
                    parts.append(f"وفي الطرف الآخر يأتي {last_label} بقيمة {fv(last_val)}.")
        if countable and total > 0:
            parts.append(
                f"وبشكل إجمالي، يبلغ مجموع القيم {fv(total)} بمتوسط {fv(avg)} لكل {group_noun}."
            )
        else:
            parts.append(f"والمتوسط العام هو {fv(avg)}.")
        return " ".join(parts)

    parts = [
        f"Looking at {measure} by {group_noun}, {top_label} comes out on top at {fv(top_val)}."
        if not bottom
        else f"Looking at {measure} by {group_noun}, {top_label} is the lowest at {fv(top_val)}."
    ]
    if n == 2:
        parts.append(f"{second_label} follows at {fv(second_val)}.")
    else:
        third_label, third_val = ordered[2]
        parts.append(f"{second_label} follows at {fv(second_val)}, then {third_label} at {fv(third_val)}.")
        if n >= 4:
            last_label, last_val = ordered[-1]
            edge = "The highest" if bottom else "The lowest"
            parts.append(f"{edge} is {last_label} at {fv(last_val)}.")
    if countable and total > 0:
        parts.append(
            f"All {n} together total {fv(total)} in {measure}, an average of {fv(avg)} per {group_noun}."
        )
    else:
        parts.append(f"The average across all {n} is {fv(avg)}.")
    return " ".join(parts)


def narrate_results(
    columns: list[str],
    rows: list[list[Any]],
    *,
    question: str = "",
    lang: str = "en",
) -> dict[str, Any]:
    """Build a natural, conversational EN or MSA Arabic executive narration. Always contains_data."""
    n = len(rows or [])
    if n == 0 or not columns:
        text = (
            "راجعت السجلات، ولا يوجد أي شيء يطابق هذه المعايير تماماً. يمكنني توسيع الفترة الزمنية أو تجربة شرط آخر إن أحببت."
            if lang == "ar"
            else "I checked the records, and nothing matches those exact filters. I can widen the date range or try a slightly different filter if you like."
        )
        return {"text": text, "scope": TTS_SCOPE_CONTAINS_DATA, "row_count": 0}

    numeric, temporal, text_cols = _classify(columns, rows)
    meas_idx = _pick_measure(columns, numeric, question)
    lbl_idx = text_cols[0] if text_cols else temporal
    q = question or ""
    bottom = bool(_BOTTOM_RE.search(q) or _BOTTOM_AR_RE.search(q))

    # One scalar value
    if n == 1 and len(columns) == 1:
        val = rows[0][0]
        label = _friendly_col(columns[0], lang)
        if _is_num(val) and not _is_percent_col(columns, 0):
            verb = "come to" if lang == "en" and label.endswith("s") else "comes to"
            text = (
                f"قيمة {label} هي {_spoken_value(val, lang)}."
                if lang == "ar"
                else f"{label[:1].upper() + label[1:]} {verb} {_spoken_value(val, lang)}."
            )
        else:
            text = (
                f"قيمة {label} هي {_spoken_value(val, lang, percent=_is_percent_col(columns, 0))}."
                if lang == "ar"
                else f"The {label} is {_spoken_value(val, lang, percent=_is_percent_col(columns, 0))}."
            )
        return {"text": text, "scope": TTS_SCOPE_CONTAINS_DATA, "row_count": 1}

    # Single row with several columns
    if n == 1:
        bits_en: list[str] = []
        bits_ar: list[str] = []
        for i in range(min(len(columns), 4)):
            v = rows[0][i] if i < len(rows[0]) else None
            if v is None:
                continue
            label = _friendly_col(columns[i], lang)
            val = _spoken_value(v, lang, percent=_is_percent_col(columns, i))
            if lang == "ar":
                bits_ar.append(f"{label} هو {val}")
            else:
                bits_en.append(f"the {label} is {val}")
        if lang == "ar":
            text = "إليك النتيجة: " + "، و".join(bits_ar) + "." if bits_ar else "النتيجة جاهزة."
        else:
            text = "Here's the result: " + _join_list(bits_en, "en") + "." if bits_en else "The result is ready."
        return {"text": text, "scope": TTS_SCOPE_CONTAINS_DATA, "row_count": 1}

    # Text / directory list with no numeric measure (for example names of area managers)
    if meas_idx is None and lbl_idx is not None:
        subject = _friendly_col(columns[lbl_idx], lang)
        items = [
            _label_for_cell(r[lbl_idx], lang)
            for r in rows
            if lbl_idx < len(r) and r[lbl_idx] is not None and str(r[lbl_idx]).strip()
        ]
        shown = items[:8]
        joined = _join_list(shown, lang)
        if lang == "ar":
            if len(items) > len(shown):
                text = f"وجدت {len(items)} من {subject}. أول {len(shown)} هي: {joined}."
            else:
                text = f"إليك {subject} ({len(items)}): {joined}."
        else:
            plural = _plural_en(subject)
            if len(items) > len(shown):
                text = f"I found {len(items)} {plural}. The first {len(shown)} are {joined}."
            else:
                text = f"Here are the {plural} I found: {joined}."
        return {"text": text, "scope": TTS_SCOPE_CONTAINS_DATA, "row_count": n}

    # Time series
    if temporal is not None and meas_idx is not None and temporal != meas_idx:
        ordered_rows = sorted(
            rows,
            key=lambda r: _iso_date(r[temporal]) or "" if temporal < len(r) else "",
        )
        ts = _speak_time_series(ordered_rows, temporal, meas_idx, columns, lang)
        if ts:
            return {"text": ts, "scope": TTS_SCOPE_CONTAINS_DATA, "row_count": n}

    # Ranked categories (branch, cashier, channel, ...)
    if lbl_idx is not None and meas_idx is not None and lbl_idx != meas_idx:
        ranked = _speak_ranked(rows, lbl_idx, meas_idx, columns, lang, bottom=bottom)
        if ranked:
            return {"text": ranked, "scope": TTS_SCOPE_CONTAINS_DATA, "row_count": n}

    # Fallback for a numeric list without a label
    if meas_idx is not None:
        vals = [float(r[meas_idx]) for r in rows if meas_idx < len(r) and _is_num(r[meas_idx])]
        if vals:
            measure = _friendly_col(columns[meas_idx], lang)
            pct = _is_percent_col(columns, meas_idx)
            avg = sum(vals) / len(vals)
            if lang == "ar":
                text = (
                    f"بلغ متوسط {measure} {_spoken_value(avg, lang, percent=pct)}، "
                    f"وتراوحت القيم بين {_spoken_value(min(vals), lang, percent=pct)} "
                    f"و{_spoken_value(max(vals), lang, percent=pct)}."
                )
            else:
                text = (
                    f"The average {measure} is {_spoken_value(avg, lang, percent=pct)}, "
                    f"ranging from {_spoken_value(min(vals), lang, percent=pct)} "
                    f"to {_spoken_value(max(vals), lang, percent=pct)}."
                )
            return {"text": text, "scope": TTS_SCOPE_CONTAINS_DATA, "row_count": n}

    if lang == "ar":
        text = "تم استرجاع النتائج وعرضها على الشاشة."
    else:
        text = "I've pulled the results and put them on your screen."
    return {"text": text, "scope": TTS_SCOPE_CONTAINS_DATA, "row_count": n}
