"""Read-only DuckDB engine, Multi-DB manager, per-user WorkspacePool, AST guardrail,
sandbox lockdown (`enable_external_access = false`), EXPLAIN dry-run, query timeout,
and ZoneInfo temporal + schema grounding for sql_console_v2.
"""
from __future__ import annotations

import re
import threading
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import sqlglot
from sqlglot import exp

import rls
from memory_logger import json_safe

SUPPORTED_EXTS = {".duckdb", ".csv", ".parquet", ".sqlite", ".db", ".xlsx", ".xls", ".tsv"}
FORBIDDEN_KW = re.compile(
    r"(?:^|;)\s*(DROP|DELETE|INSERT|UPDATE|ALTER|TRUNCATE|CREATE|REPLACE|COPY|ATTACH|DETACH|GRANT|REVOKE)\b"
    r"|\b(ATTACH|DETACH|COPY|GRANT|REVOKE|TRUNCATE|EXPORT|IMPORT)\b",
    re.IGNORECASE,
)
_SQL_LITERAL_RE = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")


def _strip_sql_literals(sql: str) -> str:
    return _SQL_LITERAL_RE.sub("''", sql)


def quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


_SAFE_TYPE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_ ]*(?:\(\s*\d+(?:\s*,\s*\d+)?\s*\))?$")

PROD_MUTATION_RE = re.compile(
    r"(\b(DROP|DELETE|INSERT|UPDATE|ALTER|TRUNCATE|CREATE|REPLACE|COPY|GRANT|REVOKE)\b[^;]*\bprod\s*\.)|(\bDETACH\s+\"?prod\"?\b)",
    re.IGNORECASE,
)
PRAGMA_MUTATION = re.compile(r"\bPRAGMA\s+\w+\s*=", re.IGNORECASE)

_FORBIDDEN_AST_CLASSES = tuple(
    getattr(exp, name)
    for name in (
        "Drop", "Delete", "Insert", "Update", "Alter", "Create", "Command",
        "Commit", "Rollback", "Pragma", "Set", "Attach", "Detach", "Copy",
        "LoadData", "Export",
    )
    if hasattr(exp, name)
)
FORBIDDEN_AST = _FORBIDDEN_AST_CLASSES

# Functions & table-functions that read external files, network, secrets, settings, or run dynamic SQL.
FORBIDDEN_FUNC_NAMES = {
    "read_text", "read_blob", "read_csv", "read_csv_auto", "read_parquet",
    "read_json", "read_json_auto", "read_ndjson", "read_ndjson_auto", "read_xlsx",
    "glob", "ls", "list_files",
    "duckdb_secrets", "duckdb_settings", "duckdb_extensions", "duckdb_databases",
    "duckdb_memories", "duckdb_temporary_files",
    "sqlite_scan", "sqlite_attach", "postgres_scan", "postgres_attach",
    "mysql_scan", "mysql_attach", "http_get", "http_post", "http_put",
    "parquet_scan", "parquet_metadata", "parquet_schema", "parquet_kv_metadata",
    "parquet_file_metadata", "csv_scan", "iceberg_scan", "iceberg_metadata",
    "iceberg_snapshots", "delta_scan",
    "getenv", "current_setting", "query", "query_table", "execute",
    "copy_to", "copy_from", "export_database",
}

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


# STATIC schema-only ownership rules + enum definitions for retail schema. Never contains live data statistics.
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


def _tree_has_forbidden_calls(tree: exp.Expression, *, allow_root_mutation: bool = False) -> str | None:
    """Walk AST and reject forbidden nodes, external file reads, system-info calls, or file literals."""
    for idx, node in enumerate(tree.walk()):
        if idx > 0 and isinstance(node, FORBIDDEN_AST):
            return f"Blocked: forbidden SQL node '{type(node).__name__}' is not allowed."
        if idx == 0 and not allow_root_mutation and isinstance(node, FORBIDDEN_AST):
            return "Blocked: only read-only SELECT queries are allowed."
        if isinstance(node, exp.Table) and isinstance(node.this, exp.Literal):
            return "Blocked: direct file-path table references are not permitted."
        if isinstance(node, exp.Anonymous):
            fn = (node.name or "").strip().lower()
            if fn in FORBIDDEN_FUNC_NAMES or fn.startswith(("read_", "pragma_", "http_", "sqlite_", "postgres_", "mysql_")):
                return f"Blocked: function '{fn}' is disabled by security policy."
        elif isinstance(node, exp.Func):
            sql_fn = (node.sql_name() or "").strip().lower()
            if sql_fn in FORBIDDEN_FUNC_NAMES or sql_fn.startswith(("read_", "pragma_")):
                return f"Blocked: function '{sql_fn}' is disabled by security policy."
    return None


