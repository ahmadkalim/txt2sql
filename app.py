"""SQL & Analytics Assistant Console v2 — Enterprise FastAPI Backend."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import urlparse

import sqlglot
from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlglot import exp

import api_store
import auth
import branches
import exec_feedback
import memory_logger
import observability
import rls
import schema_pack
import sso
import state_store
from db_engine import MultiDBEngine, SUPPORTED_EXTS, WorkspacePool, strip_ansi, temporal_ground_truth
from ds_pipeline import (
    answer_trend_question,
    build_chart_from_results,
    is_ds_followup_request,
    is_ds_prediction_request,
    is_growth_question,
    is_stockout_risk_request,
    run_deterministic_stockout_risk,
    run_ds_pipeline,
    wants_chart,
)
from memory_logger import SessionStore, json_safe, sanitize_error_text, scrub_prompt_data
from providers import (
    CATALOG_MODELS,
    generate_with_failover,
    get_cooldowns_snapshot,
    get_public_settings,
    load_settings,
    parse_spec,
    save_settings,
    test_all_providers,
)
from result_interpreter import interpret_results
from staging_reconciler import (
    ingest_file_to_staging,
    ingest_tabular_to_staging,
    resolve_staged_table_name,
    run_deterministic_reconciliation,
    split_instructions_and_data,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
UPLOADS_DIR = Path("/tmp/uploads") if os.environ.get("VERCEL") else (BASE_DIR / "uploads")
STATIC_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(50 * 1024 * 1024)))
MAX_QUESTION_CHARS = int(os.environ.get("MAX_QUESTION_CHARS", "32000"))
_STARTED_AT = time.monotonic()

observability.configure_logging()
logger = logging.getLogger("app")

# Tables non-admin roles may never read (comma-separated env override).
_RESTRICTED_TABLES = {
    t.strip().lower()
    for t in os.environ.get("RESTRICTED_TABLES", "").split(",")
    if t.strip()
}


def _restricted_tables() -> set[str]:
    """Read the restricted-table list from the environment (re-read so it can change without a restart)."""
    return {
        t.strip().lower()
        for t in os.environ.get("RESTRICTED_TABLES", "").split(",")
        if t.strip()
    }
_CSRF_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_CSRF_EXEMPT = {"/api/auth/login", "/api/auth/bootstrap", "/api/auth/sso/callback"}


def api_mode() -> bool:
    """Hosted API mode: API key only, fixed schema pack, no uploads, no API docs page."""
    return os.environ.get("API_MODE", "0").strip().lower() in ("1", "true", "yes", "on")


def auth_required() -> bool:
    """Sign-in is off by default; set AUTH_REQUIRED=1 to enforce logins again.

    API_MODE always turns sign-in on: an exposed API server must never fall back to the
    built-in local administrator.
    """
    if api_mode():
        return True
    return os.environ.get("AUTH_REQUIRED", "0").strip().lower() in ("1", "true", "yes", "on")


# Routes that must not exist on a hosted, schema-fixed server.
_API_MODE_CLOSED_PATHS = (
    "/api/databases",
    "/api/staging/upload",
    "/api/staging/sql",
)

_ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000").split(",")
    if o.strip()
]

app = FastAPI(
    title="SQL & Analytics Console v2 — Enterprise",
    docs_url=None if api_mode() else "/docs",
    redoc_url=None if api_mode() else "/redoc",
    openapi_url=None if api_mode() else "/openapi.json",
)
# The hosted API is called with an API key header and no cookies, so the browser
# client page (a local file, or any origin) may call it. The console keeps the
# strict origin list.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if api_mode() else _ALLOWED_ORIGINS,
    allow_credentials=not api_mode(),
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Multi-user isolated workspaces + backward-compatible single db_engine reference for direct unit tests
workspaces = WorkspacePool(max_workspaces=256)
db_engine = MultiDBEngine()
_DEFAULT_ENGINE_REF = db_engine
sessions = SessionStore(max_turns_in_prompt=8, max_cached_sessions=256)
rate_limiter = auth.SlidingWindowRateLimiter()
_LAST_RECONCILE_FP: dict[tuple[str, str, str], dict[str, str]] = {}

_METRICS_LOCK = threading.Lock()
_TELEMETRY = {"total_queries": 0, "failed_queries": 0, "total_exec_ms": 0.0}


def _apply_access_policy(eng: MultiDBEngine, user: dict[str, Any] | None) -> MultiDBEngine:
    """Push the caller's row scope and restricted-table rules into the engine."""
    if not isinstance(user, dict):
        eng.set_access_policy(allow_restricted=True)
        return eng
    is_admin = user.get("role") == "admin"
    eng.set_access_policy(
        row_policies=rls.normalize_policies(user.get("scope") or {}),
        denied_tables=set() if is_admin else _restricted_tables(),
        allow_restricted=is_admin,
    )
    return eng


def _resolve_engine(user: dict[str, Any] | None = None) -> MultiDBEngine:
    """Return per-user isolated workspace in multi-user HTTP mode, or `db_engine` when patched/direct."""
    if db_engine is not _DEFAULT_ENGINE_REF or user is None:
        return _apply_access_policy(db_engine, user)
    return _apply_access_policy(workspaces.get_workspace(str(user["id"])), user)


def _pack_when_no_database(eng: MultiDBEngine) -> schema_pack.SchemaPack | None:
    """Return the schema pack when the workspace has no database attached.

    The console then writes SQL from schema/ only and executes nothing locally. The
    generated T-SQL is handed to the user to run in SQL Server. Set
    CONSOLE_SCHEMA_ONLY=0 to use the older DuckDB workspace path instead.
    """
    if os.environ.get("CONSOLE_SCHEMA_ONLY", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    if getattr(eng, "schema", None):
        return None
    try:
        return schema_pack.load_pack(strict=api_mode())
    except Exception:
        return None


def _pack_schema_view(pack: schema_pack.SchemaPack) -> dict[str, Any]:
    """Build the schema-panel shape (table -> columns) from the pack, no database needed."""
    types: dict[str, dict[str, str]] = {}
    for block in re.split(r"CREATE\s+TABLE", pack.ddl, flags=re.I)[1:]:
        head = re.search(r"\[?(\w+)\]?\s*\(", block)
        if not head:
            continue
        colmap: dict[str, str] = {}
        for line in block[: block.find(");")].splitlines():
            col = re.match(
                r"\s*\[?(\w+)\]?\s+([a-zA-Z]+(?:\([^)]*\))?)\s+"
                r"(?:IDENTITY\([^)]*\)\s+)?(?:NOT NULL|NULL)",
                line,
            )
            if col:
                colmap[col.group(1)] = col.group(2)
        types[head.group(1)] = colmap
    view: dict[str, Any] = {}
    documented = pack.semantics.get("tables") or {}
    for tbl, cols in pack.tables.items():
        meta = documented.get(tbl) if isinstance(documented.get(tbl), dict) else {}
        notes = meta.get("columns") or {}
        view[tbl] = {
            "columns": [
                {"name": c, "type": types.get(tbl, {}).get(c, ""), "description": notes.get(c, "")}
                for c in cols
            ],
            "row_count": None,
            "description": meta.get("description", ""),
            "source": f"schema pack {pack.version}",
        }
    return view


@asynccontextmanager
async def lifespan(_: FastAPI):
    load_settings()
    if api_mode():
        # The structure is part of the code base. Refuse to serve a mismatched pack.
        pack = schema_pack.load_pack(strict=True, force=True)
        logger.info(
            "schema pack loaded",
            extra={"event": "schema_pack", "version": pack.version, "tables": len(pack.tables)},
        )
    auth.ensure_env_admin()
    if not auth_required():
        operator = auth.ensure_local_operator()
        logger.warning(
            "sign-in disabled; console runs as a local administrator",
            extra={"event": "auth_disabled", "username": operator["username"]},
        )
    purged = observability.purge_expired_logs()
    if purged:
        logger.info("purged expired log files", extra={"event": "log_retention", "rows": purged})
    # Only an explicit DEFAULT_DB_PATH attaches a database. The console runs from the
    # schema pack (schema/) when nothing is attached; no sample database is loaded.
    default_db_env = os.environ.get("DEFAULT_DB_PATH", "").strip()
    if default_db_env and Path(default_db_env).exists():
        try:
            workspaces.attach_shared_file(Path(default_db_env))
            db_engine.attach_file(Path(default_db_env))
        except Exception:
            logger.exception("failed to attach default database", extra={"path": default_db_env})
    yield


app.router.lifespan_context = lifespan


def _origin_allowed(request: Request, origin: str) -> bool:
    """Same-origin check for cookie-authenticated mutations (CSRF defence)."""
    parsed = urlparse(origin or "")
    if not parsed.netloc:
        return True
    allowed = {urlparse(o).netloc for o in _ALLOWED_ORIGINS if urlparse(o).netloc}
    allowed.add(request.headers.get("host", ""))
    return parsed.netloc in allowed


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    request_id = (request.headers.get("x-request-id") or "")[:64] or os.urandom(8).hex()
    token = observability.request_id_ctx.set(request_id)
    started = time.perf_counter()
    try:
        if api_mode() and request.url.path.startswith(_API_MODE_CLOSED_PATHS):
            return JSONResponse(
                {"detail": "This route is disabled on the hosted API server (fixed schema mode)."},
                status_code=403,
            )
        cookie_auth = not (
            request.headers.get("authorization") or request.headers.get("x-api-key")
        )
        if (
            cookie_auth
            and request.method.upper() in _CSRF_METHODS
            and request.url.path not in _CSRF_EXEMPT
        ):
            origin = request.headers.get("origin") or request.headers.get("referer") or ""
            if origin and not _origin_allowed(request, origin):
                auth.record_audit(
                    "csrf_blocked", ip_address=_client_ip(request),
                    detail=f"{request.method} {request.url.path} origin={origin[:120]}", ok=False,
                )
                return JSONResponse({"detail": "Cross-origin request blocked."}, status_code=403)
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("unhandled request error", extra={"method": request.method, "path": request.url.path})
            return JSONResponse({"detail": "Internal server error"}, status_code=500)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Request-ID"] = request_id
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; media-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        logger.info(
            "http_request",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            },
        )
        return response
    finally:
        observability.request_id_ctx.reset(token)


def _trusted_proxies() -> set[str]:
    raw = os.environ.get("API_TRUSTED_PROXIES", "")
    return {_normalize_ip(i) for i in raw.split(",") if i.strip()}


def _normalize_ip(ip: str) -> str:
    """Compare an IPv4 address and its IPv6-mapped twin as one address."""
    value = (ip or "").strip().lower()
    if value.startswith("::ffff:") and "." in value:
        value = value[7:]
    return value


def _client_ip(request: Request) -> str:
    """Return the real client address.

    ``X-Forwarded-For`` is set by the caller, so it is read only when the direct peer
    is a proxy named in ``API_TRUSTED_PROXIES``. Otherwise any client could claim a
    white-listed address and pass ``API_ALLOWED_IPS``.
    """
    peer = request.client.host if request.client else "unknown"
    trusted = _trusted_proxies()
    if trusted and _normalize_ip(peer) in trusted:
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        for hop in reversed(hops):
            if _normalize_ip(hop) not in trusted:
                return _normalize_ip(hop)
    return _normalize_ip(peer)


def _ip_allowed(ip: str, allowed: list[str]) -> bool:
    return _normalize_ip(ip) in {_normalize_ip(a) for a in allowed}


def _extract_auth_token(request: Request) -> tuple[str | None, str | None]:
    auth_hdr = request.headers.get("authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        if tok.startswith("sc_"):
            return None, tok
        return tok, None
    api_key = request.headers.get("x-api-key", "").strip()
    if api_key:
        return None, api_key
    cookie_tok = request.cookies.get(auth.SESSION_COOKIE_NAME)
    if cookie_tok:
        return cookie_tok, None
    return None, None


_PASSWORD_CHANGE_PATHS = {
    "/api/auth/status",
    "/api/auth/password",
    "/api/auth/logout",
    "/api/auth/mfa/enroll",
    "/api/auth/mfa/activate",
}


async def get_current_user(request: Request) -> dict[str, Any]:
    tok, api_key = _extract_auth_token(request)
    user = auth.verify_api_key(api_key) if api_key else (auth.verify_token(tok) if tok else None)
    if not user and not auth_required():
        # Sign-in screen removed for now: every request runs as the local operator.
        user = auth.ensure_local_operator()
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")
    if user.get("must_change_password") and request.url.path not in _PASSWORD_CHANGE_PATHS:
        raise HTTPException(
            status_code=403,
            detail="Password change required before using the console.",
            headers={"X-Password-Change-Required": "1"},
        )
    return user


def require_roles(*roles: str):
    async def _dep(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        if user.get("role") not in roles:
            raise HTTPException(status_code=403, detail=f"Role '{user.get('role')}' lacks permission for this action.")
        return user
    return _dep


def _enforce_rate_limit(key: str, limit: int, window_seconds: int = 60) -> None:
    ok, retry_after = rate_limiter.check(key, limit=limit, window_seconds=window_seconds)
    if not ok:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded. Try again in {retry_after}s.",
            headers={"Retry-After": str(retry_after)},
        )


def sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(json_safe(data))}\n\n"


def _extract_json_str_field(text: str, key: str) -> str:
    """Extract a JSON string field even if the outer JSON was truncated."""
    m = re.search(rf'"{key}"\s*:\s*"((?:\\.|[^"\\])*)"?', text, re.DOTALL)
    if not m:
        return ""
    raw_val = m.group(1)
    try:
        return json.loads(f'"{raw_val}"')
    except Exception:
        return raw_val.replace('\\n', '\n').replace('\\"', '"').strip()


