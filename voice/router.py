"""FastAPI router for the isolated Voice Analyst layer (/api/voice/*)."""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, AsyncIterator

import sqlglot
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlglot import exp

from voice.cache import SemanticSQLCache
from voice.explainer import (
    annotate_sql_lines,
    build_explanation_prompts,
    build_local_explanation,
    extract_complete_sentences,
)
from voice.gateway import ModelGateway
from voice.narrator import narrate_results
from voice.privacy import (
    TTS_SCOPE_SCHEMA_ONLY,
    redact_log_text,
    sanitize_db_error,
)
from voice.stt import detect_language, stt_capabilities, transcribe_audio
from voice.stt_corrector import correct_transcript_with_schema
from voice.tts import (
    get_cached_fillers,
    synthesize_speech,
    tts_capabilities,
    warm_filler_cache,
)

router = APIRouter(prefix="/api/voice", tags=["voice"])

gateway = ModelGateway()
sql_cache = SemanticSQLCache()
_ACTIVE_CANCELS: dict[str, asyncio.Event] = {}


class VoiceAskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=16000)
    session_id: str = Field(default="voice_default", max_length=128)
    model_id: str = Field(default="auto", max_length=128)
    tts_engine: str = Field(default="auto", max_length=32)
    lang: str = Field(default="auto", max_length=16)
    detail_level: str = Field(default="standard", max_length=32)
    prior_sql: str = Field(default="", max_length=16000)
    is_correction: bool = False
    timezone: str = Field(default="Asia/Qatar", max_length=64)
    local_only: bool = False
    stt_ms: float = 0.0


class VoiceTTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=8000)
    lang: str = Field(default="en", max_length=16)
    scope: str = Field(default=TTS_SCOPE_SCHEMA_ONLY, max_length=32)
    tts_engine: str = Field(default="auto", max_length=32)
    local_only: bool = False


class VoiceCancelRequest(BaseModel):
    session_id: str = Field(default="voice_default", max_length=128)


class VoiceToggleRequest(BaseModel):
    enabled: bool


def _extract_grounding(sql: str, semantics: dict[str, Any] | None = None) -> dict[str, list[str]]:
    tables: list[str] = []
    columns: list[str] = []
    if not (sql or "").strip():
        return {"tables": tables, "columns": columns}
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
        for t in tree.find_all(exp.Table):
            name = (t.name or "").strip()
            if name and name not in tables:
                tables.append(name)
        for c in tree.find_all(exp.Column):
            name = (c.name or "").strip()
            if name and name not in columns:
                columns.append(name)
    except Exception:
        pass
    return {"tables": tables[:8], "columns": columns[:12]}


def _load_semantics() -> dict[str, Any]:
    try:
        import schema_pack

        pack = schema_pack.load_pack()
        return pack.semantics if pack else {}
    except Exception:
        return {}


