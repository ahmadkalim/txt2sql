"""Read-only DuckDB engine, Multi-DB manager, sqlglot AST guardrail, EXPLAIN dry-run,
and ZoneInfo temporal + schema grounding for sql_console_v2.
"""
from __future__ import annotations

import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import sqlglot
from sqlglot import exp

from memory_logger import json_safe

SUPPORTED_EXTS = {".duckdb", ".csv", ".parquet", ".sqlite", ".db", ".xlsx", ".xls", ".tsv"}
FORBIDDEN_KW = re.compile(
    r"(?:^|;)\s*(DROP|DELETE|INSERT|UPDATE|ALTER|TRUNCATE|CREATE|REPLACE|COPY|ATTACH|DETACH|GRANT|REVOKE)\b"
    r"|\b(ATTACH|DETACH|COPY|GRANT|REVOKE|TRUNCATE)\b",
    re.IGNORECASE,
)
_SQL_LITERAL_RE = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")


def _strip_sql_literals(sql: str) -> str:
    return _SQL_LITERAL_RE.sub("''", sql)
PROD_MUTATION_RE = re.compile(
    r"(\b(DROP|DELETE|INSERT|UPDATE|ALTER|TRUNCATE|CREATE|REPLACE|COPY|GRANT|REVOKE)\b[^;]*\bprod\s*\.)|(\bDETACH\s+\"?prod\"?\b)",
    re.IGNORECASE,
)
PRAGMA_MUTATION = re.compile(r"\bPRAGMA\s+\w+\s*=", re.IGNORECASE)
FORBIDDEN_AST = (exp.Drop, exp.Delete, exp.Insert, exp.Update, exp.Alter, exp.Create, exp.Command, exp.Commit, exp.Rollback, exp.Pragma)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def temporal_ground_truth(tz_name: str = "Asia/Qatar") -> str:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("Asia/Qatar")
        tz_name = "Asia/Qatar"
    now = datetime.now(tz)
    today = now.date()
    yesterday = today - timedelta(days=1)
    last_wd = {}
    sec_last_wd = {}
    for i, name in enumerate(WEEKDAYS):
        back = (today.weekday() - i) % 7 or 7
        dt = today - timedelta(days=back)
        last_wd[name] = dt.isoformat()
        sec_last_wd[name] = (dt - timedelta(days=7)).isoformat()
    return (
        f"Live Temporal Ground Truth ({tz_name}):\n"
        f"- Current DateTime: {today.isoformat()} {now.strftime('%H:%M:%S')} ({today.strftime('%A')})\n"
        f"- Yesterday: {yesterday.isoformat()} ({yesterday.strftime('%A')})\n"
        f"- Last Weekdays: {', '.join(f'last {k}={v}' for k, v in last_wd.items())}\n"
        f"- Second-Last Weekdays: {', '.join(f'second last {k}={v}' for k, v in sec_last_wd.items())}\n"
        f"- DuckDB Helpers: DAYNAME(col), EXTRACT(DOW FROM col) (0=Sunday..6=Saturday), DATE_TRUNC('week', DATE '{today.isoformat()}')."
    )


# STATIC schema-only ownership rules + enum definitions. Never contains live data statistics.
RETAIL_OWNERSHIP = """Schema Ownership & Enum Rules (STRICT):
- fact_sales_line: ONLY has line_id, receipt_id, branch_id, sale_date (DATE), product_id, quantity, unit_price, discount_amt, tax_amt, net_amt, is_return. (NO sale_time, NO sale_ts, NO customer_id, NO region, NO store_tier!)
- fact_sales_header: OWNS receipt_id, branch_id, sale_date, sale_ts (TIMESTAMP), customer_id, employee_id, payment_method ('Card','Cash','Wallet','Split'), channel ('POS','ClickCollect'). Join via receipt_id.
- dim_branch: OWNS branch_id, branch_code, branch_name, region ('North','South','East','West','Central'), district, store_tier ('Flagship','Standard','Express'), ownership_type ('Corporate','Franchise'), open_date, close_date, is_active, sq_ft.
- dim_product: OWNS product_id, sku, product_name, category, subcategory, brand, unit_cost, list_price, is_discontinued.
- dim_customer: OWNS customer_id, loyalty_tier ('Bronze','Silver','Gold','Guest'), city, signup_date. (NO customer_name/email/phone!)
- dim_employee: OWNS employee_id, branch_id, role, hire_date, transfer_date. (NO employee_name/email/phone!)
- dim_date: OWNS date_id, fiscal_year (Apr 1 start), fiscal_quarter, fiscal_month, is_weekend, is_holiday, same_day_last_year. (NO day_name column — use DAYNAME(sale_date)!)
- fact_inventory_daily: OWNS snapshot_date, branch_id, product_id, stock_on_hand, reorder_point, is_stockout.
- fact_branch_target: OWNS branch_id, fiscal_year, fiscal_month, sales_target, margin_target_pct.
- agg_daily_branch_kpi: OWNS sale_date, branch_id, gross_sales, net_sales, return_amt, gross_units, return_units, cogs, receipt_count."""