def _parse_json_response(raw: str) -> dict[str, Any]:
    cleaned = re.sub(r"```(?:json)?\s*(.*?)```", r"\1", raw, flags=re.DOTALL | re.IGNORECASE).strip()
    m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    # Scan balanced JSON objects in case prose wrapped extra braces
    for i, ch in enumerate(cleaned):
        if ch == "{":
            depth = 0
            in_s = False
            esc_c = False
            for j in range(i, len(cleaned)):
                cj = cleaned[j]
                if in_s:
                    if esc_c:
                        esc_c = False
                    elif cj == "\\":
                        esc_c = True
                    elif cj == '"':
                        in_s = False
                elif cj == '"':
                    in_s = True
                elif cj == "{":
                    depth += 1
                elif cj == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            obj = json.loads(cleaned[i : j + 1])
                            if isinstance(obj, dict) and ("mode" in obj or "sql" in obj or "chat_response" in obj):
                                return obj
                        except Exception:
                            pass
                        break
    if '"chat_response"' in cleaned or '"mode"' in cleaned:
        mode = _extract_json_str_field(cleaned, "mode").upper() or "CHAT_ONLY"
        chat_resp = _extract_json_str_field(cleaned, "chat_response")
        sql_val = _extract_json_str_field(cleaned, "sql")
        if mode not in ("CHAT_ONLY", "HYBRID", "SQL_ONLY"):
            mode = "HYBRID" if sql_val else "CHAT_ONLY"
        return {
            "mode": mode,
            "chat_response": chat_resp or ("" if mode == "SQL_ONLY" else "Response was partially truncated; please increase Max Output Tokens in Settings."),
            "sql": sql_val,
        }
    fence = re.search(r"```sql\s*(.*?)```", raw, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        return {"mode": "HYBRID", "chat_response": "Here is the query result.", "sql": fence.group(1).strip()}
    if re.match(r"^\s*(SELECT\s+|WITH\s+[a-zA-Z_][a-zA-Z0-9_]*\s+AS\s*\()", raw, re.IGNORECASE):
        return {"mode": "HYBRID", "chat_response": "Here is the query result.", "sql": raw.strip()}
    return {"mode": "CHAT_ONLY", "chat_response": raw.strip() or "I could not generate a response.", "sql": ""}


SCHEMA_ONLY_BLINDFOLD = (
    "=== MANDATORY ZERO-DATA PRIVACY FIREWALL — SCHEMA-ONLY SQL GENERATOR ===\n"
    "1. You are a SCHEMA-ONLY SQL GENERATOR. You have ZERO access to database rows, cell values,\n"
    "   row counts, distinct values, or query results.\n"
    "2. The ONLY information you ever receive is table names, column names, data types, static\n"
    "   schema/enum rules, and at most ONE date range (the earliest and latest date of the main\n"
    "   fact table, given only so date filters are valid). Nothing else about the data exists for you.\n"
    "3. Every SQL statement you write executes locally in DuckDB on the user's machine. Query results go\n"
    "   directly to the UI results table/graph and are NEVER returned to you.\n"
    "4. If the user asks whether you can see their raw data, what a query returned, or how many rows exist,\n"
    "   explicitly state: you only see table/column schemas to generate SQL, queries run locally in DuckDB,\n"
    "   and you never see raw data or query results.\n"
    "5. 'chat_response' is ALWAYS a pre-execution description of what the SQL WILL compute. Never summarize,\n"
    "   restate, invent, or estimate actual execution results, row counts, or cell values.\n"
    "=== END MANDATORY ZERO-DATA PRIVACY FIREWALL ===\n\n"
)


def _build_system_prompt(
    tz_name: str,
    session_id: str,
    execution_mode: str = "auto",
    *,
    engine: MultiDBEngine | None = None,
    user_id: str | None = None,
    pack: schema_pack.SchemaPack | None = None,
) -> str:
    eng = engine or db_engine
    cal = temporal_ground_truth(tz_name)
    hist = sessions.format_prompt_history(session_id, user_id=user_id)
    if execution_mode == "chat_only":
        return (
            SCHEMA_ONLY_BLINDFOLD
            + "You are a **Power BI, DBMS, and SQL Analytics Assistant**.\n"
            "Execution Mode is **CHAT_ONLY**: Do NOT generate or execute SQL, and do NOT claim live database row counts or metrics.\n"
            "Respond ONLY with a valid JSON object:\n"
            '{"mode": "CHAT_ONLY", "chat_response": "clear plain-English answer/Power BI/DAX/SQL guidance", "sql": ""}\n\n'
            f"{cal}\n\n{hist}"
        )

    ddl = eng.schema_ddl()
    tables_meta = eng.live_data_range()
    staging_meta = eng.staging_schema_metadata()
    ownership = eng.describe_schema_context()
    coverage = _data_coverage(eng)
    if pack is not None:
        # Hosted API: structure comes from schema/ in this code base, never from an upload.
        ddl = pack.ddl
        tables_meta = f"Available Tables ({len(pack.tables)}): {', '.join(pack.table_names())}"
        staging_meta = ""
        ownership = pack.prompt_block()
        coverage = pack.coverage_text()
    coverage_rule = (
        f"DATA COVERAGE: the main fact table holds dates from {coverage}. Use this only to pick a valid "
        "date filter (for example 'last week', 'this quarter', 'in October'). Never quote it as a metric "
        "and never assume data outside it. If the user asks for a period after the end date, use the "
        "closest period of the same length that ends on the end date, and say that in chat_response.\n"
        if coverage
        else ""
    )
    mode_rule = {
        "hybrid": "Execution Mode is **HYBRID**: You MUST return mode='HYBRID' with a valid DuckDB SELECT query in 'sql' and a concise plain-English explanation in 'chat_response'.",
        "sql_only": "Execution Mode is **SQL_ONLY**: Return mode='SQL_ONLY', chat_response='', and a valid DuckDB SELECT query in 'sql' (minimal tokens, no prose).",
    }.get(
        execution_mode,
        "1. Use mode='CHAT_ONLY' (sql='') ONLY for greetings/chitchat (NEVER run COUNT(*) or CURRENT_TIMESTAMP for greetings), capability questions, or Power BI/DAX/DBMS concepts without DB data.",
    )
    dialect_rule = ""
    if pack is not None:
        # The console prompt below was written for DuckDB. The hosted API writes the
        # dialect of the pack (T-SQL for SQL Server), so this block wins.
        dialect_rule = (
            pack.dialect_text()
            + "\nThis overrides the DuckDB wording in the rules below: write no LIMIT, no"
            " DATE_TRUNC, no INTERVAL, no TRUE/FALSE, no double-quoted identifiers.\n"
        )
    tbl_count_rule = (
        "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_catalog = 'prod' AND table_schema = 'main' AND table_type = 'BASE TABLE'"
        if eng._has_prod
        else "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_schema = 'main'"
    )

    domain_rules = (
        "7. Never confuse dim_branch.store_tier ('Flagship','Standard','Express') with dim_branch.region ('North','South','East','West','Central').\n"
        "8. DATE FILTERING: the DATA COVERAGE line gives only the earliest and latest date of the main fact table. Use it to bound date filters that users ask for (e.g. 'last week', 'this quarter', 'in October') and never quote it as a metric. Only add date/fiscal-quarter filters when the user requests a period or it is relative to Live Temporal Ground Truth (e.g. 'yesterday', 'last Monday').\n"
        "9. `prod` and `main` are STRICTLY READ-ONLY (never INSERT/UPDATE/DELETE/DROP/ALTER/CREATE on `prod` or `main`). Full mutable TABLE DDL/DML (`CREATE TABLE staging.X AS SELECT ...`, `INSERT`, `UPDATE`, `DELETE`, `ALTER TABLE`, `DROP TABLE`) IS allowed ONLY inside `staging.<table_name>`.\n"
        "10. COUNT TRUTHFULNESS & LIMIT N: When the user asks for N items (e.g. '3 missing dates', 'top 3 mismatches'), use LIMIT N (and COUNT(*) OVER () AS total_matches when helpful), and NEVER claim N rows were found if fewer rows exist.\n"
        "11. MONTH/PERIOD COMPARISON & CHARTING: When comparing two months or periods (e.g. 'compare June and July', 'June vs July', 'plot separate lines for June and July with difference'), NEVER return 1 summary row by year and NEVER join on full sale_date. ALWAYS align on EXTRACT(DAY FROM sale_date) AS day_of_month (1..31) with separate columns per month + difference.\n"
        "12. RECALCULATION & ANTI-REPEAT: If the user asks a NEW question, never reuse old SQL. If the user asks the SAME data question again, ALWAYS return a valid SQL query so DuckDB recalculates live results freshly (never return CHAT_ONLY saying you already answered).\n"
        "13. STOCKOUT RISK & RECENT VELOCITY: For stockout risk / days-of-supply questions, ALWAYS: (a) filter `fact_inventory_daily` at the latest `snapshot_date` to `stock_on_hand > 0`; (b) match inventory and sales at the EXACT SAME grain (if output is per branch+product, group sales by `(branch_id, product_id)` — NEVER divide single-branch stock by company-wide sales!); (c) compute `avg_daily_sales` as `SUM(CASE WHEN is_return = FALSE THEN quantity ELSE 0 END) / 14.0` over the last 14 days anchored on the latest `sale_date` (NEVER `AVG(quantity)` per row!); and (d) divide `stock_on_hand` by the UNROUNDED `total_qty / 14.0` before rounding `estimated_days_remaining` to 1 decimal place.\n"
        "14. DATE COLUMNS: prefer the fact table's own date column (e.g. `sale_date`, `snapshot_date`) and a plain range filter. A date dimension may use a different key (`date_id`) or FISCAL periods (`fiscal_quarter`, `fiscal_year` can be offset from the calendar year), so never join a fact date to a dimension column whose name does not match, and never filter a calendar quarter through a fiscal column. For 'this quarter' or 'Q4 2026' compute CALENDAR dates in SQL (e.g. `sale_date >= DATE_TRUNC('QUARTER', CURRENT_DATE)` and `sale_date < DATE_TRUNC('QUARTER', CURRENT_DATE) + INTERVAL '3' MONTH`) and filter the fact table directly.\n"
        "15. RETURNS & SIGNS: return lines are stored with `is_return = TRUE` and a NEGATIVE `quantity`/`net_amt`. For 'most/least returns' use `ABS(SUM(quantity))` or `COUNT(*)`; for net units, filter `is_return = FALSE`.\n\n"
        if eng.has_retail_schema()
        else
        "7. DATE FILTERING: the DATA COVERAGE line gives only the earliest and latest date of the main fact table. Use it to bound date filters that users ask for, and never quote it as a metric. Only add date filters when the user requests a period or relative to Live Temporal Ground Truth.\n"
        "8. `prod` and `main` are STRICTLY READ-ONLY. Mutable TABLE DDL/DML (`CREATE TABLE staging.X AS SELECT ...`, `INSERT`, `UPDATE`, `DELETE`) IS allowed ONLY inside `staging.<table_name>`.\n"
        "9. COUNT TRUTHFULNESS & LIMIT N: Respect requested limits with LIMIT N and use NULLIF(denom, 0) for all ratios.\n"
        "10. RECALCULATION & ANTI-REPEAT: If the user asks a NEW question, write appropriate SQL for that new question. If the user asks the SAME data question again, ALWAYS output a valid SQL query so DuckDB recalculates live results freshly.\n"
        "11. SAME-GRAIN RATES & STOCKOUT RISK: For days-of-supply / stockout-risk / rate queries on ANY schema: (a) filter to positive stock (`> 0`); (b) aggregate stock and sales velocity at the EXACT SAME grouping keys (never divide single-location stock by all-location sales); (c) compute daily velocity as `SUM(qty) / N_days` anchored on the latest `sale_date` in the sales table (NEVER `AVG(qty)` per transaction row); and (d) divide by the unrounded velocity before rounding days remaining.\n"
        "12. DATE COLUMNS: prefer the fact table's own date column and a plain range filter. A joined date dimension may use a different key or fiscal periods, so never join dates on mismatched column names.\n"
        "13. RETURNS & SIGNS: return lines often carry a NEGATIVE quantity. For 'most/least returns' use `ABS(SUM(quantity))` or `COUNT(*)`; for net units, exclude return rows.\n\n"
    )

    if pack is not None:
        # The console prompt below was written for DuckDB and for the demo retail tables.
        # A hosted pack replaces both: only the pack tables exist, in the pack dialect.
        domain_rules = (
            "7. Write one read-only SELECT in the target dialect above, against the pack tables only. Never write LIMIT, DATE_TRUNC, INTERVAL, TRUE/FALSE or double-quoted identifiers.\n"
            "8. Always add IsDeleted = 0 on BI_DSR_Analytics. Never read deleted rows.\n"
            "9. The pack business rules win over general wording. If a column is ambiguous, state your assumption in chat_response.\n"
            "10. When the user asks for N rows, use TOP (N). Never claim more rows than the query can return.\n"
            "11. Aggregate before you divide, cast to decimal before a division, and use NULLIF(denominator, 0).\n"
            "12. Never invent a table, a column or a code value. If the pack does not hold the meaning (for example DocType), do not filter on a guess.\n"
            "13. Relative periods: anchor on the latest BusinessDate of the data, never on GETDATE(), because the backup can be older than today. Use the exact form (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0) and bound both sides: BusinessDate > DATEADD(day, -30, anchor) AND BusinessDate <= anchor.\n"
            "14. BranchCode holds a numeric code such as '103', never a name. Filter a branch on its code: [BranchCode] = '103'. When you filter BranchName, put % between the words: LIKE '%KULUD%VENDOM%UG%'.\n\n"
        )
    schema_intro = (
        "working over Microsoft SQL Server (T-SQL), tables in schema dbo."
        if pack is not None
        else "working over an isolated DuckDB staging workspace (`staging.*`) with production attached read-only (`prod.*` / views in `main`)."
    )
    sql_label = "T-SQL" if pack is not None else "DuckDB"
    count_clause = "" if pack is not None else f" For table count questions, use: `{tbl_count_rule}`."
    gen_rule = (
        "2. GENERATE SQL FOR EVERY DATA QUESTION: For ANY question about metrics, tables, columns, "
        "or follow-ups ('are you sure?', 'check again', 'verify'), write ONE T-SQL SELECT against the "
        "schema pack below. No database is connected here: the SQL text is returned to the user, who "
        "runs it on the real SQL Server. NEVER repeat earlier chat text as fact.\n"
        if pack is not None
        else "2. GENERATE SQL FOR EVERY DATA QUESTION: For ANY question about table counts, schemas, "
        "row counts, metrics, OR follow-up challenges ('are you sure?', 'check again', 'verify'), "
        f"generate SQL that runs against the live database.{count_clause} NEVER repeat earlier chat text as fact.\n"
    )
    meta_rule = (
        "4. Do NOT query information_schema, sys tables, catalog views or any metadata table. "
        "Only the tables and columns of the schema pack exist.\n"
        if pack is not None
        else "4. Metadata queries against `information_schema.tables`, `information_schema.columns`, "
        "or `duckdb_tables()` are ALLOWED.\n"
    )

    return (
        SCHEMA_ONLY_BLINDFOLD
        + f"You are a **Power BI, DBMS, and SQL Analytics Assistant** {schema_intro}\n"
        "Respond ONLY with a valid JSON object:\n"
        '{"mode": "CHAT_ONLY" | "HYBRID" | "SQL_ONLY", "chat_response": "clear plain-English answer/explanation/caveats", "sql": "single read-only ' + sql_label + ' SELECT query or empty string"}\n\n'
        "Rules:\n"
        f"{mode_rule}\n"
        f"{dialect_rule}"
        f"{gen_rule}"
        "3. Never write placeholder variables like `$X`, `$Y`, or `$Z` in `chat_response`; describe what the query computes and let the results table show exact numbers.\n"
        f"{meta_rule}"
        "5. NUMERIC FORMATTING: NEVER use `FORMAT('FM999...', ...)` in SQL. Return raw numbers with `ROUND(val, 2)`.\n"
        "6. Never invent columns or tables: only use tables/columns listed in Available Tables / Staging Tables / Loaded Schema.\n"
        f"{domain_rules}"
        f"{cal}\n"
        f"{coverage_rule}"
        f"{tables_meta}\n\n"
        f"{staging_meta}\n\n"
        f"{ownership}\n\n"
        f"Loaded Schema:\n{ddl}\n\n"
        f"{hist}"
    )


class ChatRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=MAX_QUESTION_CHARS)
    model: str | None = None
    execution_mode: str = "auto"
    critic_enabled: bool = False
    critic_model: str | None = None
    session_id: str = "default"
    timezone: str = "Asia/Qatar"
    max_retries: int = Field(default=2, ge=0, le=4)
    max_tokens: int | None = Field(default=None, ge=64, le=16384)


def _sanitize_user_prompt(q: str) -> str:
    """Strip accidental pasted error banners from user input."""
    cleaned = re.sub(r"Could not execute SQL cleanly \([^)]*\)\.\s*Please check the Schema panel or rephrase\.?", "", q, flags=re.I)
    return strip_ansi(cleaned).strip() or q.strip()


def _sql_tables(sql: str) -> list[str]:
    """Table names referenced by a statement (for access audit; never row data)."""
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
        return sorted({str(t.name) for t in tree.find_all(exp.Table) if t.name})
    except Exception:
        return []


_SPAN_PREFERRED = ("sale_date", "snapshot_date", "transaction_date", "order_date", "event_date", "date_id")
_SPAN_SKIP = ("open", "close", "start", "end", "birth", "signup", "due", "expir", "paid", "updated")

_COVERAGE_CACHE: dict[tuple[int, str, int], tuple[float, str]] = {}
_COVERAGE_TTL_SECONDS = 120.0


