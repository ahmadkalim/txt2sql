"""Formal bilingual SQL explanation prompt builder, sentence splitter, and line-by-line annotator."""
from __future__ import annotations

import re
from typing import Any

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?؟])\s+|\n+")

_BUSINESS_TABLE_NAMES = {
    "fact_sales_line": {"en": "Sales Line Items", "ar": "بنود المبيعات التفصيلية"},
    "fact_sales_header": {"en": "Sales Receipts", "ar": "فواتير المبيعات"},
    "dim_branch": {"en": "Store Branches", "ar": "الفروع"},
    "dim_product": {"en": "Products", "ar": "المنتجات"},
    "dim_customer": {"en": "Customers", "ar": "العملاء"},
    "dim_employee": {"en": "Employees", "ar": "الموظفون"},
    "dim_date": {"en": "Fiscal Calendar", "ar": "التقويم المالي"},
    "fact_inventory_daily": {"en": "Daily Inventory", "ar": "المخزون اليومي"},
    "fact_branch_target": {"en": "Branch Sales Targets", "ar": "أهداف مبيعات الفروع"},
    "agg_daily_branch_kpi": {"en": "Daily Branch Performance", "ar": "الأداء اليومي للفروع"},
}


def build_business_glossary(semantics: dict[str, Any] | None = None, lang: str = "en") -> str:
    """Build a schema-only mapping from raw table/column names to friendly business names."""
    lines: list[str] = []
    tables = (semantics or {}).get("tables") or {}
    for tbl, info in tables.items():
        if not isinstance(info, dict):
            continue
        friendly = _BUSINESS_TABLE_NAMES.get(tbl, {}).get(lang) or info.get("description") or tbl
        lines.append(f"- {tbl} -> {friendly}")
    if not lines:
        for tbl, names in _BUSINESS_TABLE_NAMES.items():
            lines.append(f"- {tbl} -> {names.get(lang, names['en'])}")
    return "\n".join(lines)


def build_explanation_prompts(
    *,
    question: str,
    sql: str,
    lang: str = "en",
    detail_level: str = "standard",
    semantics: dict[str, Any] | None = None,
    prior_sql: str = "",
    correction: str = "",
    executed: bool = True,
) -> tuple[str, str]:
    """Return (system_prompt, user_prompt) for a formal, schema-only SQL explanation."""
    glossary = build_business_glossary(semantics, lang)
    word_budget = {
        "shorter": "20 to 35 words (1-2 crisp sentences)",
        "standard": "40 to 75 words (2-4 natural sentences)",
        "more_detail": "120 to 180 words",
    }.get(detail_level, "40 to 75 words (2-4 natural sentences)")
    no_db_rule_en = (
        "- CRITICAL: No database is connected and the query was NOT run. Say plainly that the database is not connected so the query was not run here, then explain what the query will calculate and how it answers the question. Never speak as if you saw results.\n"
        if not executed
        else ""
    )
    no_db_rule_ar = (
        "- تنبيه مهم: لا توجد قاعدة بيانات متصلة ولم يتم تشغيل الاستعلام. قل بوضوح إن قاعدة البيانات غير متصلة لذلك لم يُشغّل الاستعلام هنا، ثم اشرح ما الذي سيحسبه الاستعلام وكيف يجيب على السؤال. لا تتحدث كأنك رأيت نتائج.\n"
        if not executed
        else ""
    )

    if lang == "ar":
        system = (
            "أنت مساعد تحليلات تتحدث مع المستخدم في مكالمة هاتفية مباشرة بأسلوب دافئ، طبيعي، ومباشر مثل خدمة العملاء المحترفة.\n"
            "قواعد إلزامية:\n"
            "- اشرح فقط ما يفعله الاستعلام المُرجع فعلياً استناداً إلى أوصاف الجداول والأعمدة المرفقة، ولا تخترع أي معلومات.\n"
            "- لا تصلك نتائج الاستعلام أبداً. لا تذكر أي أرقام نتائج أو مجاميع أو نسب أو أعداد أو تواريخ كنتيجة، ولا تخمّنها أو تحسبها.\n"
            "- لا تذكر SQL أو الاستعلامات أو أسماء الجداول والأعمدة البرمجية أو أي مصطلحات تقنية.\n"
            "- تحدث بعبارات طبيعية مباشرة (مثلاً: تمام، راجعت لك...) مع ذكر مصدر البيانات التجاري وكيف جرى احتسابها بإيجاز.\n"
            f"{no_db_rule_ar}"
            f"- الطول المطلوب: {word_budget}.\n"
            "الأسماء التجارية للجداول:\n"
            f"{glossary}"
        )
        if prior_sql and correction:
            user = (
                f"التعديل المطلوب: {correction or question}\n"
                f"الاستعلام السابق:\n{prior_sql}\n\n"
                f"الاستعلام المعدل:\n{sql}\n\n"
                "اشرح للمتصل بشكل طبيعي ومختصر ما الذي عدّلته ولماذا."
            )
        else:
            user = f"سؤال المستخدم: {question}\n\nاستعلام SQL:\n{sql}"
        return system, user

    system = (
        "You are a warm, professional live-call analyst speaking directly to the user on a phone call (like top-tier customer support).\n"
        "Mandatory rules:\n"
        "- Explain ONLY what the returned query actually does based strictly on the provided schema descriptions; never invent or guess.\n"
        "- You NEVER receive query results or row values. NEVER state, estimate, calculate, or invent result numbers, totals, ratios, counts, percentages, or dates. Only describe what the query will compute.\n"
        "- NEVER mention SQL, queries, tables, columns, filters, or technical jargon.\n"
        "- Speak naturally and conversationally (e.g., 'Okay, I checked that for you...'), briefly stating what business data you pulled and how it was grouped or scoped.\n"
        f"{no_db_rule_en}"
        f"- Target length: {word_budget}. Be concise and on-point.\n"
        "Business name mapping:\n"
        f"{glossary}"
    )
    if prior_sql and correction:
        user = (
            f"User correction: {correction or question}\n"
            f"Previous SQL:\n{prior_sql}\n\n"
            f"Revised SQL:\n{sql}\n\n"
            "Explain specifically WHAT changed between the previous and revised query and why, following the formal structure."
        )
    else:
        user = f"User question: {question}\n\nSQL query:\n{sql}"
    return system, user