class MultiDBEngine:
    def __init__(self) -> None:
        self.con = duckdb.connect(":memory:")
        self.con.execute("CREATE SCHEMA IF NOT EXISTS staging")
        self.lock = threading.RLock()
        self.databases: dict[str, dict[str, Any]] = {}
        self.staging_tables: dict[str, dict[str, Any]] = {}
        self.schema: dict[str, Any] = {}
        self._counter = 0
        self._has_prod = False

    def _sql_str(self, s: str) -> str:
        return s.replace("'", "''")

    def _rebuild_schema(self) -> None:
        with self.lock:
            merged: dict[str, Any] = {}
            for db in self.databases.values():
                merged.update(db["tables"])
            for tbl, info in self.staging_tables.items():
                merged[f"staging.{tbl}"] = info
            self.schema = merged

    def attach_file(self, path: Path, display_name: str | None = None) -> dict[str, Any]:
        ext = path.suffix.lower()
        if ext not in SUPPORTED_EXTS:
            raise ValueError(f"Unsupported file type: {ext}")
        p_str = str(path.resolve())
        tables: dict[str, Any] = {}

        with self.lock:
            self._counter += 1
            db_id = f"db_{self._counter}"
            use_prod_alias = ext in (".duckdb", ".sqlite", ".db") and not self._has_prod
            alias = "prod" if use_prod_alias else f"src_{self._counter}"
            if ext in (".duckdb", ".sqlite", ".db"):
                if ext in (".sqlite", ".db"):
                    try:
                        self.con.execute("LOAD sqlite;")
                    except Exception:
                        self.con.execute("INSTALL sqlite; LOAD sqlite;")
                    self.con.execute(f"ATTACH '{self._sql_str(p_str)}' AS \"{alias}\" (TYPE SQLITE, READ_ONLY)")
                else:
                    self.con.execute(f"ATTACH '{self._sql_str(p_str)}' AS \"{alias}\" (READ_ONLY)")
                if alias == "prod":
                    self._has_prod = True
                cols = self.con.execute(
                    f"SELECT table_name, column_name, data_type FROM information_schema.columns "
                    f"WHERE table_catalog='{self._sql_str(alias)}' ORDER BY table_name, ordinal_position"
                ).fetchall()
                est = dict(self.con.execute(
                    f"SELECT table_name, estimated_size FROM duckdb_tables() WHERE database_name='{self._sql_str(alias)}'"
                ).fetchall())
                for tbl, col, dtype in cols:
                    tables.setdefault(tbl, {"columns": [], "row_count": int(est.get(tbl, 0) or 0)})
                    tables[tbl]["columns"].append({"name": col, "type": dtype})
                for tbl in tables:
                    self.con.execute(f'CREATE OR REPLACE VIEW "{tbl}" AS SELECT * FROM "{alias}"."{tbl}"')
                kind = "sqlite" if ext in (".sqlite", ".db") else "duckdb"
            else:
                tbl = re.sub(r"[^a-zA-Z0-9_]", "_", path.stem).strip("_") or f"tbl_{self._counter}"
                reader = "read_csv_auto" if ext == ".csv" else "read_parquet"
                self.con.execute(f"CREATE OR REPLACE VIEW \"{tbl}\" AS SELECT * FROM {reader}('{self._sql_str(p_str)}')")
                desc = self.con.execute(f'DESCRIBE "{tbl}"').fetchall()
                cnt = int(self.con.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
                tables[tbl] = {"columns": [{"name": r[0], "type": r[1]} for r in desc], "row_count": cnt}
                alias = None
                kind = ext.lstrip(".")

        with self.lock:
            entry = {"id": db_id, "name": display_name or path.name, "kind": kind, "path": p_str, "alias": alias, "tables": tables}
            self.databases[db_id] = entry
            self._rebuild_schema()
        return entry

    def remove_db(self, db_id: str) -> None:
        with self.lock:
            if db_id not in self.databases:
                raise KeyError(db_id)
            entry = self.databases.pop(db_id)
            for tbl in entry["tables"]:
                self.con.execute(f'DROP VIEW IF EXISTS "{tbl}"')
            if entry.get("alias"):
                if entry["alias"] == "prod":
                    self._has_prod = False
                self.con.execute(f'DETACH "{entry["alias"]}"')
            for rem in self.databases.values():
                if rem.get("alias"):
                    for tbl in rem["tables"]:
                        self.con.execute(f'CREATE OR REPLACE VIEW "{tbl}" AS SELECT * FROM "{rem["alias"]}"."{tbl}"')
                else:
                    reader = "read_csv_auto" if rem["kind"] == "csv" else "read_parquet"
                    for tbl in rem["tables"]:
                        self.con.execute(f"CREATE OR REPLACE VIEW \"{tbl}\" AS SELECT * FROM {reader}('{self._sql_str(rem['path'])}')")
        self._rebuild_schema()

    def list_summary(self) -> list[dict[str, Any]]:
        with self.lock:
            return [{"id": d["id"], "name": d["name"], "kind": d["kind"], "table_count": len(d["tables"])} for d in self.databases.values()]

    def schema_ddl(self) -> str:
        with self.lock:
            return "\n".join(
                f"{t}({', '.join(c['name'] + ' ' + c['type'] for c in info['columns'])})"
                for t, info in self.schema.items()
            )

    def staging_execute(self, sql: str, params: list[Any] | None = None) -> None:
        """Execute DDL/DML freely in staging/:memory:, while strictly blocking any mutation targeting prod."""
        if PROD_MUTATION_RE.search(sql):
            raise PermissionError("Blocked: write/DDL/DML operations targeting read-only 'prod' catalog are forbidden.")
        with self.lock:
            if params is not None:
                self.con.execute(sql, params)
            else:
                self.con.execute(sql)

    def register_staging_table(
        self,
        table_name: str,
        col_defs: list[tuple[str, str]],
        rows: list[list[Any]],
        source_name: str = "uploaded_report",
        source_type: str = "report",
        area: str = "uploaded_doc",
    ) -> dict[str, Any]:
        """Create/replace staging.<table_name> and bulk-load normalized rows without guardrail blocks."""
        safe_tbl = re.sub(r"[^a-zA-Z0-9_]", "_", table_name).strip("_") or "uploaded_report"
        cols_sql = ", ".join(f'"{c}" {t}' for c, t in col_defs)
        placeholders = ", ".join(["?"] * len(col_defs))
        with self.lock:
            self.con.execute("CREATE SCHEMA IF NOT EXISTS staging")
            self.con.execute(f'CREATE OR REPLACE TABLE staging."{safe_tbl}" ({cols_sql})')
            if rows:
                self.con.executemany(
                    f'INSERT INTO staging."{safe_tbl}" VALUES ({placeholders})',
                    rows,
                )
            cnt = int(self.con.execute(f'SELECT COUNT(*) FROM staging."{safe_tbl}"').fetchone()[0])
            desc = self.con.execute(f'DESCRIBE staging."{safe_tbl}"').fetchall()
            info = {
                "columns": [{"name": r[0], "type": r[1]} for r in desc],
                "row_count": cnt,
                "source_name": source_name,
                "source_type": source_type,
                "area": area,
            }
            # Re-insert so most recently staged table is always last
            self.staging_tables.pop(safe_tbl, None)
            self.staging_tables[safe_tbl] = info
            self._rebuild_schema()
        return info

    def sync_staging_registry(self) -> None:
        """Sync self.staging_tables with actual tables in DuckDB's staging schema."""
        with self.lock:
            self.con.execute("CREATE SCHEMA IF NOT EXISTS staging")
            live_tbls = [
                r[0] for r in self.con.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'staging' AND table_type = 'BASE TABLE' ORDER BY table_name"
                ).fetchall()
            ]
            live_set = set(live_tbls)
            for gone in [k for k in list(self.staging_tables.keys()) if k not in live_set]:
                self.staging_tables.pop(gone, None)
            for tbl in live_tbls:
                cnt = int(self.con.execute(f'SELECT COUNT(*) FROM staging."{tbl}"').fetchone()[0])
                desc = self.con.execute(f'DESCRIBE staging."{tbl}"').fetchall()
                prev = self.staging_tables.get(tbl, {})
                self.staging_tables[tbl] = {
                    "columns": [{"name": r[0], "type": r[1]} for r in desc],
                    "row_count": cnt,
                    "source_name": prev.get("source_name", tbl),
                    "source_type": prev.get("source_type", "sql_table"),
                    "area": prev.get("area", "staging"),
                }
            self._rebuild_schema()

    def promote_to_staging(self, source_table: str, target_table: str | None = None) -> dict[str, Any]:
        """Copy an Uploaded Doc table into a mutable Staging table."""
        src = re.sub(r"[^a-zA-Z0-9_]", "_", source_table).strip("_")
        dst = re.sub(r"[^a-zA-Z0-9_]", "_", target_table or f"{src}_work").strip("_")
        with self.lock:
            if src not in self.staging_tables:
                raise KeyError(source_table)
            self.con.execute(f'CREATE OR REPLACE TABLE staging."{dst}" AS SELECT * FROM staging."{src}"')
            self.staging_tables[dst] = {
                "columns": self.staging_tables[src]["columns"],
                "row_count": self.staging_tables[src]["row_count"],
                "source_name": f"staging.{src}",
                "source_type": "promoted",
                "area": "staging",
            }
            self._rebuild_schema()
            return self.staging_tables[dst]

    def drop_staging_table(self, table_name: str) -> None:
        safe_tbl = re.sub(r"[^a-zA-Z0-9_]", "_", table_name).strip("_")
        with self.lock:
            if safe_tbl not in self.staging_tables:
                raise KeyError(table_name)
            self.staging_tables.pop(safe_tbl)
            self.con.execute(f'DROP TABLE IF EXISTS staging."{safe_tbl}"')
            self._rebuild_schema()

    def clear_staging_tables(self) -> None:
        with self.lock:
            for tbl in list(self.staging_tables.keys()):
                self.con.execute(f'DROP TABLE IF EXISTS staging."{tbl}"')
            self.staging_tables.clear()
            self._rebuild_schema()

    def get_staging_fingerprint(self, table_name: str) -> str:
        with self.lock:
            info = self.staging_tables.get(table_name)
            if not info:
                return ""
            cols = ",".join(f"{c['name']}:{c['type']}" for c in info["columns"])
            return f"{table_name}|{info['row_count']}|{cols}"

    def list_staging_summary(self) -> list[dict[str, Any]]:
        with self.lock:
            return [
                {
                    "table_name": tbl,
                    "full_name": f"staging.{tbl}",
                    "source_name": info.get("source_name", tbl),
                    "source_type": info.get("source_type", "report"),
                    "area": info.get("area", "uploaded_doc"),
                    "row_count": info["row_count"],
                    "columns": info["columns"],
                }
                for tbl, info in self.staging_tables.items()
            ]

    def staging_schema_metadata(self) -> str:
        """Schema-only metadata for staging tables (table names, column names, types, key candidates).

        ZERO-DATA: row counts and source statistics are intentionally omitted so no cloud LLM
        can learn how many rows a staged report holds.
        """
        with self.lock:
            if not self.staging_tables:
                return ""
            lines = ["Staging Tables (ephemeral workspace — schema metadata only: no rows, no row counts, no values):"]
            for tbl, info in self.staging_tables.items():
                cols_desc = ", ".join(f"{c['name']} {c['type']}" for c in info["columns"])
                key_cands = [
                    c["name"] for c in info["columns"]
                    if any(k in c["name"].lower() for k in ("date", "branch", "store", "product", "sku", "receipt", "id", "region", "category"))
                ]
                lines.append(
                    f"- staging.{tbl}: {cols_desc}"
                    + (f" | join/key candidates: {', '.join(key_cands)}" if key_cands else "")
                )
            return "\n".join(lines)

    def live_data_range(self) -> str:
        """Return ONLY table names from the loaded schema.

        ZERO-DATA: no MIN/MAX date bounds, no COUNT(*), no DISTINCT values, no live statistics.
        """
        with self.lock:
            tbls = list(self.schema.keys())
        if not tbls:
            return ""
        return f"Available Tables ({len(tbls)}): {', '.join(tbls)}"

    def _is_staging_mutation_safe(self, tree: exp.Expression) -> tuple[bool, str]:
        """Allow DDL/DML ONLY when the target table is explicitly inside the `staging` schema (never `prod` or `main`)."""
        mutable_types = (exp.Create, exp.Insert, exp.Update, exp.Delete, exp.Alter, exp.Drop)
        if not isinstance(tree, mutable_types):
            return False, "Blocked: only SELECT or staging.* DDL/DML statements are allowed."
        target_tbl: exp.Table | None = None
        if isinstance(tree, (exp.Create, exp.Drop, exp.Alter)):
            target_tbl = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
            if not isinstance(target_tbl, exp.Table):
                target_tbl = next(tree.find_all(exp.Table), None)
        elif isinstance(tree, (exp.Insert, exp.Update, exp.Delete)):
            target_tbl = tree.this if isinstance(tree.this, exp.Table) else next(tree.find_all(exp.Table), None)

        if not isinstance(target_tbl, exp.Table):
            return False, "Blocked: target table for DDL/DML could not be verified as staging.*."
        cat = (target_tbl.catalog or "").lower()
        sch = (target_tbl.db or "").lower()
        if cat == "prod" or sch in ("prod", "main", ""):
            return False, f"Blocked: mutations must target `staging.<table_name>` (cannot modify '{cat or sch or 'default'}')."
        if sch != "staging":
            return False, f"Blocked: mutations are only permitted in `staging.*` (got schema '{sch}')."
        return True, ""

    def guardrail_and_execute(
        self,
        sql: str,
        *,
        allow_staging_ddl: bool = False,
        max_rows: int = 1000,
    ) -> tuple[bool, str, list[str], list[list[Any]], str]:
        """Validate AST, allow SELECT queries (and staging.* DDL/DML when allow_staging_ddl=True), run EXPLAIN/execute."""
        cleaned_in = sql.strip().rstrip(";")
        # Rewrite non-SELECT catalog probes like SHOW TABLES into safe SELECT against information_schema
        if re.match(r"^SHOW\s+(ALL\s+)?TABLES\b", cleaned_in, re.IGNORECASE):
            if self._has_prod:
                cleaned_in = (
                    "SELECT table_name, table_type FROM information_schema.tables "
                    "WHERE table_catalog = 'prod' AND table_schema = 'main' AND table_type = 'BASE TABLE' "
                    "ORDER BY table_name"
                )
            else:
                cleaned_in = "SELECT table_name, table_type FROM information_schema.tables WHERE table_schema = 'main' ORDER BY table_name"

        unquoted = _strip_sql_literals(cleaned_in)
        if PROD_MUTATION_RE.search(unquoted) or PRAGMA_MUTATION.search(unquoted):
            return False, cleaned_in, [], [], "Blocked: write, mutating, or administrative DDL/DML statements targeting prod are not permitted."
        if not allow_staging_ddl and FORBIDDEN_KW.search(unquoted):
            return False, cleaned_in, [], [], "Blocked: write, mutating, or administrative DDL/DML statements are not permitted."
        try:
            stmts = sqlglot.parse(cleaned_in, read="duckdb")
        except Exception as exc:
            return False, cleaned_in, [], [], strip_ansi(f"SQL syntax error: {exc}")
        if len(stmts) != 1 or stmts[0] is None:
            return False, cleaned_in, [], [], "Only a single SQL statement is allowed."
        tree = stmts[0]

        if isinstance(tree, (exp.Select, exp.Union)):
            if any(isinstance(n, FORBIDDEN_AST) for n in tree.walk()):
                return False, cleaned_in, [], [], "Blocked: only read-only SELECT queries are allowed."
            if tree.args.get("limit") is None and not any(isinstance(n, (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)) for n in tree.walk()):
                tree = tree.limit(max_rows)
            safe_sql = tree.sql(dialect="duckdb")
            with self.lock:
                cur = self.con.cursor()
                try:
                    cur.execute(f"EXPLAIN {safe_sql}")
                    cur.execute(safe_sql)
                    rows = cur.fetchmany(max_rows)
                    cols = [d[0] for d in cur.description] if cur.description else []
                    return True, safe_sql, cols, json_safe([list(r) for r in rows]), ""
                except Exception as exc:
                    return False, safe_sql, [], [], strip_ansi(str(exc))
                finally:
                    cur.close()

        if allow_staging_ddl:
            ok_mut, mut_err = self._is_staging_mutation_safe(tree)
            if not ok_mut:
                return False, cleaned_in, [], [], mut_err
            with self.lock:
                cur = self.con.cursor()
                try:
                    cur.execute(cleaned_in)
                    rows = cur.fetchall() if cur.description else [["OK"]]
                    cols = [d[0] for d in cur.description] if cur.description else ["status"]
                except Exception as exc:
                    return False, cleaned_in, [], [], strip_ansi(str(exc))
                finally:
                    cur.close()
            self.sync_staging_registry()
            return True, cleaned_in, cols, json_safe([list(r) for r in rows]), ""

        return False, cleaned_in, [], [], "Blocked: only read-only SELECT queries are allowed."