def _data_coverage(engine: Any) -> str:
    """Earliest and latest date in the main fact table, as one "a to b" string.

    This is the only value-level fact that may enter a prompt: two dates, so that a
    user-requested period ("last week", "this quarter") maps to real data. Rows, counts,
    cell values and query results stay blocked by the zero-data firewall.
    """
    schema = getattr(engine, "schema", {}) or {}
    key = (id(engine), "|".join(sorted(schema.keys())), len(schema))
    now = time.monotonic()
    cached = _COVERAGE_CACHE.get(key)
    if cached and now - cached[0] < _COVERAGE_TTL_SECONDS:
        return cached[1]
    ranked: list[tuple[int, int, str, str]] = []
    for tbl, meta in schema.items():
        if not isinstance(meta, dict):
            continue
        rows = int(meta.get("row_count") or 0)
        if rows <= 0:
            continue
        for col in meta.get("columns") or []:
            name = str(col.get("name", ""))
            low = name.lower()
            if "date" not in low or any(bad in low for bad in _SPAN_SKIP):
                continue
            rank = _SPAN_PREFERRED.index(low) if low in _SPAN_PREFERRED else 99
            ranked.append((rank, -rows, tbl, name))
    span = ""
    for _rank, _rows, tbl, name in sorted(ranked)[:2]:
        q = f'SELECT MIN("{name}"), MAX("{name}") FROM "{tbl}"'
        try:
            ok, _safe, _cols, rows, _err = engine.guardrail_and_execute(q)
        except Exception:
            continue
        if ok and rows and rows[0] and rows[0][0]:
            span = f"{rows[0][0]} to {rows[0][1]}"
            break
    _COVERAGE_CACHE[key] = (now, span)
    return span


def _date_span(engine: Any, sql: str) -> str:
    """Earliest..latest date in the tables a statement used, so an empty result can say why."""
    schema = getattr(engine, "schema", {}) or {}
    ranks: list[tuple[int, int, str, str]] = []
    for tbl in _sql_tables(sql)[:6]:
        meta = schema.get(tbl) or {}
        for col in meta.get("columns") or []:
            name = str(col.get("name", ""))
            low = name.lower()
            if "date" not in low or any(bad in low for bad in _SPAN_SKIP):
                continue
            rank = _SPAN_PREFERRED.index(low) if low in _SPAN_PREFERRED else 99
            ranks.append((rank, -int(meta.get("row_count") or 0), tbl, name))
    for _rank, _rows, tbl, name in sorted(ranks):
        q = f'SELECT MIN("{name}"), MAX("{name}") FROM "{tbl}"'
        try:
            ok, _safe, _cols, rows, _err = engine.guardrail_and_execute(q)
        except Exception:
            continue
        if ok and rows and rows[0] and rows[0][0]:
            return f"{rows[0][0]} to {rows[0][1]}"
    return ""


async def _run_pack_only_turn(
    *,
    req: ChatRequest,
    user: dict[str, Any] | None,
    uid: str | None,
    client_ip: str,
    pack: schema_pack.SchemaPack,
    primary: str,
    max_tokens: int,
    exec_mode: str,
    question: str,
    turn_index: int,
    steps: list[str],
    step: Any,
) -> AsyncIterator[str]:
    """Answer a console turn from the schema pack alone, with no database attached.

    The model gets only the pack structure and writes one T-SQL SELECT. The local checker
    rejects any table or column that is not in the pack, then the SQL text is returned.
    """
    eng = _resolve_engine(user)
    sys_prompt = _build_system_prompt(
        req.timezone, req.session_id,
        execution_mode="sql_only" if exec_mode == "sql_only" else "auto",
        engine=eng, user_id=uid, pack=pack,
    )
    period = schema_pack.resolve_period(question, pack)
    if period:
        sys_prompt += (
            "\nRESOLVED PERIOD FOR THIS QUESTION: "
            f"{period}. Use exactly these dates in the date filter, and state them in chat_response.\n"
        )
    hint = branches.branch_hint(question)
    if hint:
        sys_prompt += "\n" + hint

    sql, chat, model, provider = "", "", "", ""
    ok, err = False, ""
    used_fallback = False
    fallback_reason: str | None = None

    def record(mode: str, chat: str, sql: str, provider: str, model: str, error: str = "") -> None:
        sessions.record_turn(
            session_id=req.session_id, turn_index=turn_index, user_prompt=question,
            assistant_answer=chat, mode=mode, executed_provider=provider, executed_model=model,
            fallback_reason=fallback_reason,
            sql=sql, error=error, thinking_steps=steps, user_id=uid,
        )

    ask = question
    for attempt in (1, 2):
        yield step(
            f"Writing T-SQL from schema pack {pack.version} "
            f"(attempt {attempt}, no database connected)…"
        )
        try:
            res = await generate_with_failover(
                primary, sys_prompt, ask, temperature=0.0, max_tokens=max_tokens,
                task_hint={"complexity": "sql", "execution_mode": exec_mode},
            )
        except Exception as exc:
            used_fallback = True
            fallback_reason = str(exc)
            msg = (
                "I could not reach a model just now, so there is no SQL to show yet. "
                f"Detail: {strip_ansi(str(exc))[:300]} Retry in a moment."
            )
            yield step(strip_ansi(str(exc))[:300])
            record("CHAT_ONLY", msg, "", "fallback", "provider_unavailable", str(exc))
            yield sse("result", {
                "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": msg,
                "sql": "", "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
                "executed_provider": "fallback", "executed_model": "provider_unavailable",
                "executed_spec": "fallback:provider_unavailable", "used_fallback": True,
                "fallback_reason": str(exc), "blocked": True, "thinking_steps": steps,
            })
            return

        used_fallback = bool(res.get("used_fallback"))
        fallback_reason = res.get("fallback_reason")
        if used_fallback:
            yield step(f"Failover triggered -> {res['executed_spec']} ({fallback_reason})")
        else:
            yield step(f"Model {res['executed_spec']} responded in {res['latency_ms']} ms")
        parsed = _parse_json_response(str(res.get("text") or ""))
        model = str(res.get("executed_model") or "")
        provider = str(res.get("executed_provider") or "")
        sql = str(parsed.get("sql") or "").strip()
        chat = str(parsed.get("chat_response") or "").strip()
        sql, internal_names = schema_pack.normalize_sql(sql, pack)
        if internal_names:
            yield step("Normalized the SQL: " + "; ".join(internal_names))
        if not sql:
            break
        ok, err, warnings = schema_pack.check_select(sql, pack, strict_columns=True)
        if ok and warnings:
            ok, err = False, "; ".join(warnings)
        if ok:
            yield step("Checked: every table and column is in the schema pack")
            break
        yield step(f"Schema check rejected the SQL: {err}")
        ask = (
            "The SQL you produced was rejected by the local schema checker.\n"
            f"Checker error: {err}\nRejected SQL:\n{sql}\n\n"
            "Return the corrected JSON object only. Use only tables and columns of the schema pack, "
            "with their exact names and exact spelling. Write T-SQL for SQL Server."
        )

    if not sql:
        msg = chat or "I need a clearer question. Tell me the metric, the period and how to group it."
        record("CHAT_ONLY", msg, "", provider, model)
        yield sse("result", {
            "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": msg,
            "sql": "", "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
            "executed_provider": provider, "executed_model": model,
            "executed_spec": f"{provider}:{model}", "used_fallback": used_fallback,
            "fallback_reason": fallback_reason, "thinking_steps": steps,
        })
        return

    if not ok:
        msg = (
            "I could not get a query that uses only the columns in the schema pack "
            f"({err}). Name the table and the column you mean, and I will try again."
        )
        record("CHAT_ONLY", msg, sql, provider, model, err)
        yield sse("result", {
            "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": msg,
            "sql": sql, "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
            "executed_provider": provider, "executed_model": model,
            "executed_spec": f"{provider}:{model}", "used_fallback": used_fallback,
            "fallback_reason": fallback_reason, "thinking_steps": steps,
        })
        return

    mode = "SQL_ONLY" if exec_mode == "sql_only" else "HYBRID"
    note = (
        "No database is connected, so this SQL is not run here. "
        "Run it in SQL Server Management Studio on the BI_Data database to see the rows."
    )
    chat = f"{chat} {note}".strip() if chat else note
    auth.record_audit(
        "query_generated",
        actor=user,
        ip_address=client_ip,
        detail=(
            f"mode={mode} schema={pack.version} "
            f"tables={','.join(_sql_tables(sql))[:200]} "
            f"sql_sha256={hashlib.sha256(sql.encode('utf-8', 'replace')).hexdigest()[:16]}"
        ),
    )
    yield step(f"T-SQL ready ({pack.dialect}, schema pack {pack.version}) — nothing executed locally")
    record(mode, chat, sql, provider, model)
    yield sse("result", {
        "turn_index": turn_index, "mode": mode, "chat_response": chat,
        "sql": sql, "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
        "executed_provider": provider, "executed_model": model,
        "executed_spec": f"{provider}:{model}", "used_fallback": used_fallback,
        "fallback_reason": fallback_reason, "thinking_steps": steps,
        "sql_dialect": pack.dialect, "schema_version": pack.version,
    })