class MultiDBEngine:
    def __init__(self, *, query_timeout_seconds: float = 15.0) -> None:
        self.con = duckdb.connect(":memory:")
        self.con.execute("CREATE SCHEMA IF NOT EXISTS staging")
        self.con.execute("CREATE SCHEMA IF NOT EXISTS uploads_ro")
        self.lock = threading.RLock()
        self.databases: dict[str, dict[str, Any]] = {}
        self.staging_tables: dict[str, dict[str, Any]] = {}
        self.schema: dict[str, Any] = {}
        self._counter = 0
        self._has_prod = False
        self._locked_con_id: int | None = None
        self.query_timeout_seconds = query_timeout_seconds
        # Per-user access policy, refreshed by the API layer on every request.
        self.row_policies: rls.Policy = {}
        self.denied_tables: set[str] = set()
        self.allow_restricted = False

    def _sql_str(self, s: str) -> str:
        return s.replace("'", "''")

    def set_access_policy(
        self,
        *,
        row_policies: rls.Policy | None = None,
        denied_tables: set[str] | None = None,
        allow_restricted: bool = False,
    ) -> None:
        """Apply a user's tenant/row policy and optional restricted-table list.

        Called on every authenticated request, so a role or scope change takes effect
        immediately without rebuilding the user's workspace.
        """
        with self.lock:
            self.row_policies = row_policies or {}
            self.denied_tables = {str(t).lower() for t in (denied_tables or set()) if str(t).strip()}
            self.allow_restricted = bool(allow_restricted)

    def _lock_sandbox(self) -> None:
        """Disable DuckDB external filesystem/network access before executing user SQL."""
        cid = id(self.con)
        if self._locked_con_id == cid:
            return
        try:
            self.con.execute("SET enable_external_access = false")
        except Exception:
            pass
        self._locked_con_id = cid

    def _rebuild_connection_locked(self) -> None:
        """Re-create in-memory DuckDB connection when external access was already locked.

        Preserves all staged tables in memory and re-attaches configured read-only sources.
        """
        staged_backup: list[tuple[str, list[tuple[str, str]], list[list[Any]], dict[str, Any]]] = []
        for tbl, info in self.staging_tables.items():
            try:
                cols = [(c["name"], c["type"]) for c in info.get("columns", [])]
                rows = [list(r) for r in self.con.execute(f"SELECT * FROM staging.{quote_ident(tbl)}").fetchall()]
                staged_backup.append((tbl, cols, rows, dict(info)))
            except Exception:
                pass
        try:
            self.con.close()
        except Exception:
            pass
        self.con = duckdb.connect(":memory:")
        self.con.execute("CREATE SCHEMA IF NOT EXISTS staging")
        self.con.execute("CREATE SCHEMA IF NOT EXISTS uploads_ro")
        self._locked_con_id = None
        self._has_prod = False
        saved_dbs = list(self.databases.items())
        self.databases.clear()
        for db_id, entry in saved_dbs:
            p = Path(entry["path"])
            if p.exists():
                self._attach_into_con_locked(db_id, p, entry["name"], forced_alias=entry.get("alias"))
        self.staging_tables.clear()
        for tbl, col_defs, rows, meta in staged_backup:
            self.register_staging_table(
                tbl, col_defs, rows,
                source_name=meta.get("source_name", "uploaded_report"),
                source_type=meta.get("source_type", "report"),
                area=meta.get("area", "uploaded_doc"),
            )
        self._rebuild_schema()

    def _rebuild_schema(self) -> None:
        with self.lock:
            merged: dict[str, Any] = {}
            for db in self.databases.values():
                merged.update(db["tables"])
            for tbl, info in self.staging_tables.items():
                merged[f"staging.{tbl}"] = info
            self.schema = merged

    def has_retail_schema(self) -> bool:
        with self.lock:
            return "fact_sales_line" in self.schema and "agg_daily_branch_kpi" in self.schema

    def describe_schema_context(self) -> str:
        """Return schema ownership/hints dynamically (domain-agnostic, zero live values)."""
        with self.lock:
            if self.has_retail_schema():
                return RETAIL_OWNERSHIP
            if not self.schema:
                return ""
            lines = ["Schema Column Roles (schema-only; zero live data values):"]
            for tbl, info in self.schema.items():
                cols = info.get("columns") or []
                dates = [c["name"] for c in cols if any(k in c["type"].upper() for k in ("DATE", "TIME"))]
                nums = [c["name"] for c in cols if any(k in c["type"].upper() for k in ("INT", "DOUBLE", "FLOAT", "DECIMAL", "NUMERIC"))]
                hints = []
                if dates:
                    hints.append(f"date/time: {', '.join(dates[:4])}")
                if nums:
                    hints.append(f"numeric/id: {', '.join(nums[:6])}")
                if hints:
                    lines.append(f"- {tbl}: " + " | ".join(hints))
            return "\n".join(lines) if len(lines) > 1 else ""

    def _attach_into_con_locked(
        self, db_id: str, path: Path, display_name: str, *, forced_alias: str | None = None
    ) -> dict[str, Any]:
        ext = path.suffix.lower()
        p_str = str(path.resolve())
        tables: dict[str, Any] = {}
        use_prod_alias = ext in (".duckdb", ".sqlite", ".db") and not self._has_prod
        alias = forced_alias or ("prod" if use_prod_alias else f"src_{db_id}")

        if ext in (".duckdb", ".sqlite", ".db"):
            if ext in (".sqlite", ".db"):
                try:
                    self.con.execute("LOAD sqlite;")
                except Exception:
                    self.con.execute("INSTALL sqlite; LOAD sqlite;")
                self.con.execute(f"ATTACH '{self._sql_str(p_str)}' AS {quote_ident(alias)} (TYPE SQLITE, READ_ONLY)")
            else:
                self.con.execute(f"ATTACH '{self._sql_str(p_str)}' AS {quote_ident(alias)} (READ_ONLY)")
            if alias == "prod":
                self._has_prod = True
            cols = self.con.execute(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_catalog = ? ORDER BY table_name, ordinal_position",
                [alias],
            ).fetchall()
            est = dict(self.con.execute(
                "SELECT table_name, estimated_size FROM duckdb_tables() WHERE database_name = ?",
                [alias],
            ).fetchall())
            for tbl, col, dtype in cols:
                tables.setdefault(tbl, {"columns": [], "row_count": int(est.get(tbl, 0) or 0)})
                tables[tbl]["columns"].append({"name": col, "type": dtype})
            for tbl in tables:
                qt = quote_ident(tbl)
                qa = quote_ident(alias)
                self.con.execute(f"CREATE OR REPLACE VIEW {qt} AS SELECT * FROM {qa}.{qt}")
            kind = "sqlite" if ext in (".sqlite", ".db") else "duckdb"
        else:
            self.con.execute("CREATE SCHEMA IF NOT EXISTS uploads_ro")
            tbl = re.sub(r"[^a-zA-Z0-9_]", "_", path.stem).strip("_") or f"tbl_{db_id}"
            qt = quote_ident(tbl)
            if ext in (".xlsx", ".xls"):
                try:
                    import openpyxl
                except Exception as exc:
                    raise RuntimeError("openpyxl is required to attach Excel files.") from exc
                from staging_reconciler import _normalize_table
                wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
                ws = wb.active
                all_rows = [list(r) for r in ws.iter_rows(values_only=True)]
                wb.close()
                non_empty = [r for r in all_rows if any(c is not None and str(c).strip() != "" for c in r)]
                if not non_empty:
                    raise ValueError(f"Excel file '{path.name}' is empty.")
                col_defs, norm_rows = _normalize_table(non_empty[0], non_empty[1:])
                cols_sql = ", ".join(f"{quote_ident(c)} {t}" for c, t in col_defs)
                self.con.execute(f"CREATE OR REPLACE TABLE uploads_ro.{qt} ({cols_sql})")
                if norm_rows:
                    placeholders = ", ".join(["?"] * len(col_defs))
                    self.con.executemany(f"INSERT INTO uploads_ro.{qt} VALUES ({placeholders})", norm_rows)
            else:
                if ext == ".tsv":
                    expr = f"read_csv_auto('{self._sql_str(p_str)}', delim='\\t')"
                elif ext == ".csv":
                    expr = f"read_csv_auto('{self._sql_str(p_str)}')"
                else:
                    expr = f"read_parquet('{self._sql_str(p_str)}')"
                self.con.execute(f"CREATE OR REPLACE TABLE uploads_ro.{qt} AS SELECT * FROM {expr}")

            self.con.execute(f"CREATE OR REPLACE VIEW {qt} AS SELECT * FROM uploads_ro.{qt}")
            desc = self.con.execute(f"DESCRIBE uploads_ro.{qt}").fetchall()
            cnt = int(self.con.execute(f"SELECT COUNT(*) FROM uploads_ro.{qt}").fetchone()[0])
            tables[tbl] = {"columns": [{"name": r[0], "type": r[1]} for r in desc], "row_count": cnt}
            alias = None
            kind = ext.lstrip(".")

        entry = {"id": db_id, "name": display_name, "kind": kind, "path": p_str, "alias": alias, "tables": tables}
        self.databases[db_id] = entry
        return entry

    def attach_file(self, path: Path, display_name: str | None = None) -> dict[str, Any]:
        ext = path.suffix.lower()
        if ext not in SUPPORTED_EXTS:
            raise ValueError(f"Unsupported file type: {ext}")

        with self.lock:
            if self._locked_con_id == id(self.con):
                self._rebuild_connection_locked()
            self._counter += 1
            db_id = f"db_{self._counter}"
            entry = self._attach_into_con_locked(db_id, path, display_name or path.name)
            self._rebuild_schema()
            return entry

    def remove_db(self, db_id: str) -> None:
        with self.lock:
            if db_id not in self.databases:
                raise KeyError(db_id)
            if self._locked_con_id == id(self.con):
                self.databases.pop(db_id)
                self._rebuild_connection_locked()
                return
            entry = self.databases.pop(db_id)
            for tbl in entry["tables"]:
                qt = quote_ident(tbl)
                self.con.execute(f"DROP VIEW IF EXISTS {qt}")
                if not entry.get("alias"):
                    self.con.execute(f"DROP TABLE IF EXISTS uploads_ro.{qt}")
            if entry.get("alias"):
                if entry["alias"] == "prod":
                    self._has_prod = False
                self.con.execute(f"DETACH {quote_ident(entry['alias'])}")
            for rem in self.databases.values():
                if rem.get("alias"):
                    qa = quote_ident(rem["alias"])
                    for tbl in rem["tables"]:
                        qt = quote_ident(tbl)
                        self.con.execute(f"CREATE OR REPLACE VIEW {qt} AS SELECT * FROM {qa}.{qt}")
                else:
                    for tbl in rem["tables"]:
                        qt = quote_ident(tbl)
                        self.con.execute(f"CREATE OR REPLACE VIEW {qt} AS SELECT * FROM uploads_ro.{qt}")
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
        """Execute validated DDL/DML ONLY inside `staging.*`, blocking prod/main/external access."""
        cleaned = (sql or "").strip().rstrip(";")
        unquoted = _strip_sql_literals(cleaned)
        if PROD_MUTATION_RE.search(unquoted) or PRAGMA_MUTATION.search(unquoted):
            raise PermissionError("Blocked: write/DDL/DML operations targeting read-only 'prod' catalog are forbidden.")
        try:
            stmts = sqlglot.parse(cleaned, read="duckdb")
        except Exception as exc:
            raise ValueError(f"SQL syntax error: {exc}") from exc
        if len(stmts) != 1 or stmts[0] is None:
            raise PermissionError("Blocked: only a single staging SQL statement is allowed.")
        ok_mut, err = self._is_staging_mutation_safe(stmts[0])
        if not ok_mut:
            raise PermissionError(err)
        exec_sql = cleaned
        if self.row_policies and params is None:
            stmts[0], applied = rls.apply_row_policies(stmts[0], self.row_policies)
            if applied:
                exec_sql = stmts[0].sql(dialect="duckdb")
        with self.lock:
            self._lock_sandbox()
            if params is not None:
                self.con.execute(cleaned, params)
            else:
                self.con.execute(exec_sql)
            self.sync_staging_registry()

    def register_staging_table(
        self,
        table_name: str,
        col_defs: list[tuple[str, str]],
        rows: list[list[Any]],
        source_name: str = "uploaded_report",
        source_type: str = "report",
        area: str = "uploaded_doc",
    ) -> dict[str, Any]:
        """Create/replace staging.<table_name> and bulk-load normalized rows safely."""
        safe_tbl = re.sub(r"[^a-zA-Z0-9_]", "_", table_name).strip("_") or "uploaded_report"
        safe_cols: list[tuple[str, str]] = []
        seen_cols: set[str] = set()
        for idx, (raw_col, raw_type) in enumerate(col_defs):
            col_clean = re.sub(r"[^a-zA-Z0-9_]", "_", str(raw_col or "").strip()).strip("_") or f"col_{idx + 1}"
            base = col_clean
            n = 2
            while col_clean.lower() in seen_cols:
                col_clean = f"{base}_{n}"
                n += 1
            seen_cols.add(col_clean.lower())
            type_clean = str(raw_type or "VARCHAR").strip().upper()
            if not _SAFE_TYPE_RE.match(type_clean):
                type_clean = "VARCHAR"
            safe_cols.append((col_clean, type_clean))

        qt = quote_ident(safe_tbl)
        cols_sql = ", ".join(f"{quote_ident(c)} {t}" for c, t in safe_cols)
        placeholders = ", ".join(["?"] * len(safe_cols))
        with self.lock:
            self.con.execute("CREATE SCHEMA IF NOT EXISTS staging")
            self.con.execute(f"CREATE OR REPLACE TABLE staging.{qt} ({cols_sql})")
            if rows:
                self.con.executemany(
                    f"INSERT INTO staging.{qt} VALUES ({placeholders})",
                    rows,
                )
            cnt = int(self.con.execute(f"SELECT COUNT(*) FROM staging.{qt}").fetchone()[0])
            desc = self.con.execute(f"DESCRIBE staging.{qt}").fetchall()
            info = {
                "columns": [{"name": r[0], "type": r[1]} for r in desc],
                "row_count": cnt,
                "source_name": source_name,
                "source_type": source_type,
                "area": area,
            }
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
                qt = quote_ident(tbl)
                cnt = int(self.con.execute(f"SELECT COUNT(*) FROM staging.{qt}").fetchone()[0])
                desc = self.con.execute(f"DESCRIBE staging.{qt}").fetchall()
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
        dst = re.sub(r"[^a-zA-Z0-9_]", "_", target_table or f"{src}_work").strip("_") or "staged_work"
        with self.lock:
            if src not in self.staging_tables:
                raise KeyError(source_table)
            self.con.execute(f"CREATE OR REPLACE TABLE staging.{quote_ident(dst)} AS SELECT * FROM staging.{quote_ident(src)}")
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
            self.con.execute(f"DROP TABLE IF EXISTS staging.{quote_ident(safe_tbl)}")
            self._rebuild_schema()

    def clear_staging_tables(self) -> None:
        with self.lock:
            for tbl in list(self.staging_tables.keys()):
                self.con.execute(f"DROP TABLE IF EXISTS staging.{quote_ident(tbl)}")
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
        """Schema-only metadata for staging tables (ZERO-DATA: no row counts or values)."""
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
        """Return ONLY table names from the loaded schema (ZERO-DATA)."""
        with self.lock:
            tbls = list(self.schema.keys())
        if not tbls:
            return ""
        return f"Available Tables ({len(tbls)}): {', '.join(tbls)}"

    def _is_staging_mutation_safe(self, tree: exp.Expression) -> tuple[bool, str]:
        """Allow TABLE DDL/DML ONLY inside `staging.<table_name>` (never views, schemas, macros, prod, or main)."""
        mutable_types = (exp.Create, exp.Insert, exp.Update, exp.Delete, exp.Alter, exp.Drop)
        if not isinstance(tree, mutable_types):
            return False, "Blocked: only SELECT or staging.* TABLE DDL/DML statements are allowed."

        if isinstance(tree, exp.Create):
            kind = str(tree.args.get("kind") or "TABLE").upper()
            if kind not in ("TABLE", "TEMP TABLE", "TEMPORARY TABLE"):
                return False, f"Blocked: CREATE {kind} is not permitted; only CREATE TABLE staging.<name> is allowed."
        if isinstance(tree, exp.Drop):
            kind = str(tree.args.get("kind") or "TABLE").upper()
            if kind != "TABLE":
                return False, f"Blocked: DROP {kind} is not permitted; only DROP TABLE staging.<name> is allowed."
        if isinstance(tree, exp.Alter):
            kind = str(tree.args.get("kind") or "TABLE").upper()
            if kind != "TABLE":
                return False, f"Blocked: ALTER {kind} is not permitted; only ALTER TABLE staging.<name> is allowed."

        fn_err = _tree_has_forbidden_calls(tree, allow_root_mutation=True)
        if fn_err:
            return False, fn_err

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
        if cat and cat != "memory":
            return False, f"Blocked: mutations must target `staging.<table_name>` (cannot modify catalog '{cat}')."
        if sch != "staging":
            return False, f"Blocked: mutations are only permitted in `staging.*` (got schema '{sch or 'default'}')."
        return True, ""

    def guardrail_and_execute(
        self,
        sql: str,
        *,
        allow_staging_ddl: bool = False,
        max_rows: int = 1000,
        timeout_seconds: float | None = None,
    ) -> tuple[bool, str, list[str], list[list[Any]], str]:
        """Validate AST, enforce sandbox lockdown + query timeout, run EXPLAIN/execute."""
        cleaned_in = (sql or "").strip().rstrip(";")
        if not cleaned_in:
            return False, "", [], [], "Empty SQL query."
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

        read_types = tuple(
            getattr(exp, name)
            for name in ("Select", "Union", "Intersect", "Except")
            if hasattr(exp, name)
        )
        t_limit = timeout_seconds if timeout_seconds is not None else self.query_timeout_seconds

        if isinstance(tree, read_types):
            fn_err = _tree_has_forbidden_calls(tree, allow_root_mutation=False)
            if fn_err:
                return False, cleaned_in, [], [], fn_err
            if self.denied_tables and not self.allow_restricted:
                blocked_tbl = rls.denied_tables_in(tree, self.denied_tables)
                if blocked_tbl:
                    return False, cleaned_in, [], [], (
                        f"Blocked: table '{blocked_tbl}' is restricted for your role."
                    )
            if self.row_policies:
                tree, _ = rls.apply_row_policies(tree, self.row_policies)
            if tree.args.get("limit") is None and not any(isinstance(n, (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)) for n in tree.walk()):
                tree = tree.limit(max_rows)
            safe_sql = tree.sql(dialect="duckdb")
            with self.lock:
                self._lock_sandbox()
                cur = self.con.cursor()
                timer = threading.Timer(t_limit, self.con.interrupt) if t_limit > 0 else None
                try:
                    if timer:
                        timer.start()
                    cur.execute(f"EXPLAIN {safe_sql}")
                    cur.execute(safe_sql)
                    rows = cur.fetchmany(max_rows)
                    cols = [d[0] for d in cur.description] if cur.description else []
                    return True, safe_sql, cols, json_safe([list(r) for r in rows]), ""
                except Exception as exc:
                    msg = strip_ansi(str(exc))
                    if "interrupt" in msg.lower():
                        msg = f"Query timed out after {t_limit:.0f}s."
                    return False, safe_sql, [], [], msg
                finally:
                    if timer:
                        timer.cancel()
                    cur.close()

        if allow_staging_ddl:
            ok_mut, mut_err = self._is_staging_mutation_safe(tree)
            if not ok_mut:
                return False, cleaned_in, [], [], mut_err
            if self.denied_tables and not self.allow_restricted:
                blocked_tbl = rls.denied_tables_in(tree, self.denied_tables)
                if blocked_tbl:
                    return False, cleaned_in, [], [], (
                        f"Blocked: table '{blocked_tbl}' is restricted for your role."
                    )
            exec_sql = cleaned_in
            if self.row_policies:
                tree, applied = rls.apply_row_policies(tree, self.row_policies)
                if applied:
                    # Re-serialize so the executed statement carries the row filters.
                    exec_sql = tree.sql(dialect="duckdb")
            with self.lock:
                self._lock_sandbox()
                cur = self.con.cursor()
                timer = threading.Timer(t_limit, self.con.interrupt) if t_limit > 0 else None
                try:
                    if timer:
                        timer.start()
                    cur.execute(exec_sql)
                    rows = cur.fetchall() if cur.description else [["OK"]]
                    cols = [d[0] for d in cur.description] if cur.description else ["status"]
                except Exception as exc:
                    msg = strip_ansi(str(exc))
                    if "interrupt" in msg.lower():
                        msg = f"Query timed out after {t_limit:.0f}s."
                    return False, cleaned_in, [], [], msg
                finally:
                    if timer:
                        timer.cancel()
                    cur.close()
            self.sync_staging_registry()
            return True, cleaned_in, cols, json_safe([list(r) for r in rows]), ""

        return False, cleaned_in, [], [], "Blocked: only read-only SELECT queries are allowed."


