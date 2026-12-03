"""SQL & Analytics Assistant Console v2 — Clean FastAPI Backend."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from db_engine import FORBIDDEN_KW, MultiDBEngine, RETAIL_OWNERSHIP, SUPPORTED_EXTS, strip_ansi, temporal_ground_truth
from memory_logger import SessionStore, json_safe, sanitize_error_text, scrub_prompt_data
from providers import (
    CATALOG_MODELS,
    generate_with_failover,
    get_public_settings,
    load_settings,
    parse_spec,
    save_settings,
    test_all_providers,
)
from ds_pipeline import (
    answer_trend_question,
    build_chart_from_results,
    is_ds_followup_request,
    is_ds_prediction_request,
    is_growth_question,
    run_ds_pipeline,
    wants_chart,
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
UPLOADS_DIR = BASE_DIR / "uploads"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="SQL & Analytics Console v2")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

db_engine = MultiDBEngine()
sessions = SessionStore(max_turns_in_prompt=8)
_LAST_RECONCILE_FP: dict[str, str] = {}


@app.on_event("startup")
async def startup_load() -> None:
    load_settings()
    for cand in [BASE_DIR.parent / "data" / "retail_s1.duckdb", BASE_DIR / "data" / "retail_s1.duckdb"]:
        if cand.exists():
            try:
                db_engine.attach_file(cand)
            except Exception:
                pass
            break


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
    # Handle truncated JSON cleanly without ever dumping raw JSON into chat_response
    if '"chat_response"' in cleaned or '"mode"' in cleaned:
        mode = _extract_json_str_field(cleaned, "mode").upper() or "CHAT_ONLY"
        chat_resp = _extract_json_str_field(cleaned, "chat_response")
        sql_val = _extract_json_str_field(cleaned, "sql")
        if mode not in ("CHAT_ONLY", "HYBRID"):
            mode = "HYBRID" if sql_val else "CHAT_ONLY"
        return {
            "mode": mode,
            "chat_response": chat_resp or "Response was partially truncated; please increase Max Output Tokens in Settings.",
            "sql": sql_val,
        }
    # Only treat raw text as SQL if fenced or starts with SELECT / WITH <cte> AS
    fence = re.search(r"```sql\s*(.*?)```", raw, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        return {"mode": "HYBRID", "chat_response": "Here is the query result.", "sql": fence.group(1).strip()}
    if re.match(r"^\s*(SELECT\s+|WITH\s+[a-zA-Z_][a-zA-Z0-9_]*\s+AS\s*\()", raw, re.IGNORECASE):
        return {"mode": "HYBRID", "chat_response": "Here is the query result.", "sql": raw.strip()}
    return {"mode": "CHAT_ONLY", "chat_response": raw.strip() or "I could not generate a response.", "sql": ""}


SCHEMA_ONLY_BLINDFOLD = (
    "=== MANDATORY ZERO-DATA PRIVACY FIREWALL — SCHEMA-ONLY SQL GENERATOR ===\n"
    "1. You are a SCHEMA-ONLY SQL GENERATOR. You have ZERO access to database rows, cell values,\n"
    "   row counts, min/max dates, date bounds, distinct values, or query results.\n"
    "2. The ONLY information you ever receive is table names, column names, data types, and static\n"
    "   schema/enum rules. Nothing else about the data exists for you.\n"
    "3. Every SQL statement you write executes locally in DuckDB on the user's machine. Query results go\n"
    "   directly to the UI results table/graph and are NEVER returned to you.\n"
    "4. If the user asks whether you can see their raw data, what a query returned, or how many rows exist,\n"
    "   explicitly state: you only see table/column schemas to generate SQL, queries run locally in DuckDB,\n"
    "   and you never see raw data or query results.\n"
    "5. 'chat_response' is ALWAYS a pre-execution description of what the SQL WILL compute. Never summarize,\n"
    "   restate, invent, or estimate actual execution results, row counts, or cell values.\n"
    "=== END MANDATORY ZERO-DATA PRIVACY FIREWALL ===\n\n"
)


def _build_system_prompt(tz_name: str, session_id: str, execution_mode: str = "auto") -> str:
    cal = temporal_ground_truth(tz_name)
    hist = sessions.format_prompt_history(session_id)
    if execution_mode == "chat_only":
        return (
            SCHEMA_ONLY_BLINDFOLD
            + "You are a **Power BI, DBMS, and SQL Analytics Assistant**.\n"
            "Execution Mode is **CHAT_ONLY**: Do NOT generate or execute SQL, and do NOT claim live database row counts or metrics.\n"
            "Respond ONLY with a valid JSON object:\n"
            '{"mode": "CHAT_ONLY", "chat_response": "clear plain-English answer/Power BI/DAX/SQL guidance", "sql": ""}\n\n'
            f"{cal}\n\n{hist}"
        )

    ddl = db_engine.schema_ddl()
    tables_meta = db_engine.live_data_range()
    staging_meta = db_engine.staging_schema_metadata()
    ownership = RETAIL_OWNERSHIP if "fact_sales_line" in db_engine.schema else ""
    mode_rule = {
        "hybrid": "Execution Mode is **HYBRID**: You MUST return mode='HYBRID' with a valid DuckDB SELECT query in 'sql' and a concise plain-English explanation in 'chat_response'.",
        "sql_only": "Execution Mode is **SQL_ONLY**: Return mode='SQL_ONLY', chat_response='', and a valid DuckDB SELECT query in 'sql' (minimal tokens, no prose).",
    }.get(
        execution_mode,
        "1. Use mode='CHAT_ONLY' (sql='') ONLY for greetings/chitchat (NEVER run COUNT(*) or CURRENT_TIMESTAMP for greetings), capability questions, or Power BI/DAX/DBMS concepts without DB data.",
    )
    tbl_count_rule = (
        "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_catalog = 'prod' AND table_schema = 'main' AND table_type = 'BASE TABLE'"
        if db_engine._has_prod
        else "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_schema = 'main'"
    )
    return (
        SCHEMA_ONLY_BLINDFOLD
        + "You are a **Power BI, DBMS, and SQL Analytics Assistant** working over an isolated DuckDB staging workspace (`staging.*`) with production attached read-only (`prod.*` / views in `main`).\n"
        "Respond ONLY with a valid JSON object:\n"
        '{"mode": "CHAT_ONLY" | "HYBRID" | "SQL_ONLY", "chat_response": "clear plain-English answer/explanation/caveats", "sql": "single read-only DuckDB SELECT query or empty string"}\n\n'
        "Rules:\n"
        f"{mode_rule}\n"
        f"2. GENERATE SQL FOR EVERY DATA QUESTION: For ANY question about table counts, schemas, row counts, sales/metrics, OR follow-up challenges ('are you sure?', 'check again', 'verify'), generate SQL that runs against live DuckDB. For table count questions, use: `{tbl_count_rule}`. You never receive the resulting rows, counts, or values — they render in the UI. NEVER repeat earlier chat text as fact.\n"
        "3. Never write placeholder variables like `$X`, `$Y`, or `$Z` in `chat_response`; describe what the query computes and let the results table show exact numbers.\n"
        "4. Metadata queries against `information_schema.tables`, `information_schema.columns`, or `duckdb_tables()` are ALLOWED.\n"
        "5. NUMERIC FORMATTING: NEVER use `FORMAT('FM999...', ...)` in SQL. Return raw numbers with `ROUND(val, 2)`.\n"
        "6. Never invent columns or tables: only use tables/columns listed in Available Tables / Staging Tables / Loaded Schema.\n"
        "7. Never confuse dim_branch.store_tier ('Flagship','Standard','Express') with dim_branch.region ('North','South','East','West','Central').\n"
        "8. DATE FILTERING: You do NOT receive live date bounds, min/max dates, or available fiscal quarters. Only add date/fiscal-quarter filters when the user explicitly requests them, or when they are relative to Live Temporal Ground Truth (e.g. 'yesterday', 'last Monday').\n"
        "9. `prod` and `main` are STRICTLY READ-ONLY (never INSERT/UPDATE/DELETE/DROP/ALTER/CREATE on `prod` or `main`). Full mutable DDL/DML (`CREATE TABLE staging.X AS SELECT ...`, `INSERT`, `UPDATE`, `DELETE`, `ALTER`, `DROP`) IS allowed ONLY inside `staging.<table_name>`.\n"
        "10. COUNT TRUTHFULNESS & LIMIT N: When the user asks for N items (e.g. '3 missing dates', 'top 3 mismatches'), use LIMIT N (and COUNT(*) OVER () AS total_matches when helpful), and NEVER claim N rows were found if fewer rows exist.\n\n"
        f"{cal}\n"
        f"{tables_meta}\n\n"
        f"{staging_meta}\n\n"
        f"{ownership}\n\n"
        f"Loaded Schema:\n{ddl}\n\n"
        f"{hist}"
    )


class ChatRequest(BaseModel):
    question: str
    model: str | None = None
    execution_mode: str = "auto"
    critic_enabled: bool = False
    critic_model: str | None = None
    session_id: str = "default"
    timezone: str = "Asia/Qatar"
    max_retries: int = 2
    max_tokens: int | None = None


def _sanitize_user_prompt(q: str) -> str:
    """Strip accidental pasted error banners from user input."""
    cleaned = re.sub(r"Could not execute SQL cleanly \([^)]*\)\.\s*Please check the Schema panel or rephrase\.?", "", q, flags=re.I)
    return strip_ansi(cleaned).strip() or q.strip()


@app.post("/api/chat")
async def chat(req: ChatRequest):
    async def stream() -> AsyncIterator[str]:
        s = load_settings()
        primary = req.model or s.get("primary_model", "auto")
        critic_spec = req.critic_model or s.get("critic_model", "groq:openai/gpt-oss-120b")
        exec_mode = (req.execution_mode or "auto").lower()
        if exec_mode not in ("auto", "hybrid", "sql_only", "chat_only"):
            exec_mode = "auto"
        max_tokens = int(req.max_tokens or s.get("max_output_tokens", 2048))
        raw_question = _sanitize_user_prompt(req.question)
        turn_index = sessions.next_turn_index(req.session_id)
        steps: list[str] = []

        def step(msg: str) -> str:
            clean_msg = strip_ansi(msg)
            steps.append(clean_msg)
            return sse("thinking", {"step": clean_msg, "turn_index": turn_index})

        yield step(f"Turn #{turn_index} | Model: {primary} | Mode: {exec_mode.upper()} | MaxTokens: {max_tokens} | TZ: {req.timezone}")

        # Separate pasted tabular data from instructions locally (privacy: raw rows NEVER go to LLM)
        clean_question, pasted_headers, pasted_rows = split_instructions_and_data(raw_question)
        if pasted_headers and pasted_rows:
            st_info = ingest_tabular_to_staging(db_engine, pasted_headers, pasted_rows, table_name="uploaded_report", source_name="pasted_report")
            yield step(f"Separated {st_info['row_count']} data rows locally -> staging.uploaded_report (raw rows withheld from LLM)")

        # Zero-Data Privacy Firewall: strip residual pasted rows / console dumps that were NOT ingested
        # into staging, so raw data can never reach _call_single() (cloud or local).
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
                thinking_steps=steps,
            )
            yield sse("result", {
                "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": msg,
                "sql": "", "columns": [], "rows": [], "row_count": 0, "blocked": True,
                "executed_provider": prov, "executed_model": mod, "executed_spec": primary,
                "used_fallback": False, "fallback_reason": None, "thinking_steps": steps,
            })
            return

        # Keep pure greetings/chitchat in CHAT_ONLY without running unrelated SQL
        is_pure_greeting = (
            exec_mode == "auto"
            and bool(re.fullmatch(r"(hi|hello|hey|good\s+(morning|afternoon|evening)|thanks?|thank\s+you|bye|how\s+are\s+you)[\s!?.]*", clean_question, re.I))
        )

        # Pure CHAT_ONLY mode (or pure greeting in auto mode): skip SQL generation & DB execution completely
        if exec_mode == "chat_only" or is_pure_greeting:
            sys_prompt = _build_system_prompt(req.timezone, req.session_id, execution_mode="chat_only")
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
                    fallback_reason=res.get("fallback_reason"), thinking_steps=steps,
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
                    executed_model="chat_only_fallback", error=str(exc), thinking_steps=steps,
                )
                yield sse("result", {
                    "turn_index": turn_index, "mode": "CHAT_ONLY", "chat_response": fallback_msg,
                    "sql": "", "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
                    "executed_provider": "fallback", "executed_model": "chat_only_fallback",
                    "executed_spec": "fallback:chat_only_fallback", "used_fallback": True,
                    "fallback_reason": str(exc), "thinking_steps": steps,
                })
                return

        # Resolve @staging.<table> or most recent staged table
        target_staged = resolve_staged_table_name(db_engine, clean_question)
        clean_question = re.sub(r"@staging\.([a-zA-Z0-9_]+)", r"staging.\1", clean_question, flags=re.I)

        # 6-step Data Science & ML Prediction workflow in staging.* (zero raw rows sent to LLM)
        # A horizon follow-up ("next two months") inherits the forecast intent instead of
        # becoming a future-dated SELECT that returns 0 rows.
        if is_ds_prediction_request(clean_question) or is_ds_followup_request(
            clean_question, sessions.get_history(req.session_id)
        ):
            yield step("Running 6-step Data Science & ML pipeline in isolated `staging` schema…")
            ds_res = run_ds_pipeline(db_engine, clean_question, source_table=target_staged)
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
                    result_summary=f"{len(ds_res['rows'])} forecast row(s)", thinking_steps=steps,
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
            yield step(f"DS pipeline note: {ds_res.get('error')} — falling back to SQL LLM")

        # "Is sales growing?" — answer deterministically from the persisted forecast with a
        # small monthly aggregate instead of dumping the whole forecast table.
        if is_growth_question(clean_question):
            trend_res = answer_trend_question(db_engine, "sales_forecast")
            if trend_res:
                yield step("Answering the trend question from staging.sales_forecast (monthly aggregate, no LLM data access)…")
                n_trend = len(trend_res["rows"])
                out_mode = "SQL_ONLY" if exec_mode == "sql_only" else "HYBRID"
                answer = "" if out_mode == "SQL_ONLY" else trend_res["chat"]
                sessions.record_turn(
                    session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                    assistant_answer=answer, mode=out_mode, executed_provider="duckdb",
                    executed_model="ds_trend_summary", sql=trend_res["sql"],
                    result_summary=f"{n_trend} month(s) summarised", thinking_steps=steps,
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

        # Deterministic reconciliation ONLY on explicit full report-vs-DB reconciliation asks
        # when staging fingerprint changed since last reconciliation in this session (or user asked to re-run)
        if target_staged and exec_mode != "sql_only":
            fp = db_engine.get_staging_fingerprint(target_staged)
            force_rerun = bool(re.search(r"\b(again|recheck|rerun|re-run|refresh|fresh)\b", clean_question, re.I))
            if fp != _LAST_RECONCILE_FP.get(req.session_id) or force_rerun:
                rec = run_deterministic_reconciliation(db_engine, clean_question, table_name=target_staged)
            else:
                rec = None
                if re.search(r"\b(compar\w*|reconcil\w*|audit\w*|discrepanc\w*)\b", clean_question, re.I):
                    yield step("Staged table already reconciled in this session — routing to SQL LLM for targeted query…")
            if rec is not None:
                if not rec.get("ok"):
                    err_msg = f"Reconciliation query failed (cannot verify discrepancies): {rec.get('error')}"
                    yield step(err_msg)
                    sessions.record_turn(
                        session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                        assistant_answer=err_msg, mode="HYBRID", executed_provider="duckdb",
                        executed_model="deterministic_reconciler", sql=rec.get("sql", ""),
                        error=rec.get("error"), thinking_steps=steps,
                    )
                    yield sse("result", {
                        "turn_index": turn_index, "mode": "HYBRID", "chat_response": err_msg,
                        "sql": rec.get("sql", ""), "columns": [], "rows": [], "row_count": 0, "exec_ms": 0.0,
                        "executed_provider": "duckdb", "executed_model": "deterministic_reconciler",
                        "executed_spec": "duckdb:deterministic_reconciler", "used_fallback": False,
                        "fallback_reason": None, "thinking_steps": steps,
                    })
                    return

                _LAST_RECONCILE_FP[req.session_id] = fp
                out_mode = "HYBRID"
                n_disc = len(rec["rows"])
                count_note = f" {rec['count_note']}" if rec.get("count_note") else ""
                summary_msg = (
                    "" if out_mode == "SQL_ONLY"
                    else f"Deterministic reconciliation ({rec['metric_compared']}) across {rec['report_rows']} report rows: "
                         f"{rec.get('total_matches', n_disc)} discrepancy/missing row(s) found; {rec['duplicate_rows']} duplicate row(s) in report.{count_note}"
                )
                yield step(f"Deterministic reconciliation complete -> {n_disc} discrepancy row(s)")
                sessions.record_turn(
                    session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                    assistant_answer=summary_msg, mode=out_mode, executed_provider="duckdb",
                    executed_model="deterministic_reconciler", sql=rec["sql"],
                    result_summary=f"{n_disc} discrepancy row(s)", thinking_steps=steps,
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

        sys_prompt = _build_system_prompt(req.timezone, req.session_id, execution_mode=exec_mode)
        user_msg = clean_question
        is_complex = bool(
            db_engine.staging_tables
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
        prior_turns = sessions.get_history(req.session_id)
        prior_sql = next((t.get("sql", "") for t in reversed(prior_turns) if t.get("sql")), "")

        for attempt in range(1, max(1, req.max_retries) + 2):
            yield step(f"Calling {primary} (attempt {attempt})…")
            try:
                res = await generate_with_failover(primary, sys_prompt, user_msg, temperature=0.0, max_tokens=max_tokens, task_hint=task_hint)
                last_exec = res
            except Exception as exc:
                if critic_fix_sql:
                    ok_cf, safe_cf, cols_cf, rows_cf, _ = db_engine.guardrail_and_execute(critic_fix_sql)
                    if ok_cf:
                        sql, cols, rows, mode = safe_cf, cols_cf, rows_cf, "HYBRID"
                        chat_resp = "Executed the verified query from the critic check:"
                        break
                err_msg = f"All providers failed: {exc}"
                yield step(err_msg)
                sessions.record_turn(
                    session_id=req.session_id, turn_index=turn_index, user_prompt=clean_question,
                    assistant_answer=err_msg, mode="CHAT_ONLY", executed_provider="none",
                    executed_model="none", error=err_msg, thinking_steps=steps,
                )
                yield sse("error", {"message": err_msg, "turn_index": turn_index})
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

            # Prevent stale echo when user challenges a prior DB answer, critic requested a SQL retry, or mode/reconcile forces SQL
            is_reconcile_or_staged = bool(
                target_staged and re.search(r"\b(compar|reconcil|discrepanc|diff|mismatch|missing|duplicate|verify|audit|report|staging)", clean_question, re.I)
            )
            force_sql_mode = exec_mode in ("hybrid", "sql_only") or is_reconcile_or_staged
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
                        "You MUST query the live DuckDB database (non-empty 'sql') to answer from current live data."
                    )
                    continue
                elif prior_sql and is_verification_challenge:
                    # Only a challenge to the previous answer may replay its SQL. Reusing it
                    # for a NEW question answered that older question instead (e.g. the user
                    # asked to update report values and got the previous 120-row listing).
                    yield step("No new SQL produced — re-showing the previous query this turn challenges…")
                    sql = prior_sql
                    mode = "SQL_ONLY" if exec_mode == "sql_only" else "HYBRID"

            if mode == "CHAT_ONLY" or not sql:
                mode = "CHAT_ONLY"
                yield step("Mode: CHAT_ONLY (no database query needed)")
                break

            if exec_mode == "sql_only":
                mode = "SQL_ONLY"
                chat_resp = ""
            else:
                mode = "HYBRID"

            yield step("Validating SQL AST + DuckDB EXPLAIN dry-run…")
            t0 = time.perf_counter()
            ok, safe_sql, cols, rows, err = db_engine.guardrail_and_execute(sql, allow_staging_ddl=True)
            exec_ms = round((time.perf_counter() - t0) * 1000, 1)
            sql = safe_sql

            if not ok:
                err_clean = strip_ansi(err)
                yield step(f"SQL/EXPLAIN error: {err_clean}")
                if attempt <= req.max_retries:
                    # ZERO-DATA: DuckDB errors can quote failing cell values, so only a
                    # value-redacted copy of the error may travel to the LLM.
                    user_msg = (
                        f"Original Question: {clean_question}\n"
                        f"Your SQL failed with error: {sanitize_error_text(err_clean)}\n"
                        "Fix the DuckDB SQL (never use FORMAT('FM999...', ...), use ROUND(val,2); for table/schema questions query information_schema.tables) and return valid JSON."
                    )
                    continue
                # Safe metadata fallback if user asked about tables/schema
                if re.search(r"\b(how many tables|list tables|tables in|current database)\b", clean_question, re.I):
                    fb_sql = (
                        "SELECT COUNT(*) AS table_count FROM information_schema.tables "
                        "WHERE table_catalog = 'prod' AND table_schema = 'main' AND table_type = 'BASE TABLE'"
                        if db_engine._has_prod
                        else "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_schema = 'main'"
                    )
                    ok_fb, safe_fb, cols_fb, rows_fb, _ = db_engine.guardrail_and_execute(fb_sql)
                    if ok_fb:
                        sql, cols, rows, mode = safe_fb, cols_fb, rows_fb, "HYBRID"
                        chat_resp = "Here is the exact table count from DuckDB's read-only metadata catalog:"
                        break
                chat_resp = (
                    f"Why the query didn't run: {err_clean}. "
                    "Workaround: Check the exact table/column names in the Schema panel (or ask 'List all tables' / 'Show net sales by region') and try again."
                )
                mode = "CHAT_ONLY"
                break

            yield step(f"Executed DuckDB query in {exec_ms} ms -> {len(rows)} row(s)")

            # Optional Critic pass (isolated — never stored in user turn history)
            if req.critic_enabled:
                yield step(f"Critic ({critic_spec}) verifying SQL & results…")
                c_sys = (
                    "You are a Power BI, DBMS & SQL Verification Critic. Verify if the SQL answers the user's question and matches the live schema/dates.\n"
                    'Reply ONLY JSON: {"verdict":"ACCEPT"|"RETRY","critique":"short reason","fix":"complete corrected DuckDB SELECT SQL query if RETRY else empty string"}'
                )
                # ZERO-DATA: the critic receives ONLY the question, the SQL, and schema DDL — never results.
                c_usr = (
                    f"Question: {clean_question}\n"
                    f"SQL: {sql}\n"
                    f"Schema (schema-only; no data values are available to any LLM):\n{db_engine.schema_ddl()}"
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
                empty_notice = (
                    "0 row(s) returned from DuckDB. The dates, categories, or IDs you filtered on "
                    "may fall outside the loaded data — check the exact column names in the Schema "
                    "panel, or widen the date range."
                )
                if not chat_resp or "0 row" not in chat_resp.lower():
                    chat_resp = empty_notice
            else:
                # The model only ever describes what the query WILL compute (it never sees
                # rows). This local reader states the actual finding from the rows already on
                # screen — arithmetic on this machine, so nothing extra leaves it.
                fact = interpret_results(clean_question, cols, rows)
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

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/catalog")
async def get_catalog():
    return {"models": CATALOG_MODELS, "settings": get_public_settings()}

@app.get("/api/telemetry")
async def get_telemetry():
    return {"ok": True}


@app.get("/api/settings")
async def api_get_settings():
    return get_public_settings()


@app.post("/api/settings")
async def api_save_settings(updates: dict[str, Any]):
    return save_settings(updates)


@app.post("/api/settings/test-all")
async def api_test_all():
    return {"results": await test_all_providers()}


@app.post("/api/session/clear")
async def api_clear_session(payload: dict[str, Any]):
    sid = str(payload.get("session_id", "default"))
    sessions.clear(sid)
    _LAST_RECONCILE_FP.pop(sid, None)
    return {"ok": True}


@app.get("/api/databases")
async def api_databases():
    return {"databases": db_engine.list_summary(), "staging": db_engine.list_staging_summary(), "schema": db_engine.schema}


@app.post("/api/databases/upload")
async def api_upload_db(files: list[UploadFile] = File(...)):
    for f in files:
        if not f.filename:
            continue
        name = Path(f.filename).name
        ext = Path(name).suffix.lower()
        if ext not in SUPPORTED_EXTS:
            raise HTTPException(400, f"Unsupported file: {name}")
        raw_bytes = await f.read()
        if ext in (".xlsx", ".xls", ".tsv"):
            ingest_file_to_staging(db_engine, raw_bytes, name)
        else:
            dest = UPLOADS_DIR / name
            if dest.exists():
                dest = UPLOADS_DIR / f"{Path(name).stem}_{int(time.time() * 1000)}{ext}"
            dest.write_bytes(raw_bytes)
            db_engine.attach_file(dest, display_name=name)
    return {"databases": db_engine.list_summary(), "schema": db_engine.schema, "staging": db_engine.list_staging_summary()}


@app.get("/api/staging")
async def api_list_staging():
    return {"staging": db_engine.list_staging_summary()}


@app.post("/api/staging/upload")
async def api_upload_staging(files: list[UploadFile] = File(...)):
    """Ingest Excel/CSV/TSV reports locally into staging.<table> (zero raw rows sent to LLM)."""
    loaded = []
    for f in files:
        if not f.filename:
            continue
        name = Path(f.filename).name
        raw_bytes = await f.read()
        info = ingest_file_to_staging(db_engine, raw_bytes, name)
        tbl = list(db_engine.staging_tables.keys())[-1]
        loaded.append({"filename": name, "table": f"staging.{tbl}", "table_name": tbl, "row_count": info["row_count"], "columns": info["columns"]})
    return {"loaded": loaded, "staging": db_engine.list_staging_summary(), "schema": db_engine.schema}


@app.get("/api/staging/{table_name}/inspect")
async def api_inspect_staging(
    table_name: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(2000, ge=1, le=5000),
):
    safe_tbl = re.sub(r"[^a-zA-Z0-9_]", "_", table_name).strip("_")
    if safe_tbl not in db_engine.staging_tables:
        raise HTTPException(404, f"Staged table staging.{table_name} not found")
    info = db_engine.staging_tables[safe_tbl]
    total_rows = int(info.get("row_count", 0))
    ok, _, cols, rows, err = db_engine.guardrail_and_execute(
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
async def api_promote_staging(table_name: str, payload: dict[str, Any] | None = None):
    target = (payload or {}).get("target_table")
    try:
        info = db_engine.promote_to_staging(table_name, target_table=target)
    except KeyError:
        raise HTTPException(404, f"Uploaded doc staging.{table_name} not found")
    return {"ok": True, "info": info, "staging": db_engine.list_staging_summary(), "schema": db_engine.schema}


@app.post("/api/staging/sql")
async def api_staging_sql(payload: dict[str, Any]):
    sql = str(payload.get("sql", "")).strip()
    if not sql:
        raise HTTPException(400, "SQL is required")
    ok, safe_sql, cols, rows, err = db_engine.guardrail_and_execute(sql, allow_staging_ddl=True)
    if not ok:
        raise HTTPException(400, err)
    return {
        "ok": True,
        "sql": safe_sql,
        "columns": cols,
        "rows": rows,
        "staging": db_engine.list_staging_summary(),
        "schema": db_engine.schema,
    }


@app.post("/api/ds/predict")
async def api_ds_predict(payload: dict[str, Any]):
    prompt = str(payload.get("prompt", "Predict next 14 days of net_sales")).strip()
    src = payload.get("source_table")
    res = run_ds_pipeline(db_engine, prompt, source_table=src)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "DS pipeline failed"))
    res["staging"] = db_engine.list_staging_summary()
    return res


@app.delete("/api/staging/{table_name}")
async def api_delete_staging(table_name: str):
    try:
        db_engine.drop_staging_table(table_name)
    except KeyError:
        raise HTTPException(404, f"Staged table {table_name} not found")
    return {"staging": db_engine.list_staging_summary(), "schema": db_engine.schema}


@app.delete("/api/staging")
async def api_clear_staging():
    db_engine.clear_staging_tables()
    return {"staging": db_engine.list_staging_summary(), "schema": db_engine.schema}


@app.delete("/api/databases/{db_id}")
async def api_delete_db(db_id: str):
    try:
        db_engine.remove_db(db_id)
    except KeyError:
        raise HTTPException(404, f"Database {db_id} not found")
    return {"databases": db_engine.list_summary(), "schema": db_engine.schema}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=False)