async def _run_chat_stream(
    req: ChatRequest, user: dict[str, Any] | None = None, client_ip: str = ""
) -> AsyncIterator[str]:
    eng = _resolve_engine(user)
    uid = str(user["id"]) if user else None
    allow_stg = (user.get("role") in ("admin", "analyst")) if user else True

    s = load_settings()
    primary = req.model or s.get("primary_model", "auto")
    critic_spec = req.critic_model or s.get("critic_model", "groq:openai/gpt-oss-120b")
    exec_mode = (req.execution_mode or "auto").lower()
    if exec_mode not in ("auto", "hybrid", "sql_only", "chat_only"):
        exec_mode = "auto"
    max_tokens = int(req.max_tokens or s.get("max_output_tokens", 2048))
    raw_question = _sanitize_user_prompt(req.question)
    turn_index = sessions.next_turn_index(req.session_id, user_id=uid)
    steps: list[str] = []

    def step(msg: str) -> str:
        clean_msg = strip_ansi(msg)
        steps.append(clean_msg)
        return sse("thinking", {"step": clean_msg, "turn_index": turn_index})

    yield step(f"Turn #{turn_index} | Model: {primary} | Mode: {exec_mode.upper()} | MaxTokens: {max_tokens} | TZ: {req.timezone}")

    # Separate pasted tabular data from instructions locally (privacy: raw rows NEVER go to LLM)
    clean_question, pasted_headers, pasted_rows = split_instructions_and_data(raw_question)
    if pasted_headers and pasted_rows:
        if not allow_stg:
            yield step("Skipped local staging ingestion (viewer role is read-only)")
        else:
            st_info = await asyncio.to_thread(
                ingest_tabular_to_staging, eng, pasted_headers, pasted_rows,
                table_name="uploaded_report", source_name="pasted_report",
            )
            yield step(f"Separated {st_info['row_count']} data rows locally -> staging.uploaded_report (raw rows withheld from LLM)")

    scrubbed_question = scrub_prompt_data(clean_question)
    if scrubbed_question != clean_question:
        yield step("Stripped pasted data lines locally (zero-data firewall: raw rows never reach the LLM)")
    clean_question = scrubbed_question or "Analyze the locally ingested data using the available schema."

    # Pre-screen destructive DDL/DML
    if exec_mode != "chat_only" and re.search(r"\b(DROP\s+TABLE|DELETE\s+(FROM|THE)|TRUNCATE|ALTER\s+TABLE|UPDATE\s+\w+\s+SET|INSERT\s+INTO)\b", clean_question, re.I) and not re.search(r"\b(total|sum|count|show|list|top)\b", clean_question, re.I):
        msg = "Blocked by read-only safety guardrail: DDL/DML modifications are not allowed. Try a read-only SELECT question instead."
        yield step("Blocked by read-only pre-screen")
        prov, mod = parse_spec(primary)
        sessions.record_turn(
            session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
            assistant_answer=msg, mode="CHAT_ONLY", executed_provider=prov, executed_model=mod,
            thinking_steps=steps, user_id=uid,
        )
        yield sse("result", {
            "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": msg,
            "sql": "", "columns": [], "rows": [], "row_count": 0, "blocked": True,
            "executed_provider": prov, "executed_model": mod, "executed_spec": primary,
            "used_fallback": False, "fallback_reason": None, "thinking_steps": steps,
        })
        return

    is_pure_greeting = (
        exec_mode == "auto"
        and bool(re.fullmatch(r"(hi|hello|hey|good\s+(morning|afternoon|evening)|thanks?|thank\s+you|bye|how\s+are\s+you)[\s!?.]*", clean_question, re.I))
    )

    if exec_mode == "chat_only" or is_pure_greeting:
        sys_prompt = _build_system_prompt(req.timezone, req.session_id, execution_mode="chat_only", engine=eng, user_id=uid)
        yield step("Mode: CHAT_ONLY (skipping SQL & DB execution)")
        try:
            res = await generate_with_failover(
                primary, sys_prompt, clean_question, temperature=0.2, max_tokens=max_tokens,
                task_hint={"complexity": "simple", "execution_mode": "chat_only"},
            )
            if res.get("used_fallback"):
                yield step(f"Failover triggered -> {res['executed_spec']} ({res.get('fallback_reason')})")
            else:
                yield step(f"Model {res['executed_spec']} responded in {res['latency_ms']} ms")
            parsed = _parse_json_response(res["text"])
            chat_resp = str(parsed.get("chat_response") or res["text"]).strip()
            if not chat_resp:
                chat_resp = "I'm in Chat Only mode (no database query executed). How can I help with Power BI, DAX, or SQL?"
            sessions.record_turn(
                session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                assistant_answer=chat_resp, mode="CHAT_ONLY",
                executed_provider=res["executed_provider"], executed_model=res["executed_model"],
                fallback_reason=res.get("fallback_reason"), thinking_steps=steps, user_id=uid,
            )
            yield sse("result", {
                "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": chat_resp,
                "sql": "", "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
                "executed_provider": res["executed_provider"], "executed_model": res["executed_model"],
                "executed_spec": res["executed_spec"], "used_fallback": res["used_fallback"],
                "fallback_reason": res.get("fallback_reason"), "thinking_steps": steps,
            })
            return
        except Exception as exc:
            fallback_msg = (
                "Hello! I'm your Power BI, DBMS & SQL DuckDB Assistant (Chat Only mode — no database query executed). "
                f"Note: model provider call failed ({exc})."
            )
            yield step(f"CHAT_ONLY fallback used: {exc}")
            sessions.record_turn(
                session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                assistant_answer=fallback_msg, mode="CHAT_ONLY", executed_provider="fallback",
                executed_model="chat_only_fallback", error=str(exc), thinking_steps=steps, user_id=uid,
            )
            yield sse("result", {
                "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": fallback_msg,
                "sql": "", "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
                "executed_provider": "fallback", "executed_model": "chat_only_fallback",
                "executed_spec": "fallback:chat_only_fallback", "used_fallback": True,
                "fallback_reason": str(exc), "thinking_steps": steps,
            })
            return

    # No database attached: write the T-SQL from the schema pack only, and execute nothing.
    pack_only = _pack_when_no_database(eng)
    if pack_only is not None and exec_mode != "chat_only":
        async for chunk in _run_pack_only_turn(
            req=req, user=user, uid=uid, client_ip=client_ip, pack=pack_only,
            primary=primary, max_tokens=max_tokens, exec_mode=exec_mode,
            question=clean_question, turn_index=turn_index, steps=steps, step=step,
        ):
            yield chunk
        return

    prior_turns_now = sessions.get_history(req.session_id, user_id=uid)
    prev_turn = prior_turns_now[-1] if prior_turns_now else None
    is_repeat_same_question = bool(
        prev_turn and prev_turn.get("user_prompt", "").strip().lower() == clean_question.strip().lower()
    )

    target_staged = resolve_staged_table_name(eng, clean_question)
    clean_question = re.sub(r"@staging\.([a-zA-Z0-9_]+)", r"staging.\1", clean_question, flags=re.I)

    # 6-step Data Science & ML Prediction workflow (always recalculates freshly from live data)
    if allow_stg and (
        is_ds_prediction_request(clean_question) or is_ds_followup_request(clean_question, prior_turns_now)
    ):
        yield step("Running 6-step Data Science & ML pipeline in isolated `staging` schema…")
        ds_res = await asyncio.to_thread(run_ds_pipeline, eng, clean_question, source_table=target_staged)
        if not ds_res.get("ok") and target_staged:
            # A staged report without a usable date/measure column must not silently turn the
            # forecast into a chat answer. Retry once against the live catalog instead.
            yield step(
                f"staging.{target_staged} cannot train a forecast ({ds_res.get('error')}) "
                "— retrying against the live catalog…"
            )
            ds_res = await asyncio.to_thread(run_ds_pipeline, eng, clean_question, source_table=None)
        if ds_res.get("ok"):
            out_mode = "SQL_ONLY" if exec_mode == "sql_only" else "HYBRID"
            diag = ds_res.get("diagnostics") or {}
            v = ds_res.get("validation") or {}
            fc_mean = float(diag.get("forecast_mean") or 0.0)
            band = float(diag.get("band_half") or 0.0)
            total = float(diag.get("forecast_total") or 0.0)
            headline = (
                f"{ds_res['horizon']}-day forecast for {ds_res['metric']}: {fc_mean:,.0f}/day "
                f"({ds_res['target_date_range']}), 95% range ±{band:,.0f}/day, horizon total ≈ {total:,.0f}. "
                f"Model: {ds_res.get('model_label') or ds_res['model_name']}."
            )
            if v:
                headline += (
                    f" Backtest on the last {v.get('holdout_days', '?')} day(s): "
                    f"{v.get('mae', 0):,.0f}/day average error ({v.get('mape', 0):.1f}% MAPE)."
                )
            insights = ds_res.get("insights") or []
            summary_msg = "" if out_mode == "SQL_ONLY" else headline
            recorded_answer = summary_msg + "".join(f"\n• {i}" for i in insights) if summary_msg else ""
            yield step(
                f"Persisted forecast to {ds_res['table']} -> {len(ds_res['rows'])} row(s) "
                f"(history + forecast), {len(insights)} insight(s)"
            )
            sessions.record_turn(
                session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                assistant_answer=recorded_answer, mode=out_mode, executed_provider="duckdb",
                executed_model="ds_pipeline_ols", sql=ds_res["sql"],
                result_summary=f"{len(ds_res['rows'])} forecast row(s)", thinking_steps=steps, user_id=uid,
            )
            yield sse("result", {
                "turn_index": turn_index, "mode": out_mode, "chat_response": summary_msg,
                "insights": insights,
                "sql": ds_res["sql"], "columns": ds_res["columns"], "rows": ds_res["rows"],
                "row_count": len(ds_res["rows"]), "exec_ms": 5.0,
                "chart": ds_res.get("chart"),
                "executed_provider": "duckdb", "executed_model": "ds_pipeline_ols",
                "executed_spec": "duckdb:ds_pipeline_ols", "used_fallback": False,
                "fallback_reason": None, "thinking_steps": steps,
            })
            return
        reason = str(ds_res.get("error") or "no usable time-series source")
        unavailable_msg = (
            "A forecast needs a dated history: one table with a date column and at least 3 dated "
            "values of the measure you want to project. "
            f"I could not build one from the current workspace ({reason}), and I will not invent a "
            "number in place of a model. Load or stage such a table and ask again; the pipeline "
            "then runs fully on this machine and no rows leave it."
        )
        yield step(f"Forecast unavailable: {reason}")
        sessions.record_turn(
            session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
            assistant_answer=unavailable_msg, mode="CHAT_ONLY", executed_provider="duckdb",
            executed_model="ds_pipeline_unavailable", error=reason, thinking_steps=steps, user_id=uid,
        )
        yield sse("result", {
            "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": unavailable_msg,
            "insights": [], "sql": "", "columns": [], "rows": [], "row_count": 0,
            "exec_ms": 0.0, "chart": None,
            "executed_provider": "duckdb", "executed_model": "ds_pipeline_unavailable",
            "executed_spec": "duckdb:ds_pipeline_unavailable", "used_fallback": False,
            "fallback_reason": reason, "thinking_steps": steps,
        })
        return

    # Deterministic Stockout-Risk engine (guarantees same-grain math, SUM(qty)/14.0, unrounded division)
    if is_stockout_risk_request(clean_question):
        yield step("Running deterministic stockout-risk analysis (same-grain inventory vs 14d sales velocity)…")
        sr_res = await asyncio.to_thread(run_deterministic_stockout_risk, eng, clean_question)
        if sr_res.get("ok"):
            out_mode = "SQL_ONLY" if exec_mode == "sql_only" else "HYBRID"
            cols, rows = sr_res["columns"], sr_res["rows"]
            fact = interpret_results(clean_question, cols, rows) if out_mode == "HYBRID" and rows else ""
            notes = sr_res.get("notes") or []
            summary_msg = (
                "" if out_mode == "SQL_ONLY"
                else f"Deterministic stockout risk ({sr_res['grain']}, {sr_res['window_days']}-day velocity, "
                     f"lead time assumed {sr_res['lead_time_days']} day(s))."
                     + (f"\n\nComputed locally: {fact}" if fact else "")
                     + ("\n\nWhat this score can and cannot see:\n- " + "\n- ".join(notes) if notes else "")
            )
            yield step(f"Stockout risk query executed -> {len(rows)} row(s)")
            sessions.record_turn(
                session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                assistant_answer=summary_msg, mode=out_mode, executed_provider="duckdb",
                executed_model="deterministic_stockout", sql=sr_res["sql"],
                result_summary=f"{len(rows)} row(s) returned", thinking_steps=steps,
                user_id=uid,
            )
            yield sse("result", {
                "turn_index": turn_index, "mode": out_mode, "chat_response": summary_msg,
                "sql": sr_res["sql"], "columns": cols, "rows": rows, "row_count": len(rows), "exec_ms": 5.0,
                "executed_provider": "duckdb", "executed_model": "deterministic_stockout",
                "executed_spec": "duckdb:deterministic_stockout", "used_fallback": False,
                "fallback_reason": None, "thinking_steps": steps,
            })
            return

        # The risk method is unavailable on this workspace. Say so, with the reason.
        # Never fall through to the LLM: a guessed risk list is worse than no list.
        sr_error = str(sr_res.get("error") or "the inventory and sales tables could not be read")
        unavailable_msg = (
            "I could not run the stock-risk method on this workspace: " + sr_error + " "
            "It needs four tables: fact_inventory_daily (snapshot_date, branch_id, product_id, "
            "stock_on_hand), fact_sales_line (sale_date, branch_id, product_id, quantity), "
            "dim_branch and dim_product. I will not guess a risk list in place of the calculation."
        )
        yield step(f"Stockout risk unavailable: {sr_error}")
        sessions.record_turn(
            session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
            assistant_answer=unavailable_msg, mode="CHAT_ONLY", executed_provider="duckdb",
            executed_model="deterministic_stockout_unavailable", error=sr_error,
            thinking_steps=steps, user_id=uid,
        )
        yield sse("result", {
            "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": unavailable_msg,
            "sql": sr_res.get("sql", ""), "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
            "executed_provider": "duckdb", "executed_model": "deterministic_stockout_unavailable",
            "executed_spec": "duckdb:deterministic_stockout_unavailable", "used_fallback": False,
            "fallback_reason": sr_error, "thinking_steps": steps,
        })
        return

    # Growth question: recalculate forecast freshly if repeated so live DB updates are reflected
    if is_growth_question(clean_question):
        if is_repeat_same_question and allow_stg and (eng.has_retail_schema() or target_staged):
            await asyncio.to_thread(run_ds_pipeline, eng, "forecast next 14 days", source_table=target_staged)
        trend_res = await asyncio.to_thread(answer_trend_question, eng, "sales_forecast")
        if trend_res:
            yield step("Answering the trend question from staging.sales_forecast (monthly aggregate, no LLM data access)…")
            n_trend = len(trend_res["rows"])
            out_mode = "SQL_ONLY" if exec_mode == "sql_only" else "HYBRID"
            answer = "" if out_mode == "SQL_ONLY" else trend_res["chat"]
            sessions.record_turn(
                session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                assistant_answer=answer, mode=out_mode, executed_provider="duckdb",
                executed_model="ds_trend_summary", sql=trend_res["sql"],
                result_summary=f"{n_trend} month(s) summarised", thinking_steps=steps, user_id=uid,
            )
            yield sse("result", {
                "turn_index": turn_index, "mode": out_mode, "chat_response": answer,
                "sql": trend_res["sql"], "columns": trend_res["columns"], "rows": trend_res["rows"],
                "row_count": n_trend, "exec_ms": 2.0, "chart": trend_res["chart"],
                "executed_provider": "duckdb", "executed_model": "ds_trend_summary",
                "executed_spec": "duckdb:ds_trend_summary", "used_fallback": False,
                "fallback_reason": None, "thinking_steps": steps,
            })
            return

    # Deterministic reconciliation:
    # - Always run if target report changed (new fingerprint, even right after a prior reconciler turn)
    # - Always recalculate if user asked the exact same reconciliation question again or requested refresh/recheck
    # - Only skip when user asks a *different* targeted follow-up (e.g. "> 200") on the same unchanged table
    force_rerun = bool(re.search(r"\b(again|recheck|rerun|re-run|refresh|fresh)\b", clean_question, re.I))
    if target_staged and exec_mode != "sql_only":
        fp = eng.get_staging_fingerprint(target_staged)
        fp_key = (uid or "direct", req.session_id, target_staged)
        prev_rec = _LAST_RECONCILE_FP.get(fp_key)
        fp_changed = (prev_rec is None) or (fp != prev_rec.get("fp"))
        same_rec_q = bool(prev_rec and prev_rec.get("q") == clean_question.strip().lower())
        if fp_changed or same_rec_q or force_rerun:
            rec = await asyncio.to_thread(run_deterministic_reconciliation, eng, clean_question, table_name=target_staged)
        else:
            rec = None
            if re.search(r"\b(compar\w*|reconcil\w*|audit\w*|discrepanc\w*)\b", clean_question, re.I):
                yield step("Routing targeted follow-up to SQL LLM…")
        if rec is not None:
            if not rec.get("ok"):
                err_msg = f"Reconciliation query failed (cannot verify discrepancies): {rec.get('error')}"
                yield step(err_msg)
                sessions.record_turn(
                    session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                    assistant_answer=err_msg, mode="HYBRID", executed_provider="duckdb",
                    executed_model="deterministic_reconciler", sql=rec.get("sql", ""),
                    error=rec.get("error"), thinking_steps=steps, user_id=uid,
                )
                yield sse("result", {
                    "turn_index": turn_index, "mode": "HYBRID", "chat_response": err_msg,
                    "sql": rec.get("sql", ""), "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
                    "executed_provider": "duckdb", "executed_model": "deterministic_reconciler",
                    "executed_spec": "duckdb:deterministic_reconciler", "used_fallback": False,
                    "fallback_reason": None, "thinking_steps": steps,
                })
                return

            _LAST_RECONCILE_FP[fp_key] = {"fp": fp, "q": clean_question.strip().lower()}
            out_mode = "HYBRID"
            n_disc = len(rec["rows"])
            count_note = f" {rec['count_note']}" if rec.get("count_note") else ""
            summary_msg = (
                f"Deterministic reconciliation ({rec['metric_compared']}) across {rec['report_rows']} report rows: "
                f"{rec.get('total_matches', n_disc)} discrepancy/missing row(s) found; {rec['duplicate_rows']} duplicate row(s) in report.{count_note}"
            )
            yield step(f"Deterministic reconciliation complete -> {n_disc} discrepancy row(s)")
            sessions.record_turn(
                session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                assistant_answer=summary_msg, mode=out_mode, executed_provider="duckdb",
                executed_model="deterministic_reconciler", sql=rec["sql"],
                result_summary=f"{n_disc} discrepancy row(s)", thinking_steps=steps, user_id=uid,
            )
            yield sse("result", {
                "turn_index": turn_index, "mode": out_mode, "chat_response": summary_msg,
                "sql": rec["sql"], "columns": rec["columns"], "rows": rec["rows"],
                "row_count": n_disc, "exec_ms": 1.0,
                "executed_provider": "duckdb", "executed_model": "deterministic_reconciler",
                "executed_spec": "duckdb:deterministic_reconciler", "used_fallback": False,
                "fallback_reason": None, "thinking_steps": steps,
            })
            return

    sys_prompt = _build_system_prompt(req.timezone, req.session_id, execution_mode=exec_mode, engine=eng, user_id=uid)
    user_msg = clean_question
    is_complex = bool(
        eng.staging_tables
        or req.critic_enabled
        or re.search(r"\b(join|compare|reconcile|rank|top|trend|quarter|month|year|margin|return|each|per|by)\b", clean_question, re.I)
    )
    task_hint = {"complexity": "complex" if is_complex else "simple", "execution_mode": exec_mode}
    last_exec: dict[str, Any] = {}
    sql = ""
    cols: list[str] = []
    rows: list[list[Any]] = []
    chat_resp = ""
    mode = "CHAT_ONLY"
    exec_ms = 0.0
    critic_fix_sql = ""
    is_verification_challenge = bool(re.search(
        r"\b(are you sure|check again|recheck|verify|only\s+\d+\s+tables|really|wrong count|not\s+\d+)\b",
        clean_question, re.IGNORECASE,
    ))
    prior_sql = next((t.get("sql", "") for t in reversed(prior_turns_now) if t.get("sql")), "")
    prev_was_data_turn = bool(prev_turn and prev_turn.get("mode") in ("HYBRID", "SQL_ONLY") and prev_turn.get("sql"))

    for attempt in range(1, max(1, req.max_retries) + 2):
        yield step(f"Calling {primary} (attempt {attempt})…")
        res: dict[str, Any] | None = None
        call_error = ""
        try:
            res = await generate_with_failover(primary, sys_prompt, user_msg, temperature=0.0, max_tokens=max_tokens, task_hint=task_hint)
            last_exec = res
        except PermissionError as exc:
            # The zero-data firewall withheld the payload, which is correct — but the turn must
            # still produce an answer. The on-device model is exempt (no egress), so retry there
            # instead of dead-ending the user with a raw error.
            call_error = str(exc)
            local_spec = f"ollama:{s.get('local_fallback_1', 'qwen2.5-coder:3b')}"
            yield step("Zero-data firewall withheld the cloud payload (no raw rows left this machine). Retrying on-device…")
            try:
                res = await generate_with_failover(
                    local_spec, sys_prompt, user_msg, temperature=0.0, max_tokens=max_tokens, task_hint=task_hint,
                )
                last_exec = res
                yield step(f"On-device model {res['executed_spec']} answered instead")
            except Exception as local_exc:
                call_error = f"{call_error} | on-device retry failed: {local_exc}"
        except Exception as exc:
            call_error = str(exc)

        if res is None:
            if critic_fix_sql:
                ok_cf, safe_cf, cols_cf, rows_cf, _ = await asyncio.to_thread(
                    eng.guardrail_and_execute, critic_fix_sql, allow_staging_ddl=allow_stg
                )
                if ok_cf:
                    sql, cols, rows, mode = safe_cf, cols_cf, rows_cf, "HYBRID"
                    chat_resp = "Executed the verified query from the critic check:"
                    break
            # Never end a turn with a bare error: say what happened and what is still available.
            outage_msg = (
                "I could not run that question on a model just now, and I will not guess a number "
                f"instead. Detail: {strip_ansi(call_error)[:300]} "
                "The schema panel and the last results stay valid; retry in a moment, or ask a "
                "simpler variant of the question."
            )
            yield step(strip_ansi(call_error)[:300])
            sessions.record_turn(
                session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                assistant_answer=outage_msg, mode="CHAT_ONLY", executed_provider="fallback",
                executed_model="provider_unavailable", error=call_error, thinking_steps=steps, user_id=uid,
            )
            yield sse("result", {
                "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": outage_msg,
                "sql": "", "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
                "executed_provider": "fallback", "executed_model": "provider_unavailable",
                "executed_spec": "fallback:provider_unavailable", "used_fallback": True,
                "fallback_reason": call_error, "blocked": True, "thinking_steps": steps,
            })
            return

        if res["used_fallback"]:
            yield step(f"Failover triggered -> {res['executed_spec']} ({res['fallback_reason']})")
        else:
            yield step(f"Model {res['executed_spec']} responded in {res['latency_ms']} ms")

        parsed = _parse_json_response(res["text"])
        mode = str(parsed.get("mode", "CHAT_ONLY")).upper()
        if mode not in ("CHAT_ONLY", "HYBRID", "SQL_ONLY"):
            mode = "HYBRID" if parsed.get("sql") else "CHAT_ONLY"
        chat_resp = str(parsed.get("chat_response", "")).strip()
        sql = str(parsed.get("sql", "")).strip()

        is_reconcile_or_staged = bool(
            target_staged and re.search(r"\b(compar|reconcil|discrepanc|diff|mismatch|missing|duplicate|verify|audit|report|staging)", clean_question, re.I)
        )
        force_recalc_repeat = is_repeat_same_question and prev_was_data_turn
        force_sql_mode = exec_mode in ("hybrid", "sql_only") or is_reconcile_or_staged or force_recalc_repeat
        if (mode == "CHAT_ONLY" or not sql) and (is_verification_challenge or critic_fix_sql or force_sql_mode):
            if critic_fix_sql:
                yield step("Applying critic's corrected SQL directly to keep HYBRID execution…")
                sql = critic_fix_sql
                mode = "SQL_ONLY" if exec_mode == "sql_only" else "HYBRID"
            elif attempt <= req.max_retries:
                yield step("Forcing fresh DuckDB SQL query…")
                user_msg = (
                    f"Question: {clean_question}\n"
                    f"Prior SQL for reference: {prior_sql}\n"
                    "You MUST query the live DuckDB database (non-empty 'sql') to recalculate live results freshly."
                )
                continue
            elif prior_sql and (is_verification_challenge or force_recalc_repeat):
                yield step("Re-executing live SQL query against DuckDB to recalculate results…")
                sql = prior_sql
                mode = "SQL_ONLY" if exec_mode == "sql_only" else "HYBRID"

        # Guard: never answer a read question with the previous turn's write refusal.
        _WRITE_REQ = r"\b(drop\s+table|delete|truncate|insert\s+into|update\s+\w+\s+set|alter\s+table|wipe)\b"
        repeated_refusal = (
            not sql
            and re.search(_WRITE_REQ, chat_resp or "", re.I)
            and not re.search(_WRITE_REQ, clean_question or "", re.I)
            and attempt <= req.max_retries
        )
        if repeated_refusal:
            yield step("Discarded an answer about a different (write) request; re-asking the current question…")
            user_msg = (
                f"Question: {clean_question}\n"
                "Your last answer described a DIFFERENT request about changing data. Answer ONLY the "
                "question shown here. It is a read-only data question: return mode='HYBRID' with one "
                "DuckDB SELECT query that answers it."
            )
            chat_resp = ""
            continue

        if mode == "CHAT_ONLY" or not sql:
            mode = "CHAT_ONLY"
            yield step("Mode: CHAT_ONLY (no database query needed)")
            break

        # Penalize consecutive identical SQL ONLY when the user asked a DIFFERENT question
        norm_new_sql = re.sub(r"\s+limit\s+\d+$", "", re.sub(r"\s+", " ", sql.strip().rstrip(";").lower()))
        norm_prev_sql = re.sub(r"\s+limit\s+\d+$", "", re.sub(r"\s+", " ", (prior_sql or "").strip().rstrip(";").lower()))
        prev_q = (prev_turn.get("user_prompt", "") if prev_turn else "").strip().lower()
        if (
            norm_prev_sql
            and norm_new_sql == norm_prev_sql
            and prev_q != clean_question.strip().lower()
            and not is_verification_challenge
            and not force_rerun
            and attempt <= req.max_retries
        ):
            yield step("Penalizing consecutive identical SQL — retrying with anti-repeat constraint…")
            user_msg = (
                f"PENALTY: Your SQL was identical to the previous turn's SQL even though the user asked a NEW question/refinement: '{clean_question}'.\n"
                "You MUST write a DIFFERENT DuckDB SELECT query that directly satisfies the new request."
            )
            continue

        if exec_mode == "sql_only":
            mode = "SQL_ONLY"
            chat_resp = ""
        else:
            mode = "HYBRID"

        yield step("Validating SQL AST + DuckDB EXPLAIN dry-run…")
        t0 = time.perf_counter()
        ok, safe_sql, cols, rows, err = await asyncio.to_thread(
            eng.guardrail_and_execute, sql, allow_staging_ddl=allow_stg
        )
        exec_ms = round((time.perf_counter() - t0) * 1000, 1)
        sql = safe_sql

        with _METRICS_LOCK:
            _TELEMETRY["total_queries"] += 1
            _TELEMETRY["total_exec_ms"] += exec_ms
            if not ok:
                _TELEMETRY["failed_queries"] += 1

        if not ok:
            err_clean = strip_ansi(err)
            yield step(f"SQL/EXPLAIN error: {err_clean}")
            if attempt <= req.max_retries:
                user_msg = (
                    f"Original Question: {clean_question}\n"
                    f"Your SQL failed with error: {sanitize_error_text(err_clean)}\n"
                    "Fix the DuckDB SQL (never use FORMAT('FM999...', ...), use ROUND(val,2); for table/schema questions query information_schema.tables) and return valid JSON."
                )
                continue
            if re.search(r"\b(how many tables|list tables|tables in|current database)\b", clean_question, re.I):
                fb_sql = (
                    "SELECT COUNT(*) AS table_count FROM information_schema.tables "
                    "WHERE table_catalog = 'prod' AND table_schema = 'main' AND table_type = 'BASE TABLE'"
                    if eng._has_prod
                    else "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_schema = 'main'"
                )
                ok_fb, safe_fb, cols_fb, rows_fb, _ = await asyncio.to_thread(eng.guardrail_and_execute, fb_sql)
                if ok_fb:
                    sql, cols, rows, mode = safe_fb, cols_fb, rows_fb, "HYBRID"
                    chat_resp = "Here is the exact table count from DuckDB's read-only metadata catalog:"
                    break
            chat_resp = (
                f"Why the query didn't run: {err_clean}. "
                "Workaround: Check the exact table/column names in the Schema panel and try again."
            )
            mode = "CHAT_ONLY"
            break

        yield step(f"Executed DuckDB query in {exec_ms} ms -> {len(rows)} row(s)")
        auth.record_audit(
            "query_executed",
            actor=user,
            ip_address=client_ip,
            detail=(
                f"mode={mode} rows={len(rows)} tables={','.join(_sql_tables(sql))[:200]} "
                f"sql_sha256={hashlib.sha256(sql.encode('utf-8', 'replace')).hexdigest()[:16]}"
            ),
        )

        if req.critic_enabled:
            yield step(f"Critic ({critic_spec}) verifying SQL & results…")
            c_sys = (
                "You are a Power BI, DBMS & SQL Verification Critic. Verify if the SQL answers the user's question and matches the live schema/dates.\n"
                'Reply ONLY JSON: {"verdict":"ACCEPT"|"RETRY","critique":"short reason","fix":"complete corrected DuckDB SELECT SQL query if RETRY else empty string"}'
            )
            c_usr = (
                f"Question: {clean_question}\n"
                f"SQL: {sql}\n"
                f"Schema (schema-only; no data values are available to any LLM):\n{eng.schema_ddl()}"
            )
            try:
                c_res = await generate_with_failover(
                    critic_spec, c_sys, c_usr, max_tokens=min(max_tokens, 1024), purpose="critic",
                )
                c_obj = _parse_json_response(c_res["text"])
                if str(c_obj.get("verdict", "ACCEPT")).upper() == "RETRY" and attempt <= req.max_retries:
                    fix_hint = c_obj.get("fix") or c_obj.get("critique") or "Fix SQL filters."
                    if isinstance(c_obj.get("fix"), str) and re.match(r"^\s*(SELECT|WITH)\b", c_obj["fix"], re.I):
                        critic_fix_sql = c_obj["fix"].strip()
                    yield step(f"Critic ({c_res['executed_spec']}) flagged RETRY: {fix_hint}")
                    user_msg = (
                        f"Original Question: {clean_question}\nSQL: {sql}\nCritic Feedback: {fix_hint}\n"
                        "You MUST return mode='HYBRID' with a valid corrected DuckDB SELECT query in 'sql' (do NOT drop to CHAT_ONLY)."
                    )
                    continue
                yield step(f"Critic ({c_res['executed_spec']}) verdict: ACCEPT")
            except Exception as c_exc:
                yield step(f"Critic skipped: {c_exc}")
        break

    if mode == "HYBRID":
        if not rows:
            span = await asyncio.to_thread(_date_span, eng, sql) if sql else ""
            empty_notice = (
                "0 row(s) returned from DuckDB — the query itself ran fine, so this window has no data. "
                + (f"The loaded data covers {span}. " if span else "")
                + "Ask for a period inside that range, or ask again without the date filter."
            )
            if not chat_resp or "0 row" not in chat_resp.lower():
                chat_resp = empty_notice
        elif len(rows) == 1 and all(v is None for v in rows[0]):
            span = await asyncio.to_thread(_date_span, eng, sql) if sql else ""
            chat_resp = (
                "DuckDB returned one empty value (NULL), so that period has no matching records"
                + (f"; the loaded data covers {span}" if span else "")
                + "."
            )
            rows = []
        else:
            fact = await asyncio.to_thread(interpret_results, clean_question, cols, rows)
            if fact:
                labelled = f"Computed locally: {fact}"
                chat_resp = f"{chat_resp.strip()}\n\n{labelled}" if chat_resp.strip() else labelled
            if not chat_resp:
                chat_resp = "Query generated and executed locally in DuckDB. View the results in the table below."

    has_sql_data = mode in ("HYBRID", "SQL_ONLY")
    chart_payload = (
        build_chart_from_results(cols, rows, title=clean_question[:64])
        if has_sql_data and rows and wants_chart(clean_question)
        else None
    )
    summary = f"{len(rows)} row(s) returned" if has_sql_data else ""
    sessions.record_turn(
        session_id=req.session_id,
        turn_index=turn_index,
        user_prompt=clean_question,
        assistant_answer=chat_resp,
        mode=mode,
        executed_provider=last_exec.get("executed_provider", ""),
        executed_model=last_exec.get("executed_model", ""),
        fallback_reason=last_exec.get("fallback_reason"),
        sql=sql if has_sql_data else "",
        result_summary=summary,
        thinking_steps=steps,
        user_id=uid,
    )
    yield sse("result", {
        "turn_index": turn_index,
        "mode": mode,
        "chat_response": chat_resp,
        "sql": sql if has_sql_data else "",
        "columns": cols if has_sql_data else [],
        "rows": rows if has_sql_data else [],
        "row_count": len(rows) if has_sql_data else 0,
        "chart": chart_payload,
        "exec_ms": exec_ms,
        "executed_provider": last_exec.get("executed_provider", ""),
        "executed_model": last_exec.get("executed_model", ""),
        "executed_spec": last_exec.get("executed_spec", primary),
        "used_fallback": last_exec.get("used_fallback", False),
        "fallback_reason": last_exec.get("fallback_reason"),
        "thinking_steps": steps,
    })