class WorkspacePool:
    """Per-user isolated MultiDBEngine workspaces for 100+ concurrent organization users.

    All users share the same read-only attached production databases while receiving an
    isolated in-memory DuckDB connection + `staging.*` workspace so staging uploads,
    forecasts, and SQL mutations never leak across users or contend on one global lock.
    """

    def __init__(self, max_workspaces: int = 256) -> None:
        self._lock = threading.RLock()
        self._shared_sources: list[dict[str, Any]] = []
        self._workspaces: OrderedDict[str, MultiDBEngine] = OrderedDict()
        self._max_workspaces = max_workspaces
        self._seq = 0

    def attach_shared_file(self, path: Path, display_name: str | None = None) -> dict[str, Any]:
        ext = path.suffix.lower()
        if ext not in SUPPORTED_EXTS:
            raise ValueError(f"Unsupported file type: {ext}")
        with self._lock:
            self._seq += 1
            sid = f"db_{self._seq}"
            p_res = str(path.resolve())
            name = display_name or path.name
            # Validate by attaching to a probe engine first (or all live engines)
            probe = MultiDBEngine()
            entry = probe.attach_file(path, display_name=name)
            entry["id"] = sid
            probe.con.close()
            self._shared_sources.append({"id": sid, "path": p_res, "name": name, "entry": entry})
            # Attach into active workspaces
            for uid, eng in list(self._workspaces.items()):
                try:
                    eng.attach_file(path, display_name=name)
                    # Keep shared ID aligned
                    last_k = list(eng.databases.keys())[-1]
                    if last_k != sid:
                        eng.databases[sid] = eng.databases.pop(last_k)
                        eng.databases[sid]["id"] = sid
                except Exception:
                    self._workspaces.pop(uid, None)
            return entry

    def remove_shared_db(self, db_id: str) -> None:
        with self._lock:
            idx = next((i for i, s in enumerate(self._shared_sources) if s["id"] == db_id), None)
            if idx is None:
                raise KeyError(db_id)
            self._shared_sources.pop(idx)
            for eng in list(self._workspaces.values()):
                if db_id in eng.databases:
                    eng.remove_db(db_id)

    def get_workspace(self, user_id: str) -> MultiDBEngine:
        uid = user_id or "default"
        with self._lock:
            eng = self._workspaces.get(uid)
            if eng is not None:
                self._workspaces.move_to_end(uid)
                return eng
            eng = MultiDBEngine()
            for src in self._shared_sources:
                p = Path(src["path"])
                if p.exists():
                    ent = eng.attach_file(p, display_name=src["name"])
                    old_id = ent["id"]
                    if old_id != src["id"]:
                        eng.databases[src["id"]] = eng.databases.pop(old_id)
                        eng.databases[src["id"]]["id"] = src["id"]
            self._workspaces[uid] = eng
            while len(self._workspaces) > self._max_workspaces:
                _, evicted = self._workspaces.popitem(last=False)
                try:
                    evicted.con.close()
                except Exception:
                    pass
            return eng

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "shared_databases": len(self._shared_sources),
                "active_workspaces": len(self._workspaces),
                "max_workspaces": self._max_workspaces,
            }