def _extract_sql_from_text(text: str) -> str:
    m = re.search(r"```sql\s*([\s\S]+?)```", text or "", re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m2 = re.search(r"\b(WITH\b[\s\S]+|SELECT\b[\s\S]+)", text or "", re.IGNORECASE)
    if m2:
        return m2.group(1).strip().rstrip(";")
    return ""


def _resolve_lang(question: str, requested_lang: str) -> str:
    if requested_lang in ("en", "ar"):
        return requested_lang
    return detect_language(question, fallback="en")


def _voice_rate_limit(request: Request, scope: str, limit: int) -> None:
    """Per-client-IP rate limit for voice endpoints (they call paid models and TTS)."""
    import app as main_app

    main_app._enforce_rate_limit(
        f"voice:{scope}:{main_app._client_ip(request)}", limit=limit, window_seconds=60
    )


def voice_model_to_provider_spec(model_id: str) -> str:
    """Translate a Voice UI model id to the main router's provider:model spec.

    Every selected voice model then runs through the same schema-checked pipeline
    as the text console (RAG rules, write block, schema pack validation).
    An empty string means "use the server's primary model".
    """
    if not model_id or model_id == "auto":
        return ""
    for spec in gateway._models:
        if spec.id == model_id:
            if spec.provider == "ollama":
                return ""
            return f"{spec.provider}:{spec.model_id}"
    return ""


async def _run_voice_sql_pipeline(req: VoiceAskRequest, request: Request) -> dict[str, Any]:
    """Reuse existing app._collect_chat_result + full RAG rules + schema-aware STT correction."""
    import app as main_app
    import schema_pack

    user = await main_app.get_current_user(request)
    uid = str(user["id"]) if user else None
    eng = main_app._resolve_engine(user)
    semantics = _load_semantics()

    corrected_q, stt_corrections = correct_transcript_with_schema(
        req.question, semantics=semantics, engine_schema=eng.schema
    )
    lang = _resolve_lang(corrected_q, req.lang)
    t_llm0 = time.perf_counter()
    sql = ""
    chat_response = ""
    mode = "HYBRID"
    columns: list[str] = []
    rows: list[list[Any]] = []
    chart: dict[str, Any] | None = None
    exec_ms = 0.0
    from_cache = False
    model_used = req.model_id
    switches: list[dict[str, Any]] = []
    all_unavailable = False

    # 1. Run the accuracy-first text-to-SQL pipeline (same RAG, schema checks and
    #    write block as the console) for every model the user picked.
    if not req.local_only:
        try:
            chat_question = corrected_q
            if req.is_correction and req.prior_sql:
                chat_question = (
                    f"Previous SQL:\n{req.prior_sql}\n\n"
                    f"User correction: {corrected_q}\n"
                    "Revise the SQL for this correction."
                )
            provider_spec = voice_model_to_provider_spec(req.model_id)
            chat_req = main_app.ChatRequest(
                question=chat_question,
                session_id=req.session_id,
                timezone=req.timezone,
                execution_mode="auto",
                model=provider_spec or None,
            )
            res = await main_app._collect_chat_result(chat_req, user=user, client_ip="")
            mode = str(res.get("mode") or "HYBRID").upper()
            chat_response = str(res.get("chat_response") or "").strip()
            candidate_sql = str(res.get("sql") or "").strip()
            model_used = str(res.get("executed_spec") or res.get("executed_model") or req.model_id)
            if candidate_sql and mode in ("HYBRID", "SQL_ONLY"):
                sql = candidate_sql
                columns = list(res.get("columns") or [])
                rows = list(res.get("rows") or [])
                chart = res.get("chart")
                exec_ms = float(res.get("exec_ms") or 0.0)
            else:
                # CHAT_ONLY can still carry a rejected SQL text (for example a write
                # statement caught by the schema checker). Never show or speak it.
                sql = ""
        except Exception:
            sql = ""
            chat_response = ""
            mode = "HYBRID"

    # 2. Fallback when the main pipeline itself failed: full app._build_system_prompt
    if not sql and mode != "CHAT_ONLY" and not chat_response:
        try:
            pack = schema_pack.load_pack()
        except Exception:
            pack = None
        sys_sql = main_app._build_system_prompt(
            req.timezone, req.session_id, "hybrid", engine=eng, user_id=uid, pack=pack
        )
        usr_sql = corrected_q
        if req.is_correction and req.prior_sql:
            usr_sql = f"Previous SQL:\n{req.prior_sql}\n\nUser correction: {corrected_q}\nReturn JSON with revised SQL."

        try:
            gw_res = await gateway.complete_with_fallback(
                req.model_id, sys_sql, usr_sql, temperature=0.1, max_tokens=900
            )
            switches.extend(gw_res.get("switches") or [])
            model_used = str(gw_res.get("label") or gw_res.get("model_id") or req.model_id)
            raw_txt = gw_res.get("text") or ""
            parsed = main_app._parse_json_response(raw_txt)
            sql = str(parsed.get("sql") or "").strip() or _extract_sql_from_text(raw_txt)
            chat_response = str(parsed.get("chat_response") or "").strip()
            if sql:
                t_sql0 = time.perf_counter()
                ok, err, cols, rws, _ = eng.guardrail_and_execute(sql)
                exec_ms = round((time.perf_counter() - t_sql0) * 1000.0, 1)
                if ok:
                    columns, rows = cols, rws
                else:
                    known_cols = [
                        c.get("name") if isinstance(c, dict) else str(c)
                        for col_list in (eng.schema or {}).values()
                        for c in (col_list or [])
                    ]
                    san_err = sanitize_db_error(
                        err, known_tables=list((eng.schema or {}).keys()), known_columns=known_cols
                    )
                    retry_usr = f"{usr_sql}\n\nPrevious SQL failed validation ({san_err}). Fix the SQL."
                    gw_retry = await gateway.complete_with_fallback(
                        "auto", sys_sql, retry_usr, temperature=0.1, max_tokens=900
                    )
                    switches.extend(gw_retry.get("switches") or [])
                    raw2 = gw_retry.get("text") or ""
                    p2 = main_app._parse_json_response(raw2)
                    sql2 = str(p2.get("sql") or "").strip() or _extract_sql_from_text(raw2)
                    if sql2:
                        ok2, _, cols2, rws2, _ = eng.guardrail_and_execute(sql2)
                        if ok2:
                            sql, columns, rows = sql2, cols2, rws2
                        else:
                            sql = ""
        except Exception:
            sql = ""

    if not sql and chat_response and mode != "CHAT_ONLY":
        mode = "CHAT_ONLY"

    # 3. Last-resort chain: (a) semantic cache -> (b) honest bilingual unavailable message
    if not sql and mode != "CHAT_ONLY":
        cached = sql_cache.lookup(corrected_q)
        if cached:
            sql = cached["sql"]
            from_cache = True
            ok, _, cols, rws, _ = eng.guardrail_and_execute(sql)
            if ok:
                columns, rows = cols, rws
            else:
                sql = ""
                from_cache = False
                all_unavailable = True
        else:
            all_unavailable = True

    llm_ms = round((time.perf_counter() - t_llm0) * 1000.0, 1)
    if sql and not from_cache:
        sql_cache.put(corrected_q, sql, lang=lang)

    grounding = _extract_grounding(sql, semantics)
    annotations = annotate_sql_lines(sql, semantics, lang=lang) if sql else []
    did_execute = bool(columns) or exec_ms > 0.0
    narration = (
        narrate_results(columns, rows, question=corrected_q, lang=lang)
        if (sql and did_execute)
        else {"text": "", "scope": "contains_data", "row_count": 0}
    )
    return {
        "lang": lang,
        "mode": mode,
        "corrected_question": corrected_q,
        "stt_corrections": stt_corrections,
        "chat_response": chat_response,
        "sql": sql,
        "sql_annotations": annotations,
        "grounding": grounding,
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "executed": did_execute,
        "chart": chart,
        "narration": narration,
        "from_cache": from_cache,
        "all_unavailable": all_unavailable,
        "model_used": model_used,
        "switches": switches,
        "semantics": semantics,
        "latencies": {
            "stt_ms": round(req.stt_ms, 1),
            "llm_ms": llm_ms,
            "sql_ms": round(exec_ms, 1),
        },
    }


@router.get("/models")
async def get_voice_models() -> JSONResponse:
    return JSONResponse({
        "models": gateway.list_models_status(),
        "stt": stt_capabilities(),
        "tts": tts_capabilities(),
    })


@router.post("/models/{model_id}/toggle")
async def toggle_voice_model(model_id: str, body: VoiceToggleRequest) -> JSONResponse:
    ok = gateway.set_enabled(model_id, body.enabled)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Unknown model_id: {model_id}")
    return JSONResponse({"ok": True, "models": gateway.list_models_status()})


@router.post("/stt")
async def voice_stt(
    request: Request,
    audio: UploadFile = File(...),
    lang: str = Form(default="auto"),
    local_only: bool = Form(default=False),
) -> JSONResponse:
    _voice_rate_limit(request, "stt", 30)
    raw = await audio.read(25 * 1024 * 1024)
    res = await transcribe_audio(
        raw,
        filename=audio.filename or "audio.webm",
        language_hint=lang,
        local_only=local_only,
    )
    return JSONResponse(res)


@router.post("/tts")
async def voice_tts(req: VoiceTTSRequest, request: Request) -> JSONResponse:
    _voice_rate_limit(request, "tts", 60)
    t0 = time.perf_counter()
    res = await synthesize_speech(
        req.text,
        lang=_resolve_lang(req.text, req.lang),
        scope=req.scope,
        local_only=req.local_only,
        preferred_engine=req.tts_engine,
    )
    res["tts_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    return JSONResponse(res)


@router.get("/fillers")
async def voice_fillers(lang: str = "en") -> JSONResponse:
    await warm_filler_cache()
    return JSONResponse({"lang": lang, "fillers": get_cached_fillers(lang if lang in ("en", "ar") else "en")})


@router.post("/cancel")
async def voice_cancel(req: VoiceCancelRequest) -> JSONResponse:
    ev = _ACTIVE_CANCELS.get(req.session_id)
    if ev:
        ev.set()
    return JSONResponse({"ok": True, "cancelled": bool(ev)})


@router.post("/ask")
async def voice_ask(req: VoiceAskRequest, request: Request) -> JSONResponse:
    _voice_rate_limit(request, "ask", 30)
    pipe = await _run_voice_sql_pipeline(req, request)
    lang = pipe["lang"]
    explanation = ""
    if pipe["all_unavailable"]:
        explanation = (
            "جميع نماذج الذكاء الاصطناعي غير متاحة مؤقتاً. يرجى المحاولة لاحقاً أو استخدام مربع النص."
            if lang == "ar"
            else "All language models are temporarily unavailable. Please try again shortly or use the text input."
        )
    elif pipe.get("mode") == "CHAT_ONLY" and pipe.get("chat_response"):
        explanation = pipe["chat_response"]
    elif pipe["sql"]:
        corrected_q = pipe.get("corrected_question", req.question)
        if not pipe.get("executed", False):
            # No database was attached, so no results exist. Reuse the main model's own
            # schema-only chat_response verbatim so the spoken answer matches the
            # console answer exactly (no second LLM, no invented figures). Fall back
            # to the deterministic local explanation only if the main answer is empty.
            chat_resp = str(pipe.get("chat_response") or "").strip()
            if chat_resp:
                explanation = chat_resp
            else:
                explanation = build_local_explanation(
                    pipe["sql"], pipe["semantics"], lang=lang,
                    question=corrected_q, executed=False,
                )
        else:
            sys_p, usr_p = build_explanation_prompts(
                question=corrected_q,
                sql=pipe["sql"],
                lang=lang,
                detail_level=req.detail_level,
                semantics=pipe["semantics"],
                prior_sql=req.prior_sql if req.is_correction else "",
                correction=corrected_q if req.is_correction else "",
                executed=True,
            )
            try:
                exp_res = await gateway.complete_with_fallback(
                    req.model_id, sys_p, usr_p, temperature=0.2, max_tokens=600
                )
                explanation = (exp_res.get("text") or "").strip()
                pipe["switches"].extend(exp_res.get("switches") or [])
            except Exception:
                explanation = build_local_explanation(
                    pipe["sql"], pipe["semantics"], lang=lang,
                    question=corrected_q, executed=True,
                )
            if not explanation:
                explanation = build_local_explanation(
                    pipe["sql"], pipe["semantics"], lang=lang,
                    question=corrected_q, executed=True,
                )

    if pipe["from_cache"]:
        prefix = "(من الذاكرة المؤقتة) " if lang == "ar" else "(From cache) "
        explanation = prefix + explanation

    return JSONResponse({
        "lang": lang,
        "mode": pipe["mode"],
        "corrected_question": pipe.get("corrected_question", req.question),
        "stt_corrections": pipe.get("stt_corrections", []),
        "sql": pipe["sql"],
        "chat_response": pipe["chat_response"],
        "sql_annotations": pipe["sql_annotations"],
        "grounding": pipe["grounding"],
        "columns": pipe["columns"],
        "rows": pipe["rows"],
        "row_count": pipe["row_count"],
        "chart": pipe["chart"],
        "explanation": explanation,
        "narration": pipe["narration"],
        "from_cache": pipe["from_cache"],
        "all_unavailable": pipe["all_unavailable"],
        "model_used": pipe["model_used"],
        "switches": pipe["switches"],
        "latencies": pipe["latencies"],
    })


@router.post("/stream")
async def voice_stream(req: VoiceAskRequest, request: Request) -> StreamingResponse:
    """SSE stream: grounding/SQL/results first, then sentence-streamed formal explanation + TTS."""
    _voice_rate_limit(request, "stream", 30)
    cancel_ev = asyncio.Event()
    _ACTIVE_CANCELS[req.session_id] = cancel_ev

    async def _gen() -> AsyncIterator[str]:
        def _sse(event: str, data: Any) -> str:
            return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"

        try:
            sql_task = asyncio.create_task(_run_voice_sql_pipeline(req, request))
            init_lang = _resolve_lang(req.question, req.lang)

            # Live-call coordination: play a natural filler only if primary LLM takes > 1.2s
            if not sql_task.done() and not cancel_ev.is_set():
                try:
                    await asyncio.wait_for(asyncio.shield(sql_task), timeout=1.2)
                except asyncio.TimeoutError:
                    if not cancel_ev.is_set():
                        fillers = get_cached_fillers(init_lang)
                        f_item = fillers[0] if fillers else {"text": "Let me check that for you.", "scope": TTS_SCOPE_SCHEMA_ONLY}
                        yield _sse("hold_filler", {"text": f_item["text"], "lang": init_lang, "scope": TTS_SCOPE_SCHEMA_ONLY, "tts": f_item})

            if cancel_ev.is_set():
                sql_task.cancel()
                yield _sse("cancelled", {"reason": "barge_in"})
                return

            pipe = await sql_task
            lang = pipe["lang"]
            for sw in pipe["switches"]:
                yield _sse("switch", sw)

            yield _sse("sql_result", {
                "lang": lang,
                "corrected_question": pipe.get("corrected_question", req.question),
                "stt_corrections": pipe.get("stt_corrections", []),
                "chat_response": pipe.get("chat_response", ""),
                "sql": pipe["sql"],
                "sql_annotations": pipe["sql_annotations"],
                "grounding": pipe["grounding"],
                "columns": pipe["columns"],
                "rows": pipe["rows"],
                "row_count": pipe["row_count"],
                "executed": pipe.get("executed", False),
                "chart": pipe["chart"],
                "from_cache": pipe["from_cache"],
                "all_unavailable": pipe["all_unavailable"],
                "model_used": pipe["model_used"],
                "latencies": pipe["latencies"],
            })

            if pipe["all_unavailable"]:
                msg = (
                    "جميع نماذج الذكاء الاصطناعي غير متاحة مؤقتاً. يرجى المحاولة لاحقاً أو استخدام مربع النص."
                    if lang == "ar"
                    else "All language models are temporarily unavailable. Please try again shortly or use the text input."
                )
                tts_info = await synthesize_speech(
                    msg, lang=lang, scope=TTS_SCOPE_SCHEMA_ONLY, local_only=req.local_only, preferred_engine=req.tts_engine
                )
                yield _sse("sentence", {"text": msg, "lang": lang, "scope": TTS_SCOPE_SCHEMA_ONLY, "tts": tts_info})
                yield _sse("done", {"latencies": pipe["latencies"]})
                return

            if pipe.get("mode") == "CHAT_ONLY" and pipe.get("chat_response"):
                tts_info = await synthesize_speech(
                    pipe["chat_response"], lang=lang, scope=TTS_SCOPE_SCHEMA_ONLY, local_only=req.local_only, preferred_engine=req.tts_engine
                )
                yield _sse("sentence", {"text": pipe["chat_response"], "lang": lang, "scope": TTS_SCOPE_SCHEMA_ONLY, "tts": tts_info})
                yield _sse("done", {"latencies": pipe["latencies"]})
                return

            if pipe["sql"]:
                t_tts0 = time.perf_counter()
                first_tts_ms: float | None = None
                buf = ""
                explained_any = False
                corrected_q = pipe.get("corrected_question", req.question)
                if not pipe.get("executed", False):
                    # No database attached: reuse the main model's own schema-only
                    # chat_response so the spoken answer matches the console answer
                    # exactly. No second LLM call, so no figures can be invented.
                    # Fall back to the deterministic local explanation only if empty.
                    chat_resp = str(pipe.get("chat_response") or "").strip()
                    if chat_resp:
                        fallback_line = chat_resp
                    else:
                        fallback_line = build_local_explanation(
                            pipe["sql"], pipe["semantics"], lang=lang,
                            question=corrected_q, executed=False,
                        )
                    if fallback_line and not cancel_ev.is_set():
                        tts_info = await synthesize_speech(
                            fallback_line, lang=lang, scope=TTS_SCOPE_SCHEMA_ONLY,
                            local_only=req.local_only, preferred_engine=req.tts_engine,
                        )
                        first_tts_ms = round((time.perf_counter() - t_tts0) * 1000.0, 1)
                        explained_any = True
                        yield _sse("sentence", {"text": fallback_line, "lang": lang, "scope": TTS_SCOPE_SCHEMA_ONLY, "tts": tts_info})
                else:
                    sys_p, usr_p = build_explanation_prompts(
                        question=corrected_q,
                        sql=pipe["sql"],
                        lang=lang,
                        detail_level=req.detail_level,
                        semantics=pipe["semantics"],
                        prior_sql=req.prior_sql if req.is_correction else "",
                        correction=corrected_q if req.is_correction else "",
                        executed=True,
                    )
                    try:
                        async for ev in gateway.stream_with_fallback(
                            req.model_id,
                            sys_p,
                            usr_p,
                            temperature=0.35,
                            max_tokens=260,
                            cancel_event=cancel_ev,
                        ):
                            if cancel_ev.is_set():
                                yield _sse("cancelled", {"reason": "barge_in"})
                                return
                            if ev["type"] == "switch":
                                yield _sse("switch", ev)
                            elif ev["type"] == "token":
                                buf += ev["text"]
                                sents, buf = extract_complete_sentences(buf)
                                for s in sents:
                                    explained_any = True
                                    tts_info = await synthesize_speech(
                                        s, lang=lang, scope=TTS_SCOPE_SCHEMA_ONLY, local_only=req.local_only, preferred_engine=req.tts_engine
                                    )
                                    if first_tts_ms is None:
                                        first_tts_ms = round((time.perf_counter() - t_tts0) * 1000.0, 1)
                                    yield _sse("sentence", {"text": s, "lang": lang, "scope": TTS_SCOPE_SCHEMA_ONLY, "tts": tts_info})
                        if buf.strip() and not cancel_ev.is_set():
                            explained_any = True
                            tts_info = await synthesize_speech(
                                buf.strip(), lang=lang, scope=TTS_SCOPE_SCHEMA_ONLY, local_only=req.local_only, preferred_engine=req.tts_engine
                            )
                            if first_tts_ms is None:
                                first_tts_ms = round((time.perf_counter() - t_tts0) * 1000.0, 1)
                            yield _sse("sentence", {"text": buf.strip(), "lang": lang, "scope": TTS_SCOPE_SCHEMA_ONLY, "tts": tts_info})
                    except Exception as exc:
                        yield _sse("warning", {"message": redact_log_text(str(exc))[:120]})

                    # Never leave the explanation empty or vague: use a short local schema-only sentence.
                    if not explained_any and not cancel_ev.is_set():
                        fallback_line = build_local_explanation(
                            pipe["sql"], pipe["semantics"], lang=lang,
                            question=corrected_q, executed=True,
                        )
                        if fallback_line:
                            tts_info = await synthesize_speech(
                                fallback_line, lang=lang, scope=TTS_SCOPE_SCHEMA_ONLY,
                                local_only=req.local_only, preferred_engine=req.tts_engine,
                            )
                            if first_tts_ms is None:
                                first_tts_ms = round((time.perf_counter() - t_tts0) * 1000.0, 1)
                            yield _sse("sentence", {"text": fallback_line, "lang": lang, "scope": TTS_SCOPE_SCHEMA_ONLY, "tts": tts_info})

                # Emit deterministic contains_data narration (local TTS only!)
                if pipe["narration"]["text"] and not cancel_ev.is_set():
                    nar_tts = await synthesize_speech(
                        pipe["narration"]["text"],
                        lang=lang,
                        scope=pipe["narration"]["scope"],
                        local_only=True,
                    )
                    yield _sse("narration", {
                        "text": pipe["narration"]["text"],
                        "lang": lang,
                        "scope": pipe["narration"]["scope"],
                        "tts": nar_tts,
                    })
                pipe["latencies"]["tts_ms"] = first_tts_ms or 0.0
                yield _sse("done", {"latencies": pipe["latencies"]})
        finally:
            _ACTIVE_CANCELS.pop(req.session_id, None)

    return StreamingResponse(_gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@router.post("/vapi-webhook")
async def vapi_webhook(request: Request) -> JSONResponse:
    """Optional Vapi tool-call bridge using the same schema-only RAG pipeline."""
    body = await request.json()
    msg = body.get("message") or {}
    q = str(msg.get("transcript") or body.get("question") or "").strip()
    if not q:
        return JSONResponse({"ok": False, "error": "No transcript/question provided."})
    req = VoiceAskRequest(question=q, session_id="vapi_call")
    pipe = await _run_voice_sql_pipeline(req, request)
    return JSONResponse({
        "ok": True,
        "sql": pipe["sql"],
        "narration": pipe["narration"]["text"],
        "row_count": pipe["row_count"],
    })


@router.post("/health-check")
async def voice_health_check(request: Request) -> JSONResponse:
    """Test each configured model, STT engine, and TTS engine and return green/red statuses."""
    _voice_rate_limit(request, "health", 10)
    tasks = [gateway.ping_model(m) for m in gateway._models]
    model_results = await asyncio.gather(*tasks)
    return JSONResponse({
        "models": model_results,
        "stt": stt_capabilities(),
        "tts": tts_capabilities(),
    })
