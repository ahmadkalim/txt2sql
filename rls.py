"""Row-level security (RLS) for arbitrary user SQL.

Policies are declared per table as ``{"fact_sales_line": {"column": "branch_id",
"values": [1, 2]}}``. Before execution the AST is rewritten so every reference to a
policed table — in joins, CTEs, subqueries and UNION branches — carries an
``alias.column IN (...)`` predicate. An empty allow-list means "see nothing".

Injecting at the AST level (instead of string-patching) means the filter cannot be
removed by aliasing, comments, nesting or a ``UNION`` rewrite.
"""
from __future__ import annotations

from typing import Any

from sqlglot import exp

Policy = dict[str, tuple[str, list[Any]]]

_ALLOWED_VALUE_TYPES = (str, int, float, bool)


def normalize_policies(raw: Any) -> Policy:
    """Validate a JSON policy document into ``{table: (column, values)}``."""
    out: Policy = {}
    if not isinstance(raw, dict):
        return out
    for table, spec in raw.items():
        if not isinstance(spec, dict):
            continue
        table_name = str(table or "").strip().lower()
        column = str(spec.get("column") or "").strip()
        if not table_name or not column:
            continue
        values = spec.get("values")
        if not isinstance(values, (list, tuple)):
            values = []
        clean = [v for v in values if isinstance(v, _ALLOWED_VALUE_TYPES)]
        out[table_name] = (column, clean)
    return out


def describe_policies(policies: Policy) -> str:
    """Human-readable summary for audit records (never contains row data)."""
    return ", ".join(f"{t}.{c} IN ({len(v)})" for t, (c, v) in sorted(policies.items()))


def _predicate(alias: str, column: str, values: list[Any]) -> exp.Expression:
    col = exp.column(column, table=alias)
    if not values:
        return exp.false()
    return exp.In(this=col, expressions=[exp.convert(v) for v in values])


def apply_row_policies(tree: exp.Expression, policies: Policy) -> tuple[exp.Expression, int]:
    """Inject row filters into every SELECT touching a policed table.

    Returns the rewritten tree and the number of predicates injected.
    """
    if not policies:
        return tree, 0

    applied = 0
    for table in list(tree.find_all(exp.Table)):
        name = (table.name or "").lower()
        policy = policies.get(name)
        if not policy:
            continue
        select = table.find_ancestor(exp.Select)
        if select is None:
            continue
        column, values = policy
        alias = table.alias_or_name or name
        predicate = _predicate(alias, column, values)
        predicate_sql = predicate.sql(dialect="duckdb").lower()
        where = select.args.get("where")
        if where is not None and predicate_sql in where.sql(dialect="duckdb").lower():
            continue
        select.where(predicate, copy=False)
        applied += 1
    return tree, applied


def denied_tables_in(tree: exp.Expression, denied: set[str]) -> str | None:
    """Return the first denied table referenced by the statement, if any."""
    if not denied:
        return None
    for table in tree.find_all(exp.Table):
        if (table.name or "").lower() in denied:
            return table.name
    return None
