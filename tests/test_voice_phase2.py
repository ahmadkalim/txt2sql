"""Phase 2 tests: STT/TTS routing, privacy enforcement, fillers, and FastAPI voice endpoints."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as main_app
from voice.privacy import TTS_SCOPE_CONTAINS_DATA, TTS_SCOPE_SCHEMA_ONLY
from voice.stt import detect_language
from voice.tts import get_cached_fillers, synthesize_speech


def test_detect_language_en_and_ar() -> None:
    assert detect_language("Show me top branches by sales") == "en"
    assert detect_language("أعطني أعلى الفروع مبيعاً") == "ar"


def test_tts_contains_data_never_uses_edge_tts() -> None:
    """Even if edge_tts or elevenlabs are available, contains_data must NEVER invoke them."""
    with patch("voice.tts._synth_edge_tts", new_callable=AsyncMock) as mock_edge, \
         patch("voice.tts._synth_elevenlabs", new_callable=AsyncMock) as mock_el, \
         patch("voice.tts._synth_piper", new_callable=AsyncMock, return_value=None):
        res = asyncio.run(synthesize_speech("Total sales are 42,000.", lang="en", scope=TTS_SCOPE_CONTAINS_DATA))
        mock_edge.assert_not_called()
        mock_el.assert_not_called()
        assert res["mode"] == "os_voice_only"
        assert res["scope"] == TTS_SCOPE_CONTAINS_DATA


def test_tts_schema_only_allows_edge_tts() -> None:
    with patch("voice.tts._synth_piper", new_callable=AsyncMock, return_value=None), \
         patch("voice.tts._synth_elevenlabs", new_callable=AsyncMock, return_value=None), \
         patch("voice.tts._synth_edge_tts", new_callable=AsyncMock, return_value=b"MP3BYTES") as mock_edge:
        res = asyncio.run(synthesize_speech("This query groups sales by branch.", lang="en", scope=TTS_SCOPE_SCHEMA_ONLY))
        mock_edge.assert_called_once()
        assert res["mode"] == "audio"
        assert res["engine"] == "edge_tts"


def test_voice_api_models_and_fillers() -> None:
    client = TestClient(main_app.app)
    r = client.get("/api/voice/models")
    assert r.status_code == 200
    data = r.json()
    assert "models" in data and len(data["models"]) >= 5
    assert "stt" in data and "tts" in data

    rf = client.get("/api/voice/fillers?lang=ar")
    assert rf.status_code == 200
    fillers = rf.json()["fillers"]
    assert len(fillers) >= 4
    assert len(get_cached_fillers("en")) >= 4


def test_voice_health_check_and_model_toggle() -> None:
    client = TestClient(main_app.app)
    # Toggle top model off and back on
    r_off = client.post("/api/voice/models/gemini_flash/toggle", json={"enabled": False})
    assert r_off.status_code == 200
    models_off = {m["id"]: m for m in r_off.json()["models"]}
    assert models_off["gemini_flash"]["enabled"] is False

    r_on = client.post("/api/voice/models/gemini_flash/toggle", json={"enabled": True})
    assert r_on.status_code == 200
    models_on = {m["id"]: m for m in r_on.json()["models"]}
    assert models_on["gemini_flash"]["enabled"] is True

    # Health check endpoint
    with patch("voice.gateway.ModelGateway.ping_model", new_callable=AsyncMock) as mock_ping:
        mock_ping.return_value = {"id": "gemini_flash", "label": "Google Gemini 2.5 Flash", "ok": True, "status": "healthy", "latency_ms": 12.0}
        rh = client.post("/api/voice/health-check")
        assert rh.status_code == 200
        body = rh.json()
        assert "models" in body and "stt" in body and "tts" in body


def test_schema_aware_stt_corrector_and_list_narration() -> None:
    from voice.narrator import narrate_results
    from voice.stt_corrector import correct_transcript_with_schema

    semantics = {
        "tables": {
            "dim_branch": {"columns": {"area_manager": "Regional manager name", "branch_name": "Branch"}},
            "dim_customer": {"columns": {"loyalty_tier": "Customer tier"}},
        }
    }
    fixed, corr = correct_transcript_with_schema(
        "what are the names of aria manager and royalty tier",
        semantics=semantics,
    )
    assert "area manager" in fixed
    assert "loyalty tier" in fixed
    assert len(corr) == 2

    # Text-only list narration (area managers)
    nar = narrate_results(
        ["area_manager"],
        [["Ahmed"], ["Sara"], ["Omar"]],
        question="what are the names of area managers",
        lang="en",
    )
    assert nar["scope"] == TTS_SCOPE_CONTAINS_DATA
    assert "Ahmed, Sara, and Omar" in nar["text"]

    # Zero-row helpful explanation
    zero = narrate_results(["area_manager"], [], question="area managers", lang="en")
    assert "nothing matches" in zero["text"]

    # Executive narration is natural, uses full number words, and never says "row" counts
    en = narrate_results(
        ["branch_name", "net_sales"],
        [["Kulud Vendome", 1200000.0], ["Al Azizia", 800000.0], ["Salwa", 400000.0]],
        question="net sales by branch",
        lang="en",
    )
    assert en["scope"] == TTS_SCOPE_CONTAINS_DATA
    assert "1.2 million" in en["text"] and "800 thousand" in en["text"]
    assert "The query returned" not in en["text"] and "rows" not in en["text"]
    ar = narrate_results(
        ["branch_name", "net_sales"],
        [["Kulud Vendome", 1200000.0], ["Al Azizia", 800000.0], ["Salwa", 400000.0]],
        question="صافي المبيعات حسب الفرع",
        lang="ar",
    )
    assert "مليون" in ar["text"] and "الصدارة" in ar["text"]

    # Deterministic local explanation fallback is never vague
    from voice.explainer import build_local_explanation

    local_en = build_local_explanation(
        "SELECT BranchName, SUM(Net) FROM BI_DSR_Analytics WHERE IsDeleted = 0 GROUP BY BranchName",
        semantics=None,
        lang="en",
    )
    assert "sales records" in local_en and "grouped by branch" in local_en.lower()
    assert "No database is connected" in local_en
    local_ratio = build_local_explanation(
        "SELECT ROUND(SUM(CASE WHEN Net > 0 THEN Net ELSE 0 END) / "
        "NULLIF(ABS(SUM(CASE WHEN Net < 0 THEN Net ELSE 0 END)), 0), 2) AS SalesToReturnRatio "
        "FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BranchCode = '103'",
        semantics=None,
        lang="en",
        executed=False,
    )
    assert "sales to return ratio" in local_ratio
    assert "branch 103" in local_ratio
    assert "No database is connected" in local_ratio
    assert "2.0" not in local_ratio
    local_ar = build_local_explanation(
        "SELECT BranchName, SUM(Net) FROM BI_DSR_Analytics GROUP BY BranchName",
        semantics=None,
        lang="ar",
    )
    assert "سجلات المبيعات" in local_ar and "مجمّعة" in local_ar
    assert "لا توجد قاعدة بيانات متصلة" in local_ar


def test_schema_fuzzy_stt_repairs_real_schema_terms() -> None:
    import schema_pack
    from voice.stt_corrector import correct_transcript_with_schema

    semantics = schema_pack.load_pack().semantics
    fixed, corr = correct_transcript_with_schema(
        "show total sells and in voice number by brunch name", semantics=semantics
    )
    assert "sales" in fixed
    assert "invoice number" in fixed
    assert "branch name" in fixed
    assert len(corr) >= 3

    # Split/merged words, branch names, and phonetic confusions
    fixed2, _ = correct_transcript_with_schema(
        "branchname and business data for coolud vendom", semantics=semantics
    )
    assert "branch name" in fixed2
    assert "business date" in fixed2
    assert "kulud vendome" in fixed2

    # "sales" heard as "cell"/"cells"/"sell" is repaired and never mapped to a branch
    fixed3, corr3 = correct_transcript_with_schema(
        "show total cells yesterday and cell count by branch", semantics=semantics
    )
    assert "sales" in fixed3 and "cell" not in fixed3
    assert fixed3 == "show total sales yesterday and sales count by branch"
    assert len(corr3) == 2
    fixed4, _ = correct_transcript_with_schema(
        "total sell for kulud", semantics=semantics
    )
    assert fixed4.startswith("total sales for")
    assert "sales" in correct_transcript_with_schema(
        "total sales yesterday", semantics=semantics
    )[0]

    # Protected common words and Arabic transcripts are never changed
    plain, plain_corr = correct_transcript_with_schema(
        "show me sales data by branch", semantics=semantics
    )
    assert plain == "show me sales data by branch"
    assert plain_corr == []
    arabic = "أعطني أعلى الفروع مبيعاً"
    fixed_ar, corr_ar = correct_transcript_with_schema(arabic, semantics=semantics)
    assert fixed_ar == arabic
    assert corr_ar == []


def test_no_database_voice_explanation_never_calls_llm() -> None:
    """When the query is not run, the voice explanation is local and cannot invent figures."""
    from starlette.requests import Request

    from voice.router import VoiceAskRequest, _run_voice_sql_pipeline

    fake = AsyncMock(return_value={
        "mode": "HYBRID",
        "chat_response": "No database is connected, so this SQL is not run here.",
        "sql": "SELECT BranchCode, SUM(Net) AS TotalSales FROM BI_DSR_Analytics WHERE BranchCode = '103' GROUP BY BranchCode",
        "columns": [],
        "rows": [],
        "exec_ms": 0.0,
        "executed_spec": "gemini:gemini-2.5-flash",
    })
    req = VoiceAskRequest(question="total sales for branch 103", lang="en")
    http_req = Request({
        "type": "http", "method": "POST", "path": "/api/voice/stream", "headers": [],
        "query_string": b"", "client": ("127.0.0.1", 1234), "server": ("testserver", 80),
    })
    with patch("app.get_current_user", new=AsyncMock(return_value={"id": "test-user", "role": "admin"})), \
         patch("app._collect_chat_result", new=fake), \
         patch("voice.router.gateway.complete_with_fallback", new_callable=AsyncMock) as mock_gw, \
         patch("voice.router.gateway.stream_with_fallback", new_callable=AsyncMock) as mock_stream:
        data = asyncio.run(_run_voice_sql_pipeline(req, http_req))
        assert data["executed"] is False
        assert data["sql"]
        mock_gw.assert_not_called()
        mock_stream.assert_not_called()


def test_no_database_stream_speaks_local_explanation() -> None:
    """The SSE stream emits a spoken explanation even with no database attached."""
    from starlette.requests import Request

    from voice.router import VoiceAskRequest, voice_stream

    fake = AsyncMock(return_value={
        "mode": "HYBRID",
        "chat_response": "No database is connected, so this SQL is not run here.",
        "sql": "SELECT SUM(Net) AS TotalSales FROM BI_DSR_Analytics WHERE IsBranch = 1",
        "columns": [],
        "rows": [],
        "exec_ms": 0.0,
        "executed_spec": "gemini:gemini-2.5-flash",
    })
    req = VoiceAskRequest(question="show total sales", lang="en")
    http_req = Request({
        "type": "http", "method": "POST", "path": "/api/voice/stream", "headers": [],
        "query_string": b"", "client": ("127.0.0.1", 1234), "server": ("testserver", 80),
    })

    async def fake_tts(text, **kwargs):
        return {"mode": "browser_tts", "text": text, "engine": "os_voice", "audio_b64": None}

    async def _collect() -> str:
        with patch("app.get_current_user", new=AsyncMock(return_value={"id": "test-user", "role": "admin"})), \
             patch("app._collect_chat_result", new=fake), \
             patch("voice.router.synthesize_speech", new=AsyncMock(side_effect=fake_tts)), \
             patch("voice.router.gateway.stream_with_fallback", new_callable=AsyncMock) as mock_stream:
            resp = await voice_stream(req, http_req)
            chunks = []
            async for chunk in resp.body_iterator:
                chunks.append(chunk if isinstance(chunk, str) else chunk.decode())
            mock_stream.assert_not_called()
            return "".join(chunks)

    body = asyncio.run(_collect())
    assert "event: sentence" in body
    assert "No database is connected" in body
    assert '"scope": "schema_only"' in body


def test_voice_model_selection_uses_main_pipeline() -> None:
    from voice.router import voice_model_to_provider_spec

    assert voice_model_to_provider_spec("auto") == ""
    assert voice_model_to_provider_spec("gemini_flash") == "gemini:gemini-2.5-flash"
    assert voice_model_to_provider_spec("groq_qwen") == "groq:qwen/qwen3.8-27b"
    assert voice_model_to_provider_spec("not_a_model") == ""


def test_voice_blocked_answer_never_returns_sql() -> None:
    """A CHAT_ONLY answer that carries a rejected write SQL must not expose that SQL."""
    from starlette.requests import Request

    from voice.router import VoiceAskRequest, _run_voice_sql_pipeline

    blocked_sql = "DELETE FROM BI_DSR_Analytics"
    fake = AsyncMock(return_value={
        "mode": "CHAT_ONLY",
        "chat_response": "Blocked by read-only safety guardrail.",
        "sql": blocked_sql,
        "columns": [],
        "rows": [],
        "executed_spec": "gemini:gemini-2.5-flash",
    })
    req = VoiceAskRequest(question="delete all sales", lang="en")
    http_req = Request({
        "type": "http", "method": "POST", "path": "/api/voice/ask", "headers": [],
        "query_string": b"", "client": ("127.0.0.1", 1234), "server": ("testserver", 80),
    })
    with patch("app.get_current_user", new=AsyncMock(return_value={"id": "test-user", "role": "admin"})), \
         patch("app._collect_chat_result", new=fake), \
         patch("voice.router.gateway.complete_with_fallback", new_callable=AsyncMock) as mock_gw:
        data = asyncio.run(_run_voice_sql_pipeline(req, http_req))
        assert data["sql"] == ""
        assert data["chat_response"] == "Blocked by read-only safety guardrail."
        assert data["mode"] == "CHAT_ONLY"
        assert data["all_unavailable"] is False
        mock_gw.assert_not_called()