def build_local_explanation(
    sql: str,
    semantics: dict[str, Any] | None = None,
    lang: str = "en",
    question: str = "",
    executed: bool = False,
) -> str:
    """Deterministic schema-only spoken explanation used when the model gives no text.

    It never reads results. It names the source, metrics, grouping and scope in plain
    words. When the query was not run, it says so and never states a result value.
    """
    tables: list[str] = []
    groups: list[str] = []
    metrics: list[str] = []
    branch_value = ""
    has_filter = False
    text_sql = sql or ""
    try:
        import sqlglot
        from sqlglot import exp

        tree = sqlglot.parse_one(text_sql, read="duckdb")
        for t in tree.find_all(exp.Table):
            nm = (t.name or "").strip()
            if nm and nm not in tables:
                tables.append(nm)
        for g in tree.find_all(exp.Group):
            for c in g.find_all(exp.Column):
                nm = (c.name or "").strip()
                if nm and nm not in groups:
                    groups.append(nm)
        for sel in tree.find_all(exp.Select):
            for e in sel.expressions:
                alias = e.alias if isinstance(e, exp.Alias) else ""
                if alias and alias.lower() not in {g.lower() for g in groups}:
                    if alias not in metrics:
                        metrics.append(alias)
        for eq in tree.find_all(exp.EQ):
            left, right = eq.this, eq.expression
            for col, lit in ((left, right), (right, left)):
                if isinstance(col, exp.Column) and isinstance(lit, exp.Literal):
                    cname = (col.name or "").lower()
                    if cname in ("branchcode", "branch_name", "branchname") and lit.is_string:
                        branch_value = str(lit.this or "").strip()
                        break
            if branch_value:
                break
        has_filter = tree.find(exp.Where) is not None
    except Exception:
        has_filter = bool(re.search(r"\bWHERE\b", text_sql, re.I))

    source_en = "the sales records"
    source_ar = "سجلات المبيعات"
    joined = " ".join(tables).lower()
    if "session" in joined or "shift" in joined:
        source_en = "the shift session records"
        source_ar = "سجلات الورديات"
    elif not tables:
        source_en = "the business data"
        source_ar = "بيانات الأعمال"

    try:
        from voice.narrator import _friendly_col

        group_names = [_friendly_col(g, lang) for g in groups if g]
        metric_names = [_friendly_col(m, lang) for m in metrics if m]
    except Exception:
        group_names = [g.replace("_", " ").lower() for g in groups if g]
        metric_names = [m.replace("_", " ").lower() for m in metrics if m]
    def _dedupe(items: list[str], limit: int) -> list[str]:
        out: list[str] = []
        for item in items:
            if item and item not in out:
                out.append(item)
            if len(out) >= limit:
                break
        return out

    group_names = _dedupe(group_names, 3)
    metric_names = _dedupe(metric_names, 4)

    if lang == "ar":
        ar_words = {
            "total": "إجمالي", "sales": "المبيعات", "sale": "المبيعات",
            "returns": "المرتجعات", "return": "المرتجعات", "ratio": "نسبة",
            "net": "صافي", "amount": "المبلغ", "count": "العدد",
            "average": "المتوسط", "avg": "المتوسط", "qty": "الكمية",
            "quantity": "الكمية", "percent": "النسبة المئوية", "to": "إلى",
        }

        def _ar_metric(name: str) -> str:
            words = re.sub(r"([a-z])([A-Z])", r"\1 \2", name).replace("_", " ").lower().split()
            mapped = [ar_words.get(w, w) for w in words]
            return " ".join(mapped).strip() or name

        metric_names = [_ar_metric(m) for m in metric_names]

        parts = [f"للإجابة على سؤالك، راجعت {source_ar}"]
        if metric_names:
            parts.append("لحساب " + " و".join(metric_names))
        if group_names:
            parts.append("مجمّعة حسب " + " و".join(group_names))
        if branch_value:
            parts.append(f"للفرع {branch_value}")
        elif has_filter:
            parts.append("وذلك ضمن النطاق المطلوب")
        sentence = "، ".join(parts) + "."
        if not executed:
            sentence += (
                " لا توجد قاعدة بيانات متصلة الآن، لذلك لا أستطيع رؤية النتائج أو قراءتها، ولن أخمّن الأرقام. "
                "شغّل هذا الاستعلام في SQL Server Management Studio على قاعدة BI_Data لترى القيم الدقيقة التي تجيب على سؤالك."
            )
        return sentence

    parts_en = [f"To answer your question, I looked at {source_en}"]
    if metric_names:
        parts_en.append("to work out " + " and ".join(metric_names))
    if group_names:
        parts_en.append("grouped by " + " and ".join(group_names))
    if branch_value:
        parts_en.append(f"for branch {branch_value}")
    elif has_filter:
        parts_en.append("within the scope you asked for")
    sentence_en = ", ".join(parts_en) + "."
    if not executed:
        sentence_en += (
            " No database is connected right now, so I cannot see or read any results, and I will not guess the numbers. "
            "Run this query in SQL Server Management Studio on the BI_Data database to see the exact values that answer your question."
        )
    return sentence_en


