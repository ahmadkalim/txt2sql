"""Phase 1 tests: multi-model gateway, fallback/cooldowns, semantic cache, privacy & canary test."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice.cache import SemanticSQLCache
from voice.explainer import annotate_sql_lines, build_explanation_prompts, extract_complete_sentences
from voice.gateway import ModelGateway
from voice.insights import DisabledLocalInsightProvider
from voice.narrator import narrate_results
from voice.privacy import (
    TTS_SCOPE_CONTAINS_DATA,
    TTS_SCOPE_SCHEMA_ONLY,
    assert_schema_only_payload,
    assert_tts_privacy,
    redact_log_text,
    sanitize_db_error,
)


def test_canary_values_never_reach_llm_or_logs(tmp_path: Path) -> None:
    """Seed canary values in DuckDB results and assert they never appear in LLM payloads or logs."""
    canary_name = "CANARY_BRANCH_9981"
    canary_num = "987654.32"
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE dim_branch (branch_id INT, branch_name VARCHAR, net_amt DOUBLE)")
    con.execute(f"INSERT INTO dim_branch VALUES (1, '{canary_name}', {canary_num})")
    rows = con.execute("SELECT branch_name, net_amt FROM dim_branch").fetchall()
    cols = ["branch_name", "net_amt"]

    outbound_payloads: list[str] = []
    recorded_logs: list[str] = []

    # 1. Verify explanation prompts only use schema/question/SQL, never result rows
    sys_p, usr_p = build_explanation_prompts(
        question="What are net sales by branch?",
        sql="SELECT branch_name, SUM(net_amt) AS total_sales FROM dim_branch GROUP BY branch_name",
        lang="en",
    )
    outbound_payloads.extend([sys_p, usr_p])
    assert_schema_only_payload(sys_p, usr_p, provider="groq", model="llama-3.3-70b-versatile")

    # 2. Verify DB error sanitization strips canary literals/numbers
    raw_err = f"Binder Error: value '{canary_name}' with amount {canary_num} invalid on column branch_name in dim_branch"
    sanitized = sanitize_db_error(
        raw_err, known_tables=["dim_branch"], known_columns=["branch_name", "net_amt"]
    )
    outbound_payloads.append(sanitized)
    recorded_logs.append(redact_log_text(raw_err, canary_values=[canary_name, canary_num]))

    for payload in outbound_payloads:
        assert canary_name not in payload
        assert canary_num not in payload

    for log_line in recorded_logs:
        assert canary_name not in log_line
        assert canary_num not in log_line

    # 3. Verify narrator produces contains_data scope and blocks cloud TTS
    nar = narrate_results(cols, [list(r) for r in rows], question="net sales by branch", lang="en")
    assert nar["scope"] == TTS_SCOPE_CONTAINS_DATA
    assert canary_name in nar["text"]
    with pytest.raises(PermissionError):
        assert_tts_privacy(nar["scope"], "edge_tts")
    # schema_only is allowed on cloud TTS
    assert_tts_privacy(TTS_SCOPE_SCHEMA_ONLY, "edge_tts")


def test_leak_guard_blocks_tabular_rows_to_cloud() -> None:
    with pytest.raises(PermissionError):
        assert_schema_only_payload(
            "You are a SQL assistant.",
            "branch_name\tnet_amt\nDoha Main\t12345.67\nAl Wakrah\t54321.00",
            provider="gemini",
            model="gemini-2.5-flash",
        )


def test_gateway_failover_and_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    monkeypatch.delenv("CEREBRAS_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    gw = ModelGateway()
    statuses = {m["id"]: m for m in gw.list_models_status()}
    assert statuses["cerebras_gpt_oss"]["status"] == "not_configured"
    assert statuses["github_llama"]["status"] == "not_configured"
    assert statuses["gemini_flash"]["status"] == "healthy"

    calls: list[str] = []

    async def fake_stream(spec, sys_p, usr_p, **kw):
        calls.append(spec.id)
        if spec.id == "gemini_flash":
            raise RuntimeError("HTTP 429: rate limit")
        yield "SELECT 1;"

    async def _run():
        with patch.object(gw, "_stream_single", side_effect=fake_stream):
            return await gw.complete_with_fallback("gemini_flash", "sys", "SELECT 1?")

    res = asyncio.run(_run())
    assert res["model_id"] == "gemini_flash_lite"
    assert res["text"] == "SELECT 1;"
    assert len(res["switches"]) == 1
    assert calls[:2] == ["gemini_flash", "gemini_flash_lite"]

    after = {m["id"]: m for m in gw.list_models_status()}
    assert after["gemini_flash"]["status"] == "cooling_down"
    assert after["gemini_flash"]["cooldown_remaining_s"] > 0


def test_semantic_sql_cache(tmp_path: Path) -> None:
    cache = SemanticSQLCache(path=tmp_path / "cache.json")
    cache.put("What are total sales by branch?", "SELECT branch_id, SUM(net_amt) FROM fact_sales_line GROUP BY 1")
    hit = cache.lookup("Show total sales by branch")
    assert hit is not None
    assert hit["from_cache"] is True
    assert "SUM(net_amt)" in hit["sql"]


def test_disabled_insight_provider() -> None:
    prov = DisabledLocalInsightProvider()
    assert prov.allowed_scope == "local_only"
    res = asyncio.run(prov.analyze_results("q", "SELECT 1", [[1]]))
    assert res["enabled"] is False
    assert res["allowed_scope"] == "local_only"


def test_bilingual_narrator_and_sentence_splitter() -> None:
    cols = ["sale_date", "net_sales"]
    rows = [["2026-01-01", 1000.0], ["2026-02-01", 1250.0]]
    en = narrate_results(cols, rows, question="monthly sales", lang="en")
    ar = narrate_results(cols, rows, question="المبيعات الشهرية", lang="ar")
    assert "From January 1, 2026 to February 1, 2026" in en["text"]
    assert "increase of 25 percent" in en["text"]
    assert "The query returned" not in en["text"]
    assert "بالمائة" in ar["text"] and "انتقل" in ar["text"]

    sents, rem = extract_complete_sentences("مرحباً بكم؟ هذه هي النتيجة. جاري")
    assert sents == ["مرحباً بكم؟", "هذه هي النتيجة."]
    assert rem == "جاري"

    ann = annotate_sql_lines("SELECT branch_id\nFROM dim_branch\nLIMIT 10", lang="en")
    assert len(ann) == 3