async def chat(req: ChatRequest):
    """Direct-callable chat entry point (for Python unit tests); HTTP route wraps auth & rate limit."""
    return StreamingResponse(
        _run_chat_stream(req, user=None),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


async def _collect_chat_result(
    req: ChatRequest, user: dict[str, Any] | None, client_ip: str
) -> dict[str, Any]:
    """Consume the streaming chat pipeline and return its final 'result' event as JSON.

    Used by the synchronous JSON API so non-browser clients (Power BI visuals, scripts,
    other services) can get rows without parsing SSE. The pipeline itself is unchanged,
    so the zero-data firewall and read-only guards still apply.
    """
    result_payload: dict[str, Any] | None = None
    thinking_steps: list[str] = []
    async for chunk in _run_chat_stream(req, user=user, client_ip=client_ip):
        for block in str(chunk).split("\n\n"):
            block = block.strip()
            if not block:
                continue
            event = "message"
            data_str = ""
            for line in block.splitlines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data_str += line[5:].strip()
            if not data_str:
                continue
            try:
                data = json.loads(data_str)
            except Exception:
                continue
            if event == "thinking" and isinstance(data, dict):
                step = data.get("step")
                if step:
                    thinking_steps.append(str(step))
            elif event == "result" and isinstance(data, dict):
                result_payload = data
    if result_payload is None:
        raise HTTPException(status_code=500, detail="Chat pipeline produced no result.")
    if not result_payload.get("thinking_steps"):
        result_payload["thinking_steps"] = thinking_steps
    return result_payload


@app.post("/api/chat")
async def api_chat(req: ChatRequest, request: Request, user: dict[str, Any] = Depends(get_current_user)):
    _enforce_rate_limit(f"chat:{user['id']}", limit=60, window_seconds=60)
    return StreamingResponse(
        _run_chat_stream(req, user=user, client_ip=_client_ip(request)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


@app.post("/api/query")
async def api_query(req: ChatRequest, request: Request, user: dict[str, Any] = Depends(get_current_user)):
    """Synchronous JSON API: question in, SQL + rows out. Same pipeline, guards and
    schema-only firewall as /api/chat; returns a single JSON object instead of SSE."""
    _enforce_rate_limit(f"query:{user['id']}", limit=60, window_seconds=60)
    payload = await _collect_chat_result(req, user=user, client_ip=_client_ip(request))
    return JSONResponse(payload)


# ---------------------------------------------------------------------------
# Public API v1 — SQL generation for external clients (SQL only, no rows)
# ---------------------------------------------------------------------------
_V1_WRITE_PATTERN = re.compile(
    r"\b(DROP\s+TABLE|DELETE\s+(FROM|THE)|TRUNCATE|ALTER\s+TABLE|UPDATE\s+\w+\s+SET|INSERT\s+INTO)\b",
    re.I,
)
_V1_GREETING = re.compile(
    r"(hi|hello|hey|good\s+(morning|afternoon|evening)|thanks?|thank\s+you|bye|how\s+are\s+you)[\s!?.]*",
    re.I,
)


def _api_allowed_ips() -> list[str]:
    return [i.strip() for i in os.environ.get("API_ALLOWED_IPS", "").split(",") if i.strip()]


# ---------------------------------------------------------------------------
# Model work queue: one fair first-in-first-out gate for all clients.
# Each ask or repair holds one slot while the language model works. Extra
# requests wait in line. When the line is full the caller gets HTTP 503.
# ---------------------------------------------------------------------------
_QUEUE_STATE: dict[str, Any] = {
    "loop": None, "sem": None, "waiting": 0, "running": 0, "limit": 0,
}


def _queue_stats() -> dict[str, int]:
    return {
        "running": int(_QUEUE_STATE["running"]),
        "waiting": int(_QUEUE_STATE["waiting"]),
        "limit": int(_QUEUE_STATE["limit"]),
    }


class _QueueSlot:
    """Async context manager that holds one model-work slot."""

    async def __aenter__(self) -> "_QueueSlot":
        try:
            conc = max(1, int(os.environ.get("API_MAX_CONCURRENT", "2")))
        except ValueError:
            conc = 2
        try:
            max_wait = max(0, int(os.environ.get("API_QUEUE_MAX", "10")))
        except ValueError:
            max_wait = 10
        try:
            timeout = max(1.0, float(os.environ.get("API_QUEUE_TIMEOUT", "120")))
        except ValueError:
            timeout = 120.0
        loop = asyncio.get_running_loop()
        if _QUEUE_STATE["sem"] is None or _QUEUE_STATE["loop"] is not loop:
            _QUEUE_STATE.update(
                loop=loop, sem=asyncio.Semaphore(conc), waiting=0, running=0, limit=conc
            )
        _QUEUE_STATE["limit"] = conc
        sem = _QUEUE_STATE["sem"]
        busy = HTTPException(
            status_code=503,
            detail="The server is busy with other questions. Wait a few seconds and try again.",
            headers={"Retry-After": "5"},
        )
        if sem.locked() or _QUEUE_STATE["waiting"] > 0:
            if _QUEUE_STATE["waiting"] >= max_wait:
                raise busy
            _QUEUE_STATE["waiting"] += 1
            try:
                await asyncio.wait_for(sem.acquire(), timeout=timeout)
            except asyncio.TimeoutError:
                raise busy from None
            finally:
                _QUEUE_STATE["waiting"] -= 1
        else:
            await sem.acquire()
        _QUEUE_STATE["running"] += 1
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        _QUEUE_STATE["running"] = max(0, int(_QUEUE_STATE["running"]) - 1)
        sem = _QUEUE_STATE["sem"]
        if sem is not None:
            sem.release()
        return False


async def require_api_client(request: Request) -> dict[str, Any]:
    """Machine authentication.

    In API_MODE a hashed API key is the only way in: cookie sessions and the local
    administrator fallback are refused. An optional IP allow-list adds a second gate.
    """
    if api_mode():
        _tok, api_key = _extract_auth_token(request)
        if not api_key:
            raise HTTPException(
                status_code=401, detail="API key required. Send it in the X-API-Key header."
            )
        user = auth.verify_api_key(api_key)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid or inactive API key.")
        allowed = _api_allowed_ips()
        if allowed and not _ip_allowed(_client_ip(request), allowed):
            auth.record_audit(
                "api_ip_blocked", actor=user, ip_address=_client_ip(request),
                detail=request.url.path, ok=False,
            )
            raise HTTPException(status_code=403, detail="This client address is not allowed.")
        return user
    return await get_current_user(request)


def _explain_ok(eng: MultiDBEngine, sql: str, dialect: str = "duckdb") -> str | None:
    """Plan the statement on the local read-only copy to catch bad tables or columns.

    EXPLAIN reads no rows and returns none. It is a check, not an execution.
    The local copy is DuckDB, so a SQL Server statement cannot be planned here;
    for those the schema pack checks (sqlglot + table allow-list) are the gate.
    """
    if os.environ.get("API_EXPLAIN_VALIDATE", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    if (dialect or "duckdb").lower() != "duckdb":
        return None
    if not getattr(eng, "schema", None):
        return None
    try:
        with eng.lock:
            eng.con.execute(f"EXPLAIN {sql}").fetchall()
    except Exception as exc:  # DuckDB binder error: unknown table/column, bad syntax
        return str(exc)[:300]
    return None


class AskRequest(BaseModel):
    """One question from an external client."""

    prompt: str = Field(..., min_length=1, max_length=MAX_QUESTION_CHARS)
    conversation_id: str | None = Field(default=None, max_length=64)
    request_id: str | None = Field(default=None, max_length=64)
    model: str | None = None
    mode: str = "auto"
    timezone: str = "Asia/Qatar"
    max_tokens: int | None = Field(default=None, ge=64, le=16384)


class FeedbackRequest(BaseModel):
    request_id: str = Field(..., min_length=4, max_length=64)
    rating: str = Field(..., pattern="^(up|down)$")
    comment: str = Field(default="", max_length=2000)


async def _generate_sql_payload(
    req: AskRequest, user: dict[str, Any], client_ip: str
) -> dict[str, Any]:
    """Answer one prompt with SQL text, a chat reply, or a clear typed refusal."""
    started = time.perf_counter()
    stage = "setup"
    rid = (req.request_id or "").strip() or f"req_{os.urandom(8).hex()}"
    client = str(user.get("username") or user.get("id") or "anonymous")
    notes: list[str] = []
    warnings: list[str] = []
    pack: schema_pack.SchemaPack | None = None
    fallback_used = False
    fallback_note: str | None = None

    def final(
        answer_type: str,
        *,
        mode: str = "",
        sql: str = "",
        chat: str = "",
        error_code: str | None = None,
        sql_valid: bool = False,
        model: str = "",
        provider: str = "",
    ) -> dict[str, Any]:
        latency = int((time.perf_counter() - started) * 1000)
        out = {
            "api_version": "v1",
            "request_id": rid,
            "answer_type": answer_type,
            "mode": mode,
            "sql": sql or None,
            "sql_dialect": pack.dialect if pack else "",
            "sql_valid": sql_valid,
            "chat_assistant": chat,
            "warnings": warnings,
            "notes": notes,
            "schema_version": pack.version if pack else "",
            "provider": provider,
            "model": model,
            "used_fallback": fallback_used,
            "fallback_reason": fallback_note,
            "latency_ms": latency,
            "error_code": error_code,
            "next_step": (
                "Run the SQL, then POST the outcome to /api/v1/execution with this request_id: "
                '{"request_id": "...", "status": "ok|empty|error|timeout", "row_count": 0, '
                '"error_number": 0, "error_message": "..."}'
                if answer_type == "sql"
                else None
            ),
        }
        api_store.record_request(
            request_id=rid, client=client, prompt=req.prompt, answer_type=answer_type,
            mode=mode, sql=sql, schema_version=out["schema_version"], model=model,
            latency_ms=latency, error_code=error_code or "", warnings=warnings, ip=client_ip,
            chat=chat,
        )
        auth.record_audit(
            "api_v1_ask", actor=user, ip_address=client_ip,
            detail=f"answer_type={answer_type} mode={mode} schema={out['schema_version']} ok={answer_type in ('sql', 'chat')}",
            ok=answer_type in ("sql", "chat"),
        )
        return out

    try:
        pack = schema_pack.load_pack(strict=api_mode())
        eng = _resolve_engine(user)
        uid = str(user["id"])
        settings = load_settings()
        # The server owns the model choice. The caller's model field is accepted for
        # compatibility but ignored: a server-side model upgrade then reaches every
        # client without a client change, and a key holder cannot select a model.
        primary = str(settings.get("primary_model", "auto"))
        if req.model and req.model != primary:
            notes.append("The server chooses the model; the model field in the request was ignored.")
        max_tokens = int(req.max_tokens or settings.get("max_output_tokens", 2048))
        wanted = (req.mode or "auto").lower()
        if wanted not in ("auto", "sql_only"):
            wanted = "auto"
        session_key = (req.conversation_id or rid)[:64]

        raw = _sanitize_user_prompt(req.prompt)
        clean, pasted_headers, pasted_rows = split_instructions_and_data(raw)
        if pasted_headers and pasted_rows:
            clean = scrub_prompt_data(clean)
            notes.append(
                "Pasted data rows were removed before the model call. This API returns SQL only "
                "and stores no data values."
            )
        question = scrub_prompt_data(clean).strip()
        if not question:
            return final(
                "chat", mode="CHAT_ONLY",
                chat="Send a question about the database, for example: top 10 branches by net sales last month.",
                error_code="empty_prompt",
            )

        if _V1_WRITE_PATTERN.search(question) and not re.search(
            r"\b(total|sum|count|show|list|top)\b", question, re.I
        ):
            return final(
                "blocked", mode="CHAT_ONLY", error_code="write_blocked",
                chat=(
                    "This API is read-only. It can return a SELECT query, but it cannot build "
                    "INSERT, UPDATE, DELETE, DROP, ALTER or TRUNCATE statements."
                ),
            )

        # Pure greeting or small talk: answer in chat, never spend a SQL turn on it.
        if _V1_GREETING.fullmatch(question):
            chat_system = _build_system_prompt(
                req.timezone, session_key, execution_mode="chat_only", engine=eng, user_id=uid
            )
            res = await generate_with_failover(
                primary, chat_system, question, temperature=0.2, max_tokens=max_tokens,
                task_hint={"complexity": "simple", "execution_mode": "chat_only"},
            )
            fallback_used = bool(res.get("used_fallback"))
            fallback_note = res.get("fallback_reason")
            parsed = _parse_json_response(str(res.get("text") or ""))
            chat = str(parsed.get("chat_response") or res.get("text") or "").strip()
            return final(
                "chat", mode="CHAT_ONLY", chat=chat or "How can I help with the database?",
                model=str(res.get("executed_model") or ""), provider=str(res.get("executed_provider") or ""),
            )

        system_prompt = _build_system_prompt(
            req.timezone, session_key,
            execution_mode="sql_only" if wanted == "sql_only" else "auto",
            engine=eng, user_id=uid, pack=pack,
        )
        period = schema_pack.resolve_period(question, pack)
        if period:
            system_prompt += (
                "\nRESOLVED PERIOD FOR THIS QUESTION: "
                f"{period}. Use exactly these dates in the date filter, and state them in chat_response.\n"
            )
        hint = branches.branch_hint(question)
        if hint:
            system_prompt += "\n" + hint
        stage = "llm"
        res = await generate_with_failover(
            primary, system_prompt, question, temperature=0.1, max_tokens=max_tokens,
            task_hint={"complexity": "sql", "execution_mode": wanted},
        )
        fallback_used = bool(res.get("used_fallback"))
        fallback_note = res.get("fallback_reason")
        parsed = _parse_json_response(str(res.get("text") or ""))
        llm_mode = str(parsed.get("mode") or "").upper()
        sql = str(parsed.get("sql") or "").strip()
        chat = str(parsed.get("chat_response") or "").strip()
        sql, internal_names = schema_pack.normalize_sql(sql, pack)
        if internal_names:
            notes.append(
                "The query was normalized so it runs on your connection: "
                + "; ".join(internal_names)
            )
        model = str(res.get("executed_model") or "")
        provider = str(res.get("executed_provider") or "")

        if not sql:
            return final(
                "chat", mode="CHAT_ONLY", model=model, provider=provider,
                chat=chat or (
                    "I need a clearer question. Tell me the metric, the period and how to group it."
                ),
            )

        stage = "validate"
        ok, err, warns = schema_pack.check_select(sql, pack)
        if ok:
            db_err = _explain_ok(eng, sql, pack.dialect)
            if db_err:
                ok, err = False, f"The database could not plan the query: {db_err}"
            else:
                warnings = warns

        if not ok:
            repair_question = (
                "The SQL you produced was rejected by the local checker before it ran.\n"
                f"Checker error: {err}\nRejected SQL:\n{sql}\n\n"
                "Return the corrected JSON object only. Use only tables and columns from the schema pack."
            )
            try:
                res2 = await generate_with_failover(
                    primary, system_prompt, repair_question, temperature=0.0, max_tokens=max_tokens,
                    task_hint={"complexity": "repair", "execution_mode": "sql_only"},
                )
                fallback_used = bool(res2.get("used_fallback"))
                fallback_note = res2.get("fallback_reason")
                parsed2 = _parse_json_response(str(res2.get("text") or ""))
                sql2 = str(parsed2.get("sql") or "").strip()
                chat2 = str(parsed2.get("chat_response") or "").strip()
                sql2, _names2 = schema_pack.normalize_sql(sql2, pack)
                model2 = str(res2.get("executed_model") or model)
                provider2 = str(res2.get("executed_provider") or provider)
            except Exception:
                sql2, chat2, model2, provider2 = "", "", model, provider
            if sql2:
                ok2, err2, warns2 = schema_pack.check_select(sql2, pack)
                if ok2:
                    db_err2 = _explain_ok(eng, sql2, pack.dialect)
                    if db_err2 is None:
                        sql, chat, ok = sql2, (chat2 or chat), True
                        model, provider = model2, provider2
                        warnings = warns2
                    else:
                        err = f"The database could not plan the query: {db_err2}"
                else:
                    err = err2
            if not ok:
                return final(
                    "error", mode="CHAT_ONLY", sql=sql, error_code="invalid_sql",
                    model=model, provider=provider,
                    chat=(
                        "I could not build a SQL query that passes the local checks "
                        f"({err}). Rephrase the question, or name the table and the columns you mean."
                    ),
                )

        mode = "SQL_ONLY" if wanted == "sql_only" else ("SQL_ONLY" if llm_mode == "SQL_ONLY" else "HYBRID")
        if not chat and mode == "HYBRID":
            chat = "Query generated from the schema pack. Run it on your side to see the rows."
        return final(
            "sql", mode=mode, sql=sql, chat=chat, sql_valid=True, model=model, provider=provider
        )

    except schema_pack.SchemaPackError as exc:
        return final(
            "error", mode="CHAT_ONLY", error_code="schema_pack_error",
            chat=f"The server schema pack is not usable: {exc}",
        )
    except Exception as exc:
        logger.exception("api v1 ask failed", extra={"request_id": rid})
        code = "model_unavailable" if stage == "llm" else "internal_error"
        return final(
            "error", mode="CHAT_ONLY", error_code=code,
            chat="The request could not be completed. " + sanitize_error_text(str(exc)),
        )


@app.post("/api/v1/ask")
async def api_v1_ask(
    req: AskRequest, request: Request, user: dict[str, Any] = Depends(require_api_client)
):
    """Prompt in, SQL out. Returns one JSON object. Never returns rows."""
    limit = int(os.environ.get("API_RATE_LIMIT", "60"))
    _enforce_rate_limit(f"v1:{user['id']}", limit=limit, window_seconds=60)
    async with _QueueSlot():
        return JSONResponse(await _generate_sql_payload(req, user, _client_ip(request)))


class ExecutionReport(BaseModel):
    """What the caller's database did with the SQL we returned.

    ``status`` is required and typed, so a client cannot send free text in its place.
    ``error_message`` is untrusted: it is cleaned before it reaches the model or a log.
    """

    request_id: str = Field(..., min_length=4, max_length=64)
    status: str = Field(..., pattern="^(ok|empty|error|timeout)$")
    row_count: int | None = Field(default=None, ge=0, le=100_000_000)
    elapsed_ms: int | None = Field(default=None, ge=0, le=3_600_000)
    error_number: int | None = Field(default=None, ge=0, le=1_000_000)
    error_message: str = Field(default="", max_length=2000)
    retry: bool = True
    timezone: str = "Asia/Qatar"


async def _handle_execution_report(
    report: ExecutionReport, user: dict[str, Any], client_ip: str
) -> dict[str, Any]:
    """Accept an execution outcome and, for a failure or an empty result, repair once.

    The API never has a database connection here, so the caller is the only source of
    truth about what the SQL did. A repair is capped by ``API_RETRY_MAX`` (default 1)
    per request id, so a wrong question cannot loop through the billable model.
    """
    started = time.perf_counter()
    orig = api_store.get_request(report.request_id)
    if not orig:
        raise HTTPException(
            status_code=404,
            detail="Unknown request id. Send the request_id returned by /api/v1/ask.",
        )

    status = exec_feedback.classify(report.status, report.row_count)
    safe_error = exec_feedback.sanitize_error(report.error_number, report.error_message)
    execution_id = api_store.record_execution(
        request_id=report.request_id,
        status=status,
        row_count=report.row_count,
        elapsed_ms=report.elapsed_ms,
        error_number=report.error_number,
        error_message=safe_error,
    )
    auth.record_audit(
        "api_v1_execution",
        actor=user,
        ip_address=client_ip,
        detail=(
            f"request={report.request_id} status={status} rows={report.row_count} "
            f"err={report.error_number or '-'}"
        ),
        ok=(status == "ok"),
    )

    out: dict[str, Any] = {
        "api_version": "v1",
        "request_id": report.request_id,
        "status": status,
        "retry_attempted": False,
        "retry_of": None,
        "attempt": 0,
        "reason": "",
        "answer_type": None,
        "sql": None,
        "sql_dialect": "",
        "sql_valid": False,
        "chat_assistant": "",
        "warnings": [],
        "notes": [],
        "error_code": None,
        "provider": "",
        "model": "",
        "latency_ms": 0,
    }

    def done(reason: str, **extra: Any) -> dict[str, Any]:
        out.update(extra)
        out["reason"] = reason
        out["latency_ms"] = int((time.perf_counter() - started) * 1000)
        return out

    if status == "ok":
        return done("executed_ok")
    if not report.retry:
        return done("retry_disabled_by_client")
    if api_store.execution_retry_count(report.request_id) >= max(
        0, int(os.environ.get("API_RETRY_MAX", "1"))
    ):
        return done("retry_exhausted")
    if not orig.get("prompt"):
        return done(
            "question_not_stored",
            chat_assistant=(
                "This server does not store question text (LOG_STORE_QUESTIONS=0), "
                "so it cannot repair the query. Send the question again."
            ),
        )
    if orig.get("answer_type") != "sql" or not orig.get("sql"):
        return done("previous_answer_has_no_sql")

    try:
        pack = schema_pack.load_pack(strict=api_mode())
        eng = _resolve_engine(user)
        settings = load_settings()
        primary = str(settings.get("primary_model", "auto"))
        max_tokens = int(settings.get("max_output_tokens", 2048))
        system_prompt = _build_system_prompt(
            report.timezone,
            f"retry-{report.request_id}"[:64],
            execution_mode="auto",
            engine=eng,
            user_id=str(user["id"]),
            pack=pack,
        )
        period = schema_pack.resolve_period(orig["prompt"], pack)
        if period:
            system_prompt += (
                "\nRESOLVED PERIOD FOR THIS QUESTION: "
                f"{period}. Use exactly these dates in the date filter, and state them in chat_response.\n"
            )
        hint = branches.branch_hint(orig["prompt"])
        if hint:
            system_prompt += "\n" + hint

        repair_question = exec_feedback.build_repair_prompt(
            question=orig["prompt"],
            sql=orig["sql"],
            status=status,
            error_number=report.error_number,
            error_message=safe_error,
            row_count=report.row_count,
        )
        res = await generate_with_failover(
            primary,
            system_prompt,
            repair_question,
            temperature=0.0,
            max_tokens=max_tokens,
            task_hint={"complexity": "repair", "execution_mode": "auto"},
        )
        parsed = _parse_json_response(str(res.get("text") or ""))
        sql = str(parsed.get("sql") or "").strip()
        chat = str(parsed.get("chat_response") or "").strip()
        sql, internal_names = schema_pack.normalize_sql(sql, pack)
        model = str(res.get("executed_model") or "")
        provider = str(res.get("executed_provider") or "")
        notes = [f"Repaired after the database reported: {status}."]
        if internal_names:
            notes.append(
                "The query was normalized so it runs on your connection: "
                + "; ".join(internal_names)
            )

        if not sql:
            return done(
                "retry_returned_no_sql",
                model=model,
                provider=provider,
                chat_assistant=chat
                or "The retry did not produce a query. Rephrase the question, or name the table you mean.",
            )

        ok, err, warns = schema_pack.check_select(sql, pack)
        if not ok:
            return done(
                "retry_invalid_sql",
                sql=sql,
                chat_assistant=f"The retry could not pass the local checks ({err}).",
                error_code="invalid_sql",
                model=model,
                provider=provider,
            )
        db_err = _explain_ok(eng, sql, pack.dialect)
        if db_err:
            return done(
                "retry_invalid_sql",
                sql=sql,
                chat_assistant=f"The retry could not be planned: {db_err}",
                error_code="invalid_sql",
                model=model,
                provider=provider,
            )

        new_rid = f"req_{os.urandom(8).hex()}"
        api_store.record_request(
            request_id=new_rid,
            client=str(user.get("username") or user.get("id") or "anonymous"),
            prompt=orig["prompt"],
            answer_type="sql",
            mode=str(parsed.get("mode") or "HYBRID").upper(),
            sql=sql,
            schema_version=pack.version,
            model=model,
            latency_ms=int((time.perf_counter() - started) * 1000),
            warnings=warns,
            ip=client_ip,
            chat=chat,
        )
        api_store.mark_retried(execution_id)
        return done(
            f"repaired_after_{status}",
            request_id=new_rid,
            retry_attempted=True,
            retry_of=report.request_id,
            attempt=api_store.execution_retry_count(report.request_id),
            answer_type="sql",
            sql=sql,
            sql_dialect=pack.dialect,
            sql_valid=True,
            chat_assistant=chat
            or "Retry query generated from the schema pack. Run it again on your side.",
            warnings=warns,
            notes=notes,
            model=model,
            provider=provider,
        )
    except schema_pack.SchemaPackError as exc:
        return done(
            "schema_pack_error",
            error_code="schema_pack_error",
            chat_assistant=f"The server schema pack is not usable: {exc}",
        )
    except Exception as exc:
        logger.exception("api v1 execution retry failed", extra={"request_id": report.request_id})
        return done(
            "internal_error",
            error_code="internal_error",
            chat_assistant="The retry could not be completed. " + sanitize_error_text(str(exc)),
        )


@app.post("/api/v1/execution")
async def api_v1_execution(
    report: ExecutionReport, request: Request, user: dict[str, Any] = Depends(require_api_client)
):
    """Execution outcome in, repaired SQL out. One repair per request id.

    Call it after you run the SQL from /api/v1/ask:
    ``{"request_id": "req_...", "status": "error", "error_number": 207,
    "error_message": "Invalid column name 'BranchNamee'."}``
    """
    limit = int(os.environ.get("API_RETRY_LIMIT", "30"))
    _enforce_rate_limit(f"v1exec:{user['id']}", limit=limit, window_seconds=60)
    async with _QueueSlot():
        return JSONResponse(await _handle_execution_report(report, user, _client_ip(request)))


@app.get("/api/v1/executions/{request_id}")
async def api_v1_executions(request_id: str, user: dict[str, Any] = Depends(require_roles("admin"))):
    """Support view: every execution outcome logged for one request id."""
    return JSONResponse({"request_id": request_id, "executions": api_store.executions(request_id)})


@app.post("/api/v1/feedback")
async def api_v1_feedback(
    payload: FeedbackRequest, user: dict[str, Any] = Depends(require_api_client)
):
    """One thumbs up or down per request id."""
    status = api_store.add_feedback(payload.request_id, payload.rating, payload.comment)
    if status == "ok":
        return JSONResponse({"status": "recorded"}, status_code=201)
    if status == "duplicate":
        raise HTTPException(status_code=409, detail="This request already has a vote.")
    raise HTTPException(status_code=404, detail="Unknown request id.")


@app.get("/api/v1/feedback/stats")
async def api_v1_feedback_stats(
    days: int = 30, user: dict[str, Any] = Depends(require_roles("admin", "analyst"))
):
    return JSONResponse(api_store.feedback_stats(days=days))


@app.get("/api/v1/schema")
async def api_v1_schema(user: dict[str, Any] = Depends(require_api_client)):
    """The exact structure the model receives, plus its version and checksum."""
    pack = schema_pack.load_pack(strict=api_mode())
    return JSONResponse(
        {
            "version": pack.version,
            "checksum": pack.checksum,
            "tables": pack.tables,
            "coverage": pack.coverage_text(),
            "ddl": pack.ddl,
            "semantics": pack.semantics,
        }
    )


# ---------------------------------------------------------------------------
# Auth & Enterprise User Management API
# ---------------------------------------------------------------------------
class BootstrapRequest(BaseModel):
    username: str
    password: str
    display_name: str = "Organization Admin"


class LoginRequest(BaseModel):
    username: str
    password: str
    totp_code: str = ""


class CreateUserRequest(BaseModel):
    username: str
    password: str
    role: str = "analyst"
    display_name: str = ""


class UpdateUserRequest(BaseModel):
    role: str | None = None
    is_active: bool | None = None
    display_name: str | None = None
    scope: dict[str, Any] | None = None


class MfaCodeRequest(BaseModel):
    code: str = ""


class MfaDisableRequest(BaseModel):
    password: str
    code: str = ""


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class AdminResetPasswordRequest(BaseModel):
    new_password: str
    must_change: bool = True


def _set_auth_cookie(response: Response, token: str, request: Request) -> None:
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=auth.SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=auth.TOKEN_TTL_SECONDS,
        path="/",
    )


@app.get("/api/health")
async def api_health():
    return {
        "status": "ok",
        "uptime_seconds": round(time.monotonic() - _STARTED_AT, 1),
        "queue": _queue_stats(),
    }


@app.get("/api/ready")
async def api_ready():
    ws = workspaces.stats()
    return {
        "ready": True,
        "shared_databases": ws["shared_databases"],
        "active_workspaces": ws["active_workspaces"],
        "rate_limit_backend": "sqlite",
    }


@app.get("/api/auth/status")
async def api_auth_status(request: Request):
    tok, api_key = _extract_auth_token(request)
    user = auth.verify_api_key(api_key) if api_key else (auth.verify_token(tok) if tok else None)
    required = auth_required()
    if not user and not required:
        user = auth.ensure_local_operator()
    return {
        "authenticated": bool(user),
        "auth_required": required,
        "needs_setup": required and auth.user_count() == 0,
        "sso_enabled": required and sso.OidcSettings.from_env().enabled,
        "sso_label": os.environ.get("SSO_LABEL", "Single sign-on"),
        "user": user,
    }


@app.post("/api/auth/bootstrap")
async def api_auth_bootstrap(payload: BootstrapRequest, request: Request, response: Response):
    _enforce_rate_limit(f"bootstrap:{_client_ip(request)}", limit=10, window_seconds=60)
    # An internet-facing instance must never allow the first visitor to claim admin.
    client_host = (request.client.host if request.client else "") or ""
    open_bootstrap = os.environ.get("ALLOW_OPEN_BOOTSTRAP", "0").strip() in ("1", "true", "yes")
    if not open_bootstrap and client_host not in ("127.0.0.1", "::1"):
        raise HTTPException(
            403,
            "Bootstrap is restricted to loopback. Set AUTH_ADMIN_PASSWORD or ALLOW_OPEN_BOOTSTRAP=1.",
        )
    try:
        user = auth.bootstrap_admin(
            username=payload.username,
            password=payload.password,
            display_name=payload.display_name,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    tok = auth.issue_token(user)
    _set_auth_cookie(response, tok, request)
    auth.record_audit("auth_bootstrap", actor=user, ip_address=_client_ip(request), detail="Initialized admin account")
    return {"ok": True, "user": user, "token": tok}


@app.post("/api/auth/login")
async def api_auth_login(payload: LoginRequest, request: Request, response: Response):
    ip = _client_ip(request)
    _enforce_rate_limit(f"login:{ip}:{payload.username.lower()}", limit=15, window_seconds=60)
    user = auth.authenticate_user(payload.username, payload.password)
    if not user:
        auth.record_audit("auth_login_failed", ip_address=ip, detail=f"username={payload.username[:32]}", ok=False)
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    if user.get("totp_enabled"):
        if not payload.totp_code.strip():
            raise HTTPException(
                status_code=401,
                detail="Multi-factor authentication code required.",
                headers={"X-MFA-Required": "1"},
            )
        if not auth.verify_user_totp(str(user["id"]), payload.totp_code):
            auth.record_audit(
                "auth_mfa_failed", actor=user, ip_address=ip, detail="invalid TOTP code", ok=False
            )
            raise HTTPException(status_code=401, detail="Invalid or expired authenticator code.")
    tok = auth.issue_token(user)
    _set_auth_cookie(response, tok, request)
    auth.record_audit("auth_login", actor=user, ip_address=ip, detail="Login successful")
    return {"ok": True, "user": user, "token": tok}


@app.post("/api/auth/logout")
async def api_auth_logout(request: Request, response: Response):
    tok, _ = _extract_auth_token(request)
    if tok:
        auth.revoke_token(tok)
    response.delete_cookie(auth.SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/users")
async def api_list_users(user: dict[str, Any] = Depends(require_roles("admin"))):
    return {"users": auth.list_users()}


@app.post("/api/users")
async def api_create_user(payload: CreateUserRequest, request: Request, actor: dict[str, Any] = Depends(require_roles("admin"))):
    try:
        created = auth.create_user(
            username=payload.username,
            password=payload.password,
            role=payload.role,
            display_name=payload.display_name,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auth.record_audit("user_created", actor=actor, ip_address=_client_ip(request), detail=f"user={created['username']} role={created['role']}")
    return {"user": created}


@app.patch("/api/users/{user_id}")
async def api_update_user(user_id: str, payload: UpdateUserRequest, request: Request, actor: dict[str, Any] = Depends(require_roles("admin"))):
    try:
        updated = auth.update_user(
            user_id,
            role=payload.role,
            is_active=payload.is_active,
            display_name=payload.display_name,
            scope=payload.scope,
        )
    except KeyError:
        raise HTTPException(404, "User not found")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auth.record_audit(
        "user_updated", actor=actor, ip_address=_client_ip(request),
        detail=(
            f"target={updated['username']} role={updated['role']} active={updated['is_active']} "
            f"scope={rls.describe_policies(rls.normalize_policies(updated.get('scope') or {})) or 'all'}"
        ),
    )
    return {"user": updated}


@app.post("/api/users/{user_id}/password")
async def api_admin_reset_password(
    user_id: str,
    payload: AdminResetPasswordRequest,
    request: Request,
    actor: dict[str, Any] = Depends(require_roles("admin")),
):
    try:
        auth.set_password(user_id, payload.new_password, must_change=payload.must_change)
    except KeyError:
        raise HTTPException(404, "User not found")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auth.record_audit(
        "password_reset", actor=actor, ip_address=_client_ip(request),
        detail=f"target_id={user_id} forced_change={payload.must_change}",
    )
    return {"ok": True}


@app.post("/api/users/{user_id}/mfa/reset")
async def api_admin_reset_mfa(
    user_id: str,
    request: Request,
    actor: dict[str, Any] = Depends(require_roles("admin")),
):
    try:
        auth.reset_mfa(user_id)
    except KeyError:
        raise HTTPException(404, "User not found")
    auth.record_audit("mfa_reset", actor=actor, ip_address=_client_ip(request), detail=f"target_id={user_id}")
    return {"ok": True}


@app.post("/api/auth/mfa/enroll")
async def api_mfa_enroll(request: Request, user: dict[str, Any] = Depends(get_current_user)):
    _enforce_rate_limit(f"mfa:{user['id']}", limit=10, window_seconds=60)
    issuer = os.environ.get("MFA_ISSUER", "SQL Analytics Console")
    enrollment = auth.start_mfa_enrollment(str(user["id"]), issuer=issuer)
    auth.record_audit("mfa_enroll_started", actor=user, ip_address=_client_ip(request))
    return enrollment


@app.post("/api/auth/mfa/activate")
async def api_mfa_activate(
    payload: MfaCodeRequest,
    request: Request,
    user: dict[str, Any] = Depends(get_current_user),
):
    try:
        auth.activate_mfa(str(user["id"]), payload.code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auth.record_audit("mfa_activated", actor=user, ip_address=_client_ip(request))
    return {"ok": True, "totp_enabled": True}


@app.post("/api/auth/mfa/disable")
async def api_mfa_disable(
    payload: MfaDisableRequest,
    request: Request,
    user: dict[str, Any] = Depends(get_current_user),
):
    try:
        auth.disable_mfa(str(user["id"]), payload.password, payload.code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auth.record_audit("mfa_disabled", actor=user, ip_address=_client_ip(request))
    return {"ok": True, "totp_enabled": False}


@app.post("/api/auth/password")
async def api_change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    user: dict[str, Any] = Depends(get_current_user),
):
    _enforce_rate_limit(f"password:{user['id']}", limit=5, window_seconds=300)
    try:
        auth.change_password(str(user["id"]), payload.current_password, payload.new_password)
    except ValueError as exc:
        auth.record_audit("password_change_failed", actor=user, ip_address=_client_ip(request), ok=False)
        raise HTTPException(400, str(exc))
    refreshed = auth.get_user(str(user["id"])) or user
    tok = auth.issue_token(refreshed)
    _set_auth_cookie(response, tok, request)
    auth.record_audit("password_changed", actor=user, ip_address=_client_ip(request))
    return {"ok": True, "user": refreshed, "token": tok}


@app.get("/api/auth/sso/login")
async def api_sso_login(request: Request):
    settings = sso.OidcSettings.from_env()
    if not settings.enabled:
        raise HTTPException(404, "Single sign-on is not configured.")
    try:
        doc = await sso.discovery(settings)
    except sso.SsoError as exc:
        logger.warning("sso discovery failed", extra={"event": "sso_error", "path": str(exc)})
        raise HTTPException(502, "Identity provider discovery failed.")
    state = sso.new_state()
    nonce = sso.new_state()
    verifier, challenge = sso.new_pkce_pair()
    state_store.save_oidc_state(state, sso.state_payload(state, nonce, verifier))
    return RedirectResponse(sso.build_authorize_url(settings, doc, state, nonce, challenge), status_code=302)


@app.get("/api/auth/sso/callback")
async def api_sso_callback(request: Request, code: str = "", state: str = ""):
    settings = sso.OidcSettings.from_env()
    if not settings.enabled:
        raise HTTPException(404, "Single sign-on is not configured.")
    payload = sso.parse_state_payload(state_store.pop_oidc_state(state))
    if not payload or not code:
        return RedirectResponse("/?sso_error=invalid_state", status_code=302)
    try:
        doc = await sso.discovery(settings)
        tokens = await sso.exchange_code(settings, doc, code, payload["verifier"])
        claims = sso.verify_id_token(settings, doc, tokens["id_token"], payload["nonce"])
        identity = sso.claims_to_user(claims, settings)
        user = auth.upsert_sso_user(identity["username"], identity["display_name"], identity["role"])
    except sso.SsoError as exc:
        logger.warning("sso callback failed", extra={"event": "sso_error", "path": str(exc)[:200]})
        return RedirectResponse("/?sso_error=login_failed", status_code=302)
    response = RedirectResponse("/", status_code=302)
    _set_auth_cookie(response, auth.issue_token(user), request)
    auth.record_audit("auth_login_sso", actor=user, ip_address=_client_ip(request), detail="OIDC login")
    return response


@app.post("/api/auth/api-keys")
async def api_create_api_key(payload: dict[str, Any], request: Request, user: dict[str, Any] = Depends(require_roles("admin", "analyst"))):
    name = str(payload.get("name", "cli"))
    res = auth.create_api_key(user["id"], name=name)
    auth.record_audit("api_key_created", actor=user, ip_address=_client_ip(request), detail=f"key_prefix={res['prefix']}")
    return res


@app.get("/api/audit")
async def api_audit(limit: int = 100, actor: dict[str, Any] = Depends(require_roles("admin"))):
    leaks = []
    if memory_logger.LEAK_INCIDENTS_LOG.exists():
        try:
            lines = memory_logger.LEAK_INCIDENTS_LOG.read_text(encoding="utf-8").splitlines()[-50:]
            leaks = [json.loads(line) for line in reversed(lines) if line.strip()]
        except Exception:
            pass
    return {"security_events": auth.list_audit(limit=limit), "leak_incidents": leaks}


# ---------------------------------------------------------------------------
# Console Endpoints (Authenticated + RBAC + Isolated Workspaces)
# ---------------------------------------------------------------------------
@app.get("/")
async def index():
    idx = STATIC_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(404, "Frontend bundle missing.")
    return FileResponse(idx)


@app.get("/api/catalog")
async def get_catalog(user: dict[str, Any] = Depends(get_current_user)):
    eng = _resolve_engine(user)
    pub = get_public_settings()
    if user["role"] != "admin":
        pub.pop("gemini_key_masked", None)
        pub.pop("groq_key_masked", None)
        pub.pop("openrouter_key_masked", None)
    return {
        "models": CATALOG_MODELS,
        "settings": pub,
        "has_retail_schema": eng.has_retail_schema(),
        "user": user,
    }


@app.get("/api/telemetry")
async def get_telemetry(user: dict[str, Any] = Depends(require_roles("admin", "analyst"))):
    with _METRICS_LOCK:
        tq = _TELEMETRY["total_queries"]
        fq = _TELEMETRY["failed_queries"]
        avg_ms = round(_TELEMETRY["total_exec_ms"] / tq, 2) if tq else 0.0
    leak_count = 0
    if memory_logger.LEAK_INCIDENTS_LOG.exists():
        try:
            leak_count = sum(1 for ln in memory_logger.LEAK_INCIDENTS_LOG.read_text(encoding="utf-8").splitlines() if ln.strip())
        except Exception:
            pass
    return {
        "ok": True,
        "uptime_seconds": round(time.monotonic() - _STARTED_AT, 1),
        "workspaces": workspaces.stats(),
        "queries": {"total": tq, "failed": fq, "avg_exec_ms": avg_ms},
        "blocked_leak_incidents": leak_count,
        "provider_cooldowns": get_cooldowns_snapshot(),
    }


@app.get("/api/settings")
async def api_get_settings(user: dict[str, Any] = Depends(require_roles("admin"))):
    return get_public_settings()


@app.post("/api/settings")
async def api_save_settings(updates: dict[str, Any], request: Request, user: dict[str, Any] = Depends(require_roles("admin"))):
    try:
        saved = save_settings(updates)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auth.record_audit("settings_updated", actor=user, ip_address=_client_ip(request), detail="Updated provider/model settings")
    return saved


@app.post("/api/settings/test-all")
async def api_test_all(user: dict[str, Any] = Depends(require_roles("admin"))):
    return {"results": await test_all_providers()}


@app.post("/api/session/clear")
async def api_clear_session(payload: dict[str, Any], user: dict[str, Any] = Depends(get_current_user)):
    sid = str(payload.get("session_id", "default"))
    uid = str(user["id"])
    sessions.clear(sid, user_id=uid)
    for k in [k for k in list(_LAST_RECONCILE_FP.keys()) if k[0] == uid and k[1] == sid]:
        _LAST_RECONCILE_FP.pop(k, None)
    return {"ok": True}


@app.get("/api/databases")
async def api_databases(user: dict[str, Any] = Depends(get_current_user)):
    eng = _resolve_engine(user)
    pack = _pack_when_no_database(eng)
    return {
        "databases": eng.list_summary(),
        "staging": eng.list_staging_summary(),
        "schema": _pack_schema_view(pack) if pack is not None else eng.schema,
        "has_retail_schema": eng.has_retail_schema(),
        "schema_version": pack.version if pack is not None else "",
        "sql_dialect": pack.dialect if pack is not None else "duckdb",
    }


async def _read_upload_bounded(f: UploadFile, max_bytes: int | None = None) -> bytes:
    if max_bytes is None:
        max_bytes = MAX_UPLOAD_BYTES
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await f.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(413, f"File '{f.filename}' exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MB).")
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/api/databases/upload")
async def api_upload_db(
    request: Request,
    files: list[UploadFile] = File(...),
    user: dict[str, Any] = Depends(require_roles("admin")),
):
    eng = _resolve_engine(user)
    for f in files:
        if not f.filename:
            continue
        name = Path(f.filename).name
        ext = Path(name).suffix.lower()
        if ext not in SUPPORTED_EXTS:
            raise HTTPException(400, f"Unsupported file: {name}")
        raw_bytes = await _read_upload_bounded(f)
        if not raw_bytes:
            raise HTTPException(400, f"Uploaded file '{name}' is empty.")
        dest = UPLOADS_DIR / name
        if dest.exists():
            dest = UPLOADS_DIR / f"{Path(name).stem}_{int(time.time() * 1000)}{ext}"
        dest.write_bytes(raw_bytes)
        try:
            await asyncio.to_thread(workspaces.attach_shared_file, dest, display_name=name)
            await asyncio.to_thread(db_engine.attach_file, dest, display_name=name)
        except Exception as exc:
            dest.unlink(missing_ok=True)
            raise HTTPException(400, f"Failed to attach '{name}': {exc}")
        auth.record_audit("db_attached", actor=user, ip_address=_client_ip(request), detail=f"file={name}")
    return {"databases": eng.list_summary(), "schema": eng.schema, "staging": eng.list_staging_summary()}


@app.get("/api/staging")
async def api_list_staging(user: dict[str, Any] = Depends(get_current_user)):
    eng = _resolve_engine(user)
    return {"staging": eng.list_staging_summary()}


@app.post("/api/staging/upload")
async def api_upload_staging(
    files: list[UploadFile] = File(...),
    user: dict[str, Any] = Depends(require_roles("admin", "analyst")),
):
    """Ingest Excel/CSV/TSV reports locally into user's isolated staging.<table> (zero raw rows sent to LLM)."""
    _enforce_rate_limit(f"upload:{user['id']}", limit=30, window_seconds=60)
    eng = _resolve_engine(user)
    loaded = []
    for f in files:
        if not f.filename:
            continue
        name = Path(f.filename).name
        ext = Path(name).suffix.lower()
        if ext not in (".xlsx", ".xls", ".csv", ".tsv"):
            raise HTTPException(400, f"Unsupported staging report format '{ext}'. Use .xlsx, .xls, .csv, or .tsv.")
        raw_bytes = await _read_upload_bounded(f)
        try:
            info = await asyncio.to_thread(ingest_file_to_staging, eng, raw_bytes, name)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:
            raise HTTPException(400, f"Failed to parse '{name}': {exc}")
        tbl = list(eng.staging_tables.keys())[-1]
        loaded.append({"filename": name, "table": f"staging.{tbl}", "table_name": tbl, "row_count": info["row_count"], "columns": info["columns"]})
    return {"loaded": loaded, "staging": eng.list_staging_summary(), "schema": eng.schema}


@app.get("/api/staging/{table_name}/inspect")
async def api_inspect_staging(
    table_name: str,
    offset: int = 0,
    limit: int = 2000,
    user: dict[str, Any] = Depends(get_current_user),
):
    if offset < 0 or limit < 1 or limit > 5000:
        raise HTTPException(400, "Invalid pagination bounds.")
    eng = _resolve_engine(user)
    safe_tbl = re.sub(r"[^a-zA-Z0-9_]", "_", table_name).strip("_")
    if safe_tbl not in eng.staging_tables:
        raise HTTPException(404, f"Staged table staging.{table_name} not found")
    info = eng.staging_tables[safe_tbl]
    total_rows = int(info.get("row_count", 0))
    ok, _, cols, rows, err = await asyncio.to_thread(
        eng.guardrail_and_execute,
        f'SELECT * FROM staging."{safe_tbl}" LIMIT {limit} OFFSET {offset}',
        max_rows=limit,
    )
    if not ok:
        raise HTTPException(400, err)
    return {
        "table": f"staging.{safe_tbl}",
        "table_name": safe_tbl,
        "info": info,
        "total_rows": total_rows,
        "offset": offset,
        "limit": limit,
        "has_more": (offset + len(rows)) < total_rows,
        "columns": cols,
        "rows": rows,
    }


@app.post("/api/staging/{table_name}/promote")
async def api_promote_staging(
    table_name: str,
    payload: dict[str, Any] | None = None,
    user: dict[str, Any] = Depends(require_roles("admin", "analyst")),
):
    eng = _resolve_engine(user)
    target = (payload or {}).get("target_table")
    try:
        info = await asyncio.to_thread(eng.promote_to_staging, table_name, target_table=target)
    except KeyError:
        raise HTTPException(404, f"Uploaded doc staging.{table_name} not found")
    return {"ok": True, "info": info, "staging": eng.list_staging_summary(), "schema": eng.schema}


@app.post("/api/staging/sql")
async def api_staging_sql(
    payload: dict[str, Any],
    request: Request,
    user: dict[str, Any] = Depends(require_roles("admin", "analyst")),
):
    _enforce_rate_limit(f"sql:{user['id']}", limit=90, window_seconds=60)
    eng = _resolve_engine(user)
    sql = str(payload.get("sql", "")).strip()
    if not sql:
        raise HTTPException(400, "SQL is required")
    t0 = time.perf_counter()
    ok, safe_sql, cols, rows, err = await asyncio.to_thread(eng.guardrail_and_execute, sql, allow_staging_ddl=True)
    exec_ms = round((time.perf_counter() - t0) * 1000, 1)
    with _METRICS_LOCK:
        _TELEMETRY["total_queries"] += 1
        _TELEMETRY["total_exec_ms"] += exec_ms
        if not ok:
            _TELEMETRY["failed_queries"] += 1
    if not ok:
        auth.record_audit(
            "query_failed", actor=user, ip_address=_client_ip(request),
            detail=f"tables={','.join(_sql_tables(sql))[:200]}", ok=False,
        )
        raise HTTPException(400, err)
    auth.record_audit(
        "query_executed",
        actor=user,
        ip_address=_client_ip(request),
        detail=(
            f"mode=SQL rows={len(rows)} tables={','.join(_sql_tables(safe_sql))[:200]} "
            f"sql_sha256={hashlib.sha256(safe_sql.encode('utf-8', 'replace')).hexdigest()[:16]}"
        ),
    )
    return {
        "ok": True,
        "sql": safe_sql,
        "columns": cols,
        "rows": rows,
        "staging": eng.list_staging_summary(),
        "schema": eng.schema,
    }


@app.post("/api/ds/predict")
async def api_ds_predict(
    payload: dict[str, Any],
    user: dict[str, Any] = Depends(require_roles("admin", "analyst")),
):
    _enforce_rate_limit(f"ds:{user['id']}", limit=30, window_seconds=60)
    eng = _resolve_engine(user)
    prompt = str(payload.get("prompt", "Predict next 14 days of net_sales")).strip()
    src = payload.get("source_table")
    res = await asyncio.to_thread(run_ds_pipeline, eng, prompt, source_table=src)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "DS pipeline failed"))
    res["staging"] = eng.list_staging_summary()
    return res


@app.delete("/api/staging/{table_name}")
async def api_delete_staging(table_name: str, user: dict[str, Any] = Depends(require_roles("admin", "analyst"))):
    eng = _resolve_engine(user)
    try:
        eng.drop_staging_table(table_name)
    except KeyError:
        raise HTTPException(404, f"Staged table {table_name} not found")
    return {"staging": eng.list_staging_summary(), "schema": eng.schema}


@app.delete("/api/staging")
async def api_clear_staging(user: dict[str, Any] = Depends(require_roles("admin", "analyst"))):
    eng = _resolve_engine(user)
    eng.clear_staging_tables()
    return {"staging": eng.list_staging_summary(), "schema": eng.schema}


@app.delete("/api/databases/{db_id}")
async def api_delete_db(db_id: str, request: Request, user: dict[str, Any] = Depends(require_roles("admin"))):
    eng = _resolve_engine(user)
    try:
        workspaces.remove_shared_db(db_id)
        if db_id in db_engine.databases:
            db_engine.remove_db(db_id)
    except KeyError:
        raise HTTPException(404, f"Database {db_id} not found")
    auth.record_audit("db_removed", actor=user, ip_address=_client_ip(request), detail=f"db_id={db_id}")
    return {"databases": eng.list_summary(), "schema": eng.schema}


try:
    from voice import is_voice_enabled as _is_voice_enabled
    if _is_voice_enabled():
        from voice.router import router as _voice_router
        app.include_router(_voice_router)
except Exception as _voice_exc:  # pragma: no cover
    logger.warning("Voice layer not mounted: %s", _voice_exc)


if __name__ == "__main__":
    import uvicorn
    host = os.environ.get("BIND_HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("app:app", host=host, port=port, reload=False)