def split_sentences(text: str) -> list[str]:
    """Split streaming or complete text into speakable sentences (EN + AR including ؟)."""
    parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(text or "") if p and p.strip()]
    return parts


def extract_complete_sentences(buffer: str) -> tuple[list[str], str]:
    """Pop complete sentences ending with . ! ? ؟ or newline from a streaming buffer."""
    sentences: list[str] = []
    pattern = re.compile(r"(.+?[.!?؟](?:\s+|$)|\n+)", re.DOTALL)
    pos = 0
    for m in pattern.finditer(buffer):
        seg = m.group(0).strip()
        if seg:
            sentences.append(seg)
        pos = m.end()
    return sentences, buffer[pos:]


def annotate_sql_lines(sql: str, semantics: dict[str, Any] | None = None, lang: str = "en") -> list[dict[str, str]]:
    """Return line-by-line plain-language annotations for display alongside highlighted SQL."""
    out: list[dict[str, str]] = []
    for raw_line in (sql or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        up = line.upper()
        if up.startswith("WITH "):
            note = "تجهيز جدول مؤقت وسيط" if lang == "ar" else "Defines a temporary named step for the calculation"
        elif up.startswith("SELECT "):
            note = "تحديد المقاييس والأعمدة المطلوب عرضها" if lang == "ar" else "Selects the metrics and attributes to return"
        elif up.startswith("FROM "):
            note = "تحديد مصدر البيانات الرئيسي" if lang == "ar" else "Specifies the primary data source"
        elif "JOIN " in up:
            note = "ربط مصدر بيانات إضافي" if lang == "ar" else "Combines related records from another table"
        elif up.startswith("WHERE "):
            note = "تصفية السجلات وفق الشروط المحددة" if lang == "ar" else "Filters records to match the requested scope"
        elif up.startswith("GROUP BY "):
            note = "تجميع النتائج حسب الفئات المطلوبة" if lang == "ar" else "Groups rows to compute summary totals"
        elif up.startswith("HAVING "):
            note = "تصفية المجموعات بعد الاحتساب" if lang == "ar" else "Filters grouped totals after aggregation"
        elif up.startswith("ORDER BY "):
            note = "ترتيب النتائج النهائية" if lang == "ar" else "Sorts the final results"
        elif up.startswith("LIMIT "):
            note = "تحديد الحد الأقصى لعدد الصفوف" if lang == "ar" else "Caps the number of returned rows"
        else:
            note = "تفصيل إضافي ضمن الاستعلام" if lang == "ar" else "Query clause detail"
        out.append({"line": raw_line, "note": note})
    return out
