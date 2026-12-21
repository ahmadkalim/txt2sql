"""Schema pack: the organization database structure, kept in this code base.

The hosted API never reads the schema from a user upload. It loads:

    schema/schema.sql       -- table and column definitions (DDL only)
    schema/semantics.json   -- descriptions, grain, joins, enums, business rules
    schema/schema.sha256    -- checksum of schema.sql, to detect a silent edit
    schema/VERSION          -- optional free-text version label

The pack is the only structure the model sees. No rows, no counts, no values.

Commands:
    python schema_pack.py --stamp       rewrite schema.sha256 after an edit
    python schema_pack.py --show        print the prompt block and the table list
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

import branches as _branches
from db_engine import FORBIDDEN_KW, _tree_has_forbidden_calls

BASE_DIR = Path(__file__).resolve().parent
SCHEMA_DIR = Path(os.environ.get("SCHEMA_DIR", "").strip() or BASE_DIR / "schema")

_READ_TYPES = (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)


class SchemaPackError(RuntimeError):
    """The schema pack is missing, unreadable or does not match its checksum."""


@dataclass
class SchemaPack:
    version: str
    dialect: str
    ddl: str
    semantics: dict[str, Any]
    checksum: str
    tables: dict[str, list[str]] = field(default_factory=dict)

    # ---- prompt text -------------------------------------------------------
    def dialect_text(self) -> str:
        """Target SQL dialect and its hard rules. The model writes this dialect."""
        title = str(self.semantics.get("dialect_title") or self.dialect)
        rules = [str(r).strip() for r in (self.semantics.get("dialect_rules") or []) if str(r).strip()]
        lines = [f"TARGET SQL DIALECT: {title}. Write every query in this dialect."]
        lines.extend(f"- {r}" for r in rules)
        return "\n".join(lines)

    def prompt_block(self) -> str:
        """Structure-only prompt text: dialect, DDL, table notes, joins, enums, coverage."""
        lines = [
            f"=== SCHEMA PACK (version {self.version}) ===",
            self.dialect_text(),
            "",
            "Tables:",
        ]
        cols_by_table = {t.lower(): c for t, c in self.tables.items()}
        for tbl, info in (self.semantics.get("tables") or {}).items():
            if not isinstance(info, dict):
                continue
            cols = cols_by_table.get(tbl.lower(), [])
            head = f"- {tbl}"
            if info.get("grain"):
                head += f" | grain: {info['grain']}"
            lines.append(head)
            if info.get("description"):
                lines.append(f"    purpose: {info['description']}")
            if info.get("synonyms"):
                lines.append(f"    also called: {', '.join(map(str, info['synonyms']))}")
            for col, note in (info.get("columns") or {}).items():
                lines.append(f"    {col}: {note}")
            for j in info.get("joins") or []:
                lines.append(f"    join: {j}")
        documented = {k.lower() for k in (self.semantics.get("tables") or {})}
        for tbl, cols in sorted(self.tables.items()):
            if tbl.lower() in documented:
                continue
            lines.append(f"- {tbl}")
            lines.append(f"    columns: {', '.join(cols)}")

        enums = self.semantics.get("enums") or {}
        if enums:
            lines.append("")
            lines.append("Allowed enum values:")
            for col, vals in enums.items():
                lines.append(f"- {col}: {', '.join(map(str, vals))}")

        branch_list = _branches.list_text()
        if branch_list:
            lines.append("")
            lines.append(branch_list)

        rules = [r for r in (self.semantics.get("rules") or []) if str(r).strip()]
        if rules:
            lines.append("")
            lines.append("Business rules:")
            lines.extend(f"- {r}" for r in rules)

        return "\n".join(lines)

    def semantics_text(self) -> str:
        """Short ownership hint: which table answers which kind of question."""
        lines = ["Schema column roles (structure only, zero live values):"]
        for tbl, info in (self.semantics.get("tables") or {}).items():
            if isinstance(info, dict) and info.get("description"):
                lines.append(f"- {tbl}: {info['description']}")
        return "\n".join(lines) if len(lines) > 1 else ""

    def coverage_text(self) -> str:
        cov = self.semantics.get("coverage") or {}
        start, end = cov.get("data_start"), cov.get("data_end")
        if start and end:
            return f"{start} to {end}"
        return ""

    def table_names(self) -> list[str]:
        return sorted(self.tables)

    def digest(self) -> str:
        return f"{self.version}:{self.checksum[:12]}"


_CACHE: dict[str, tuple[float, SchemaPack]] = {}
_CACHE_TTL = 60.0


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _clean_ident(name: str) -> str:
    """Remove the quoting around one identifier: [x], "x", `x` or plain x."""
    name = (name or "").strip()
    if len(name) >= 2 and name[0] in "[\"`" and name[-1] in "]\"`":
        return name[1:-1].strip()
    return name.strip('"[]`')


def _split_top_level(body: str) -> list[str]:
    """Split a CREATE TABLE body on the commas that are not inside ( ) or [ ]."""
    parts: list[str] = []
    depth = 0
    in_bracket = False
    buf: list[str] = []
    for ch in body:
        if ch == "[":
            in_bracket = True
        elif ch == "]":
            in_bracket = False
        if not in_bracket:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append("".join(buf))
                buf = []
                continue
        buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


def _split_ddl(ddl: str) -> dict[str, list[str]]:
    """Return {table: [column, ...]} from CREATE TABLE statements.

    Reads both plain SQL and SQL Server scripts: [dbo].[Table] names, GO separators,
    IDENTITY(1,1), and a trailing ON [PRIMARY] after the closing parenthesis.
    """
    tables: dict[str, list[str]] = {}
    body = "\n".join(
        line for line in ddl.splitlines() if not line.lstrip().startswith("--")
    )
    pattern = r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\[\]\"`\w.]+)\s*\("
    for m in re.finditer(pattern, body, re.I):
        name = _clean_ident(m.group(1).split(".")[-1])
        depth = 1
        i = m.end()
        buf: list[str] = []
        in_bracket = False
        while i < len(body) and depth:
            ch = body[i]
            if ch == "[":
                in_bracket = True
            elif ch == "]":
                in_bracket = False
            elif not in_bracket and ch == "(":
                depth += 1
            elif not in_bracket and ch == ")":
                depth -= 1
                if depth == 0:
                    break
            buf.append(ch)
            i += 1
        cols: list[str] = []
        for part in _split_top_level("".join(buf)):
            part = part.strip()
            if not part:
                continue
            tok = _clean_ident(part.split(None, 1)[0])
            if tok.upper() in (
                "PRIMARY", "FOREIGN", "UNIQUE", "CONSTRAINT", "CHECK", "INDEX", "KEY", "PERIOD"
            ):
                continue
            cols.append(tok)
        if cols:
            tables[name] = cols
    return tables


def load_pack(strict: bool = False, force: bool = False) -> SchemaPack:
    """Load and verify the schema pack. Raises SchemaPackError when it is unusable."""
    ddl_path = SCHEMA_DIR / "schema.sql"
    sem_path = SCHEMA_DIR / "semantics.json"
    if not ddl_path.exists() or not sem_path.exists():
        raise SchemaPackError(
            f"Schema pack missing. Put schema.sql and semantics.json in {SCHEMA_DIR}."
        )
    key = str(SCHEMA_DIR)
    now = time.monotonic()
    cached = _CACHE.get(key)
    if cached and not force and now - cached[0] < _CACHE_TTL:
        return cached[1]

    ddl = ddl_path.read_text(encoding="utf-8")
    try:
        semantics = json.loads(sem_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SchemaPackError(f"semantics.json is not valid JSON: {exc}") from exc
    if not isinstance(semantics, dict):
        raise SchemaPackError("semantics.json must contain a JSON object.")

    checksum = _sha256(ddl)
    stamp_path = SCHEMA_DIR / "schema.sha256"
    expected = stamp_path.read_text(encoding="utf-8").split()[0].strip() if stamp_path.exists() else ""
    if expected and expected != checksum and strict:
        raise SchemaPackError(
            "schema.sql does not match schema.sha256. Run 'python schema_pack.py --stamp' "
            "after you review the change."
        )

    version = str(semantics.get("version") or "")
    if not version:
        vpath = SCHEMA_DIR / "VERSION"
        version = vpath.read_text(encoding="utf-8").strip() if vpath.exists() else "unversioned"

    tables = _split_ddl(ddl)
    if not tables:
        raise SchemaPackError("schema.sql has no CREATE TABLE statement.")
    for tbl, info in (semantics.get("tables") or {}).items():
        if tbl not in tables:
            raise SchemaPackError(f"semantics.json names table '{tbl}', which schema.sql does not define.")

    pack = SchemaPack(
        version=version,
        dialect=str(semantics.get("dialect") or "duckdb"),
        ddl=ddl,
        semantics=semantics,
        checksum=checksum,
        tables=tables,
    )
    _CACHE[key] = (now, pack)
    return pack


def stamp() -> str:
    """Write the current checksum of schema.sql. Run after a reviewed edit."""
    ddl = (SCHEMA_DIR / "schema.sql").read_text(encoding="utf-8")
    digest = _sha256(ddl)
    (SCHEMA_DIR / "schema.sha256").write_text(digest + "\n", encoding="utf-8")
    return digest


def _period(lo: _dt.date, hi: _dt.date, label: str) -> str:
    if lo > hi:
        return ""
    return f"{lo.isoformat()} to {hi.isoformat()} ({label})"


def resolve_period(question: str, pack: SchemaPack) -> str:
    """Resolve a relative period to real dates inside the data window.

    The window ends on coverage.data_end, not on today, so "last week" never points at
    empty days. Returns "" when the question has no relative period.
    """
    cov = pack.semantics.get("coverage") or {}
    try:
        start = _dt.date.fromisoformat(str(cov["data_start"]))
        end = _dt.date.fromisoformat(str(cov["data_end"]))
    except Exception:
        return ""
    q = (question or "").lower()

    def clamp(lo: _dt.date, hi: _dt.date) -> tuple[_dt.date, _dt.date]:
        return max(lo, start), min(hi, end)

    def days(n: int, label: str) -> str:
        lo, hi = clamp(end - _dt.timedelta(days=n - 1), end)
        return _period(lo, hi, label)

    def month_of(d: _dt.date, back: int, label: str) -> str:
        y, m = d.year, d.month - back
        if m <= 0:
            y, m = y - 1, m + 12
        first = _dt.date(y, m, 1)
        nxt = _dt.date(y + (m == 12), 1 if m == 12 else m + 1, 1)
        lo, hi = clamp(first, nxt - _dt.timedelta(days=1))
        return _period(lo, hi, label)

    def quarter_of(d: _dt.date, back: int, label: str) -> str:
        first_month = 3 * ((d.month - 1) // 3) + 1 - 3 * back
        y = d.year
        while first_month <= 0:
            first_month += 12
            y -= 1
        first = _dt.date(y, first_month, 1)
        nxt_month = first_month + 3
        nxt = _dt.date(y + (nxt_month > 12), ((nxt_month - 1) % 12) + 1, 1)
        lo, hi = clamp(first, nxt - _dt.timedelta(days=1))
        return _period(lo, hi, label)

    checks = (
        (r"\btoday\b", lambda: _period(*clamp(end, end), "today")),
        (r"\byesterday\b", lambda: _period(*clamp(end - _dt.timedelta(days=1), end - _dt.timedelta(days=1)), "yesterday")),
        (r"\b(last|past)\s+30\s+days?\b", lambda: days(30, "last 30 days")),
        (r"\b(last|past)\s+14\s+days?\b", lambda: days(14, "last 14 days")),
        (r"\b(last|past)\s+7\s+days?\b", lambda: days(7, "last 7 days")),
        (r"\blast\s+week\b", lambda: days(7, "last week")),
        (r"\bthis\s+week\b", lambda: days(7, "this week")),
        (r"\blast\s+month\b", lambda: month_of(end, 1, "last month")),
        (r"\bthis\s+month\b", lambda: month_of(end, 0, "this month")),
        (r"\blast\s+quarter\b", lambda: quarter_of(end, 1, "last quarter")),
        (r"\bthis\s+quarter\b", lambda: quarter_of(end, 0, "this quarter")),
        (r"\blast\s+year\b", lambda: _period(*clamp(_dt.date(end.year - 1, 1, 1), _dt.date(end.year - 1, 12, 31)), "last year")),
        (r"\bthis\s+year\b", lambda: _period(*clamp(_dt.date(end.year, 1, 1), end), "this year")),
    )
    for pattern, build in checks:
        if re.search(pattern, q):
            return build()
    return ""


# A branch code column holds a number. When a model writes a name into it, move the
# filter to the matching name column.
_CODE_TO_NAME = {
    "branchcode": "BranchName",
    "amcode": "AMName",
    "usercode": "UserName",
    "accountcode": "AccountName",
}


def _words_pattern(text: str) -> str:
    """Put % between the words of a name pattern: '%KULUD VENDOM UG%' -> '%KULUD%VENDOM%UG%'."""
    words = [w for w in re.split(r"\s+", (text or "").strip().strip("%")) if w]
    if not words:
        return text
    return "%" + "%".join(words) + "%"


def _string_literal(node: Any) -> str | None:
    if isinstance(node, exp.Literal) and node.is_string:
        return str(node.this)
    return None


def _fix_branch_filters(tree: Any) -> list[str]:
    """Repair branch name filters that SQL Server would treat as a code or as one exact string.

    * a name in a code column moves to the name column
    * a space inside a LIKE pattern becomes %, so a typo or a missing word still matches
    """
    notes: list[str] = []
    for node in list(tree.find_all(exp.Like, exp.EQ)):
        left, right = node.this, node.expression
        if not isinstance(left, exp.Column):
            continue
        text = _string_literal(right)
        if not text or not text.strip():
            continue
        col = (left.name or "").lower()
        target = _CODE_TO_NAME.get(col)
        if target:
            if not re.search(r"[A-Za-z]", text):
                continue  # a real code such as '103': leave it alone
            new_col = exp.column(target, table=left.table or None, quoted=True)
            pattern = _words_pattern(text)
            if isinstance(node, exp.EQ):
                node.replace(exp.Like(this=new_col, expression=exp.Literal.string(pattern)))
            else:
                node.set("this", new_col)
                node.set("expression", exp.Literal.string(pattern))
            notes.append(
                f"branch filter moved from {left.name} to {target} with LIKE '{pattern}' "
                "(a branch code is a number, not a name)"
            )
            continue
        if not col.endswith("name"):
            continue
        pattern = _words_pattern(text)
        if pattern == text:
            continue
        if isinstance(node, exp.EQ):
            node.replace(exp.Like(this=left, expression=exp.Literal.string(pattern)))
        else:
            node.set("expression", exp.Literal.string(pattern))
        notes.append(f"name pattern '{text}' became LIKE '{pattern}' (put % between the words)")
    return notes


def _fix_month_shift(tree: Any) -> list[str]:
    """Collapse a month window that moved back twice.

    ``DATEADD(month, -1, DATEFROMPARTS(YEAR(DATEADD(month, -1, anchor)), ...))`` starts
    on the first day of the month before last, so a 'last month' query covers two
    months. The inner DATEFROMPARTS already points at last month, so keep it alone.
    """
    notes: list[str] = []
    for node in list(tree.find_all(exp.DateAdd)):
        unit = str(node.args.get("unit") or "").upper()
        step = node.expression
        minus_one = (
            isinstance(step, exp.Neg) and isinstance(step.this, exp.Literal) and str(step.this.this) == "1"
        ) or (isinstance(step, exp.Literal) and str(step.this) in ("-1",))
        if unit != "MONTH" or not minus_one:
            continue
        inner = node.this
        if not isinstance(inner, exp.DateFromParts):
            continue
        year = inner.args.get("year")
        if not isinstance(year, exp.Year) or not list(year.find_all(exp.DateAdd)):
            continue
        node.replace(inner)
        notes.append(
            "the last-month window moved back two months; it now covers one month"
        )
    return notes


def normalize_sql(sql: str, pack: SchemaPack) -> tuple[str, list[str]]:
    """Make a generated statement run on the caller's connection.

    Removes internal catalog names (prod, main, memory, dbo) and repairs branch name
    filters. Returns the new SQL and a list of short notes for the user.
    """
    try:
        tree = sqlglot.parse_one(sql, read=pack.dialect)
    except Exception:
        return sql, []
    notes: list[str] = []
    for tbl in tree.find_all(exp.Table):
        cat = (tbl.catalog or "").lower()
        db = (tbl.db or "").lower()
        if cat:
            notes.append(f"removed catalog prefix {cat}.{db}.{tbl.name}".strip("."))
            tbl.set("catalog", None)
        if db in ("main", "prod", "memory", "dbo"):
            if not cat:
                notes.append(f"removed catalog prefix {db}.{tbl.name}")
            tbl.set("db", None)
    notes.extend(_fix_branch_filters(tree))
    notes.extend(_fix_month_shift(tree))
    if not notes:
        return sql, []
    return tree.sql(dialect=pack.dialect), notes


def check_select(
    sql: str, pack: SchemaPack, *, strict_columns: bool = False
) -> tuple[bool, str, list[str]]:
    """Validate a generated statement without running it.

    Returns (ok, error, warnings). Only one read-only SELECT is accepted, and every
    table must exist in the schema pack. Unknown column names are warnings because an
    alias can hide a real column. With strict_columns=True they are errors, so a
    generated query can use only the exact column names of the pack.
    """
    cleaned = (sql or "").strip().rstrip(";").strip()
    if not cleaned:
        return False, "Empty SQL.", []
    try:
        statements = sqlglot.parse(cleaned, read=pack.dialect)
    except Exception as exc:
        return False, f"SQL syntax error: {exc}", []
    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        return False, "Only one SQL statement is allowed.", []
    tree = statements[0]
    if not isinstance(tree, _READ_TYPES):
        return False, "Only a read-only SELECT query is allowed.", []
    unquoted = re.sub(r"'([^']|'')*'", "''", cleaned)
    if FORBIDDEN_KW.search(unquoted):
        return False, "Blocked: write or administrative keywords are not allowed.", []
    fn_err = _tree_has_forbidden_calls(tree)
    if fn_err:
        return False, fn_err, []

    known = {t.lower(): {c.lower() for c in cols} for t, cols in pack.tables.items()}
    cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE) if c.alias_or_name}
    # Output columns of each CTE, so a CTE alias resolves like a real table.
    cte_cols: dict[str, set[str]] = {}
    for cte in tree.find_all(exp.CTE):
        cname = (cte.alias_or_name or "").lower()
        names: set[str] = set()
        inner = cte.this
        if isinstance(inner, exp.Select):
            for e in inner.expressions:
                names.add((e.alias_or_name or "").lower())
        cte_cols[cname] = names

    # An alias can point at different tables in different scopes (a CTE and a base table
    # can both be called "s"). Keep every target, and only judge an alias with one target.
    alias_map: dict[str, set[str]] = {}
    for tbl in tree.find_all(exp.Table):
        name = (tbl.name or "").lower()
        if not name:
            continue
        if tbl.alias:
            alias_map.setdefault(tbl.alias.lower(), set()).add(name)
        if name in cte_names:
            continue
        if name not in known:
            return False, f"Unknown table '{tbl.name}'. Use only tables from the schema pack.", []
        alias_map.setdefault(name, set()).add(name)

    output_names: set[str] = set()
    for sel in tree.find_all(exp.Select):
        for e in sel.expressions:
            if isinstance(e, exp.Alias):
                output_names.add(e.alias.lower())
    for names in cte_cols.values():
        output_names |= names

    referenced = {t for targets in alias_map.values() for t in targets if t in known}
    pool = set().union(*(known[t] for t in referenced)) if referenced else set()
    pool |= output_names
    warnings: list[str] = []
    for col in tree.find_all(exp.Column):
        qual = (col.table or "").lower()
        name = (col.name or "").lower()
        if not name or name == "*":
            continue
        if qual and qual in cte_names:
            continue
        if qual:
            targets = alias_map.get(qual)
            if not targets:
                if qual not in cte_names:
                    warnings.append(f"Unknown table alias '{col.table}'.")
                continue
            if len(targets) != 1:
                continue
            target = next(iter(targets))
            if target in cte_cols or target in cte_names:
                continue
            cols = known.get(target, set())
        else:
            cols = pool
        if cols and name not in cols:
            warnings.append(f"Unknown column '{col.name}'.")
    if strict_columns and warnings:
        return False, (
            "The query uses names that are not in the schema pack: "
            + "; ".join(w.rstrip(".") for w in sorted(set(warnings)))
            + ". Use the exact table and column names of the pack."
        ), []
    return True, "", sorted(set(warnings))


def _main() -> int:
    import sys

    if "--stamp" in sys.argv:
        print(stamp())
        return 0
    pack = load_pack(strict=False, force=True)
    print(pack.prompt_block())
    print()
    print("Tables:", ", ".join(pack.table_names()))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
