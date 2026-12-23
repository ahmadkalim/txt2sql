"""Verification tests for sql_console_v2."""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from db_engine import MultiDBEngine, strip_ansi, temporal_ground_truth
from memory_logger import SessionStore
from providers import _COOLDOWN_UNTIL, generate_with_failover
from app import _parse_json_response, _sanitize_user_prompt

# Every test writes through the real provider layer, so the audit folders must point at a
# temp directory: test traffic must never appear in logs/llm_io or logs/egress.jsonl.
_TEST_IO: dict = {}


def setUpModule() -> None:
    import tempfile

    import memory_logger

    _TEST_IO["tmp"] = tempfile.TemporaryDirectory()
    root = Path(_TEST_IO["tmp"].name)
    io_dir = root / "llm_io"
    io_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir = root / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    for name, value in (
        ("EGRESS_LOG", root / "egress.jsonl"),
        ("LLM_IO_DIR", io_dir),
        ("LOGS_DIR", sessions_dir),
        ("LEAK_INCIDENTS_LOG", root / "leak_incidents.jsonl"),
    ):
        p = patch.object(memory_logger, name, value)
        p.start()
        _TEST_IO[name] = p
    from providers import _COOLDOWN_UNTIL as _cooldowns
    _cooldowns.clear()

    # These tests exercise the DuckDB workspace path, not the pack-only console path.
    import app  # noqa: F401  (import first so the env var is read at call time)

    os.environ["CONSOLE_SCHEMA_ONLY"] = "0"


def tearDownModule() -> None:
    for name in ("EGRESS_LOG", "LLM_IO_DIR", "LOGS_DIR", "LEAK_INCIDENTS_LOG"):
        patcher = _TEST_IO.pop(name, None)
        if patcher is not None:
            patcher.stop()
    tmp = _TEST_IO.pop("tmp", None)
    if tmp is not None:
        tmp.cleanup()


class TestV2(unittest.TestCase):
    def test_temporal_and_monotonic_memory(self) -> None:
        cal = temporal_ground_truth("Asia/Qatar")
        self.assertIn("Asia/Qatar", cal)
        s = SessionStore(max_turns_in_prompt=5)
        for i in range(1, 12):
            idx = s.next_turn_index("s1")
            self.assertEqual(idx, i)
            s.record_turn(
                session_id="s1", turn_index=idx, user_prompt=f"Q{i}",
                assistant_answer=f"A{i}", mode="CHAT_ONLY",
                executed_provider="gemini", executed_model="gemini-2.5-flash",
            )
        hist = s.format_prompt_history("s1")
        self.assertNotIn("Critic", hist)
        self.assertIn("Q11", hist)

    def test_failover_order(self) -> None:
        async def _run():
            calls = []
            async def fake_single(spec, sys_p, usr_p, **kw):
                calls.append(spec)
                if spec.startswith("gemini:"):
                    raise RuntimeError("429 Rate Limited")
                return '{"mode":"CHAT_ONLY","chat_response":"ok from groq","sql":""}', ""
            with patch("providers._call_single", side_effect=fake_single):
                res = await generate_with_failover("gemini:gemini-2.5-flash", "sys", "hi")
            self.assertTrue(res["used_fallback"])
            self.assertEqual(res["executed_provider"], "groq")
            self.assertEqual(calls[0], "gemini:gemini-2.5-flash")
        asyncio.run(_run())

    def test_attempt_timeout_sets_cooldown_and_fails_over(self) -> None:
        async def _run():
            _COOLDOWN_UNTIL.clear()
            calls = []

            async def fake_single(spec, sys_p, usr_p, **kw):
                calls.append(spec)
                if spec.startswith("gemini:"):
                    await asyncio.sleep(1.0)
                return '{"mode":"CHAT_ONLY","chat_response":"ok from groq","sql":""}', ""

            try:
                with (
                    patch("providers._call_single", side_effect=fake_single),
                    patch("providers.ATTEMPT_TIMEOUT_SECONDS", 0.1),
                ):
                    res = await generate_with_failover("gemini:gemini-2.5-flash", "sys", "hi")
                    self.assertEqual(res["executed_provider"], "groq")
                    self.assertIn("timeout", res["fallback_reason"].lower())
                    self.assertIn("gemini:gemini-2.5-flash", _COOLDOWN_UNTIL)
                    res2 = await generate_with_failover("gemini:gemini-2.5-flash", "sys", "hi")
                    self.assertEqual(res2["executed_provider"], "groq")
                    self.assertEqual(calls.count("gemini:gemini-2.5-flash"), 1)
            finally:
                _COOLDOWN_UNTIL.clear()

        asyncio.run(_run())

    def test_openrouter_timeout_rechecks_higher_priority_cloud(self) -> None:
        import time

        async def _run():
            _COOLDOWN_UNTIL.clear()
            calls = []
            state = {"gemini_back": False}

            async def fake_single(spec, sys_p, usr_p, **kw):
                calls.append(spec)
                if spec.startswith("gemini:"):
                    if state["gemini_back"]:
                        return '{"mode":"CHAT_ONLY","chat_response":"gemini back","sql":""}', ""
                    raise RuntimeError("This model is currently experiencing high demand.")
                if spec.startswith("groq:"):
                    return '{"mode":"CHAT_ONLY","chat_response":"groq ok","sql":""}', ""
                if spec.startswith("openrouter:"):
                    await asyncio.sleep(1.0)
                return "", ""

            try:
                with (
                    patch("providers._call_single", side_effect=fake_single),
                    patch("providers.ATTEMPT_TIMEOUT_SECONDS", 0.1),
                    patch("providers.RETRY_ATTEMPT_TIMEOUT_SECONDS", 0.1),
                ):
                    res = await generate_with_failover("gemini:gemini-2.5-flash", "sys", "hi")
                    self.assertEqual(res["executed_provider"], "groq")
                    self.assertIn("high demand", res["fallback_reason"])
                    _COOLDOWN_UNTIL["gemini:gemini-2.5-flash"] = time.time() + 60
                    _COOLDOWN_UNTIL["groq:openai/gpt-oss-120b"] = time.time() + 60
                    state["gemini_back"] = True
                    res2 = await generate_with_failover("gemini:gemini-2.5-flash", "sys", "hi")
                    self.assertEqual(res2["executed_provider"], "gemini")
                    self.assertNotIn("gemini:gemini-2.5-flash", _COOLDOWN_UNTIL)
                    self.assertTrue(any(c.startswith("openrouter:") for c in calls))
            finally:
                _COOLDOWN_UNTIL.clear()

        asyncio.run(_run())

    def test_duckdb_explain_and_guardrail(self) -> None:
        eng = MultiDBEngine()
        db_path = BASE.parent / "data" / "retail_s1.duckdb"
        if db_path.exists():
            eng.attach_file(db_path)
            ok, sql, cols, rows, err = eng.guardrail_and_execute("DROP TABLE fact_sales_line;")
            self.assertFalse(ok)
            ok2, sql2, cols2, rows2, err2 = eng.guardrail_and_execute(
                "SELECT p.product_name, SUM(f.quantity) AS units FROM fact_sales_line f "
                "JOIN dim_branch b ON f.branch_id=b.branch_id JOIN dim_product p ON f.product_id=p.product_id "
                "WHERE b.store_tier='Flagship' AND f.is_return=FALSE GROUP BY p.product_name ORDER BY units DESC LIMIT 3;"
            )
            self.assertTrue(ok2, err2)
            self.assertEqual(len(rows2), 3)

            # Catalog queries & SHOW TABLES rewrite must work
            ok3, _, _, rows3, err3 = eng.guardrail_and_execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='main'")
            self.assertTrue(ok3, err3)
            self.assertGreaterEqual(rows3[0][0], 10)

            ok4, sql4, _, rows4, err4 = eng.guardrail_and_execute("SHOW TABLES;")
            self.assertTrue(ok4, err4)
            self.assertIn("information_schema.tables", sql4)
            self.assertGreaterEqual(len(rows4), 10)

    def test_ansi_strip_json_truncation_and_sanitize(self) -> None:
        self.assertEqual(strip_ansi("Line 1 \x1b[4mand\x1b[0m end"), "Line 1 and end")
        parsed = _parse_json_response('{"mode": "CHAT_ONLY", "chat_response": "Hello\\nWorld cut off')
        self.assertEqual(parsed["mode"], "CHAT_ONLY")
        self.assertIn("Hello\nWorld", parsed["chat_response"])
        prose = _parse_json_response("with commas and two decimal places, calculates pct")
        self.assertEqual(prose["mode"], "CHAT_ONLY")
        self.assertEqual(prose["sql"], "")
        self.assertEqual(
            _sanitize_user_prompt("Could not execute SQL cleanly (Blocked: only read-only). Please check the Schema panel or rephrase.\nhow many tables?"),
            "how many tables?",
        )


class LiveDBAndCriticTests(unittest.TestCase):
    def _mock_res(self, payload, model="mock-model"):
        import json
        return {
            "text": json.dumps(payload),
            "executed_provider": "mock",
            "executed_model": model,
            "executed_spec": f"mock:{model}",
            "latency_ms": 1.0,
            "used_fallback": False,
            "fallback_reason": None,
        }

    def _collect_sse_result(self, coro_or_resp):
        import asyncio
        import json

        async def _run():
            resp = await coro_or_resp
            events = []
            async for chunk in resp.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                for block in text.split("\n\n"):
                    if not block.strip():
                        continue
                    ev_type = None
                    data_str = None
                    for line in block.splitlines():
                        if line.startswith("event:"):
                            ev_type = line.split(":", 1)[1].strip()
                        elif line.startswith("data:"):
                            data_str = line.split(":", 1)[1].strip()
                    if ev_type == "result" and data_str:
                        events.append(json.loads(data_str))
            return events[-1]

        return asyncio.run(_run())

    def test_verification_challenge_forces_fresh_sql_instead_of_chat_echo(self):
        import json
        from unittest.mock import patch
        import app as v2_app

        session_id = "test_verify_challenge"
        v2_app.sessions.clear(session_id)

        calls = []

        async def fake_failover(primary_spec, system, user, **kwargs):
            calls.append({"system": system, "user": user})
            if len(calls) == 1:
                payload = {
                    "mode": "HYBRID",
                    "sql": "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_schema = 'main'",
                    "chat_response": "Checking live table count now.",
                }
            else:
                # Simulate model trying to echo prior answer as CHAT_ONLY on "are you sure?"
                payload = {
                    "mode": "CHAT_ONLY",
                    "sql": None,
                    "chat_response": "Yes, I am sure there are tables.",
                }
            return self._mock_res(payload)

        with patch.object(v2_app, "generate_with_failover", side_effect=fake_failover):
            r1 = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="how many tables in current db?", session_id=session_id))
            )
            self.assertEqual(r1["mode"], "HYBRID")
            self.assertTrue(r1["rows"])

            r2 = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="are you sure?", session_id=session_id))
            )
            self.assertEqual(r2["mode"], "HYBRID")
            self.assertTrue(r2["sql"])
            self.assertTrue(r2["rows"])
            self.assertTrue(r2["chat_response"].strip())

        v2_app.sessions.clear(session_id)

    def test_hybrid_answer_states_the_computed_finding(self):
        from unittest.mock import patch

        import app as v2_app

        session_id = "test_answer_facts"
        v2_app.sessions.clear(session_id)

        async def fake_failover(primary_spec, system, user, **kwargs):
            return self._mock_res({
                "mode": "HYBRID",
                "sql": (
                    "SELECT 'Pro Desk' AS product_name, 12345.0 AS net_sales_recent, -12.4 AS pct_change "
                    "UNION ALL SELECT 'Pro Sneaker', 8100.0, -3.1"
                ),
                "chat_response": "Comparing the two products.",
            })

        with patch.object(v2_app, "generate_with_failover", side_effect=fake_failover):
            r = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(
                    question="pro desk or pro sneaker, which is more declining?", session_id=session_id,
                ))
            )

        self.assertEqual(r["mode"], "HYBRID")
        self.assertIn("Comparing the two products.", r["chat_response"])
        # The model cannot see rows, so the app states the finding computed locally.
        self.assertIn("falling faster", r["chat_response"])
        self.assertIn("Pro Desk", r["chat_response"])
        v2_app.sessions.clear(session_id)

    def test_new_question_never_replays_previous_sql(self):
        import app as v2_app

        session_id = "test_no_sql_replay"
        v2_app.sessions.clear(session_id)

        async def fake_failover(primary_spec, system, user, **kwargs):
            if "drop" in str(user).lower() or "update" in str(user).lower():
                return self._mock_res({
                    "mode": "CHAT_ONLY", "sql": "",
                    "chat_response": "I cannot mutate tables; here is the SQL you can run instead.",
                })
            return self._mock_res({
                "mode": "HYBRID", "sql": "SELECT 11 AS table_count",
                "chat_response": "Counting tables.",
            })

        from unittest.mock import patch

        with patch.object(v2_app, "generate_with_failover", side_effect=fake_failover):
            r1 = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="how many tables?", session_id=session_id))
            )
            self.assertEqual(r1["mode"], "HYBRID")
            r2 = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(
                    question="update the report values to match our db",
                    session_id=session_id, execution_mode="hybrid", max_retries=0,
                ))
            )

        # A declined mutation must not silently answer the PREVIOUS question.
        self.assertEqual(r2["mode"], "CHAT_ONLY")
        self.assertEqual(r2["sql"], "")
        self.assertIn("cannot mutate", r2["chat_response"])
        v2_app.sessions.clear(session_id)

    def test_live_db_change_between_turns_returns_updated_count(self):
        import json
        from unittest.mock import patch
        import duckdb
        import app as v2_app
        from db_engine import MultiDBEngine

        iso_engine = MultiDBEngine()
        iso_engine.con = duckdb.connect(":memory:")
        iso_engine.con.execute("CREATE TABLE t1 (id INTEGER)")
        iso_engine._rebuild_schema()

        session_id = "test_live_db_update"
        v2_app.sessions.clear(session_id)

        async def fake_failover(primary_spec, system, user, **kwargs):
            payload = {
                "mode": "HYBRID",
                "sql": "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_schema = 'main'",
                "chat_response": "Live table count retrieved.",
            }
            return self._mock_res(payload)

        with (
            patch.object(v2_app, "db_engine", iso_engine),
            patch.object(v2_app, "generate_with_failover", side_effect=fake_failover),
        ):
            r1 = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="how many tables?", session_id=session_id))
            )
            self.assertEqual(r1["rows"], [[1]])

            iso_engine.con.execute("CREATE TABLE t2 (id INTEGER)")
            iso_engine._rebuild_schema()

            r2 = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="how many tables now?", session_id=session_id))
            )
            self.assertEqual(r2["rows"], [[2]])

        v2_app.sessions.clear(session_id)

    def test_critic_retry_preserves_hybrid_and_executes_fix_sql(self):
        import json
        from unittest.mock import patch
        import app as v2_app

        session_id = "test_critic_retry"
        v2_app.sessions.clear(session_id)

        step = {"n": 0}

        async def fake_failover(primary_spec, system, user, **kwargs):
            step["n"] += 1
            if step["n"] == 1:
                # Initial main model produces valid SQL that the critic rejects
                return self._mock_res({
                    "mode": "HYBRID",
                    "sql": "SELECT 1 AS wrong_answer",
                    "chat_response": "",
                }, model="mock-main")
            if step["n"] == 2:
                # Critic flags RETRY with a valid DuckDB fix SQL
                return self._mock_res({
                    "verdict": "RETRY",
                    "reason": "Use information_schema.tables instead.",
                    "fix": "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_schema = 'main'",
                }, model="mock-critic")
            # Main model on retry returns CHAT_ONLY or empty chat_response; app must still execute fix SQL as HYBRID
            return self._mock_res({
                "mode": "CHAT_ONLY",
                "sql": None,
                "chat_response": "",
            }, model="mock-main")

        with patch.object(v2_app, "generate_with_failover", side_effect=fake_failover):
            res = self._collect_sse_result(
                v2_app.chat(
                    v2_app.ChatRequest(
                        question="how many tables are in the db?",
                        session_id=session_id,
                        critic_enabled=True,
                        max_retries=1,
                    )
                )
            )
            self.assertEqual(res["mode"], "HYBRID")
            self.assertTrue(res["sql"])
            self.assertTrue(res["rows"])
            self.assertTrue(res["chat_response"].strip())

        v2_app.sessions.clear(session_id)


class StagingPrivacyModesAndAutoTests(unittest.TestCase):
    def _collect_sse_result(self, coro_or_resp):
        return LiveDBAndCriticTests()._collect_sse_result(coro_or_resp)

    def test_isolated_staging_and_prod_immutability(self):
        import tempfile
        from pathlib import Path
        import duckdb
        from db_engine import MultiDBEngine

        with tempfile.TemporaryDirectory() as tmp:
            prod_path = Path(tmp) / "prod_test.duckdb"
            con = duckdb.connect(str(prod_path))
            con.execute("CREATE TABLE agg_daily_branch_kpi (sale_date DATE, branch_id INT, net_sales DOUBLE)")
            con.execute("INSERT INTO agg_daily_branch_kpi VALUES ('2025-01-01', 1, 100.0)")
            con.close()

            eng = MultiDBEngine()
            entry = eng.attach_file(prod_path)
            self.assertEqual(entry["alias"], "prod")
            self.assertTrue(eng._has_prod)

            # Staging DDL/DML works freely
            eng.staging_execute("CREATE OR REPLACE TABLE staging.tmp_tbl (id INT, val DOUBLE)")
            eng.staging_execute("INSERT INTO staging.tmp_tbl VALUES (1, 99.5)")
            eng.staging_execute("UPDATE staging.tmp_tbl SET val = 100.5 WHERE id = 1")

            # Mutating prod is strictly blocked
            with self.assertRaises(PermissionError):
                eng.staging_execute("DROP TABLE prod.agg_daily_branch_kpi")

            # Standardized table count query works
            ok, _, _, rows, err = eng.guardrail_and_execute(
                "SELECT COUNT(*) AS table_count FROM information_schema.tables "
                "WHERE table_catalog = 'prod' AND table_schema = 'main' AND table_type = 'BASE TABLE'"
            )
            self.assertTrue(ok, err)
            self.assertEqual(rows, [[1]])
            eng.con.close()

    def test_data_vs_instruction_split_privacy_and_reconciliation(self):
        import duckdb
        from unittest.mock import patch
        import app as v2_app
        from db_engine import MultiDBEngine
        from staging_reconciler import split_instructions_and_data

        raw = (
            "compare this report to our database and list discrepancies:\n"
            "Date,Net Sales\n"
            "2025-01-01,100.00\n"
            "2025-01-02,999.99\n"
            "2025-01-03,300.00"
        )
        instr, hdrs, rws = split_instructions_and_data(raw)
        self.assertIn("compare this report", instr.lower())
        self.assertEqual(hdrs, ["Date", "Net Sales"])
        self.assertEqual(len(rws), 3)

        iso = MultiDBEngine()
        iso.con = duckdb.connect(":memory:")
        iso.con.execute("CREATE SCHEMA IF NOT EXISTS staging")
        iso.con.execute("CREATE TABLE agg_daily_branch_kpi (sale_date DATE, branch_id INT, net_sales DOUBLE)")
        iso.con.execute("INSERT INTO agg_daily_branch_kpi VALUES ('2025-01-01', 1, 100.00), ('2025-01-02', 1, 200.00)")
        iso.databases = {"test": {"tables": {"agg_daily_branch_kpi": {"columns": [{"name": "sale_date", "type": "DATE"}, {"name": "net_sales", "type": "DOUBLE"}], "row_count": 2}}}}
        iso._rebuild_schema()

        llm_called = {"called": False}

        async def fail_if_called(*args, **kwargs):
            llm_called["called"] = True
            raise AssertionError("LLM should not receive raw data rows when deterministic reconciliation handles it")

        with (
            patch.object(v2_app, "db_engine", iso),
            patch.object(v2_app, "generate_with_failover", side_effect=fail_if_called),
        ):
            res = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question=raw, session_id="test_reconcile"))
            )
            self.assertFalse(llm_called["called"])
            self.assertEqual(res["mode"], "HYBRID")
            self.assertEqual(res["row_count"], 2)  # 2025-01-02 discrepancy + 2025-01-03 missing_in_db
            self.assertIn("discrepancy_difference_amount", res["columns"])
            self.assertEqual(iso.staging_tables["uploaded_report"]["row_count"], 3)

        v2_app.sessions.clear("test_reconcile")

    def test_pack_only_turn_reports_fallback(self):
        import json as _json
        from unittest.mock import patch
        import app as v2_app
        from db_engine import MultiDBEngine

        async def fake_failover(primary_spec, system, user, **kwargs):
            return {
                "text": _json.dumps({
                    "mode": "HYBRID",
                    "chat_response": "Fallback answer.",
                    "sql": "SELECT TOP (5) BranchName FROM BI_DSR_Analytics",
                }),
                "executed_provider": "groq",
                "executed_model": "openai/gpt-oss-120b",
                "executed_spec": "groq:openai/gpt-oss-120b",
                "used_fallback": True,
                "fallback_reason": "gemini:gemini-2.5-flash: timeout after 20s",
                "latency_ms": 5.0,
            }

        session = "test_pack_only_fallback"
        v2_app.sessions.clear(session)
        with (
            patch.dict(os.environ, {"CONSOLE_SCHEMA_ONLY": "1"}),
            patch.object(v2_app, "db_engine", MultiDBEngine()),
            patch.object(v2_app, "generate_with_failover", side_effect=fake_failover),
        ):
            res = LiveDBAndCriticTests()._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="top 5 branches", session_id=session))
            )
        v2_app.sessions.clear(session)
        self.assertTrue(res["used_fallback"])
        self.assertIn("timeout", res["fallback_reason"])
        self.assertEqual(res["executed_spec"], "groq:openai/gpt-oss-120b")

    def test_execution_modes_chat_only_and_sql_only(self):
        from unittest.mock import patch
        import app as v2_app

        async def fake_failover(primary_spec, system, user, **kwargs):
            if kwargs.get("task_hint", {}).get("execution_mode") == "chat_only":
                return LiveDBAndCriticTests()._mock_res({"mode": "CHAT_ONLY", "chat_response": "DAX CALCULATE modifies filter context.", "sql": ""})
            return LiveDBAndCriticTests()._mock_res({"mode": "SQL_ONLY", "chat_response": "ignored prose", "sql": "SELECT 1 AS ok"})

        with patch.object(v2_app, "generate_with_failover", side_effect=fake_failover):
            r_chat = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="Explain CALCULATE in DAX", execution_mode="chat_only", session_id="test_modes"))
            )
            self.assertEqual(r_chat["mode"], "CHAT_ONLY")
            self.assertEqual(r_chat["sql"], "")
            self.assertEqual(r_chat["rows"], [])

            r_sql = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="Select 1", execution_mode="sql_only", session_id="test_modes"))
            )
            self.assertEqual(r_sql["mode"], "SQL_ONLY")
            self.assertEqual(r_sql["chat_response"], "")
            self.assertEqual(r_sql["rows"], [[1]])

        v2_app.sessions.clear("test_modes")

    def test_auto_routing_and_preflight_token_cap(self):
        import asyncio
        from unittest.mock import patch
        from providers import generate_with_failover, load_settings, select_auto_chain

        s = load_settings()
        simple_chain = select_auto_chain({"complexity": "simple", "execution_mode": "chat_only"}, s)
        complex_chain = select_auto_chain({"complexity": "complex", "execution_mode": "hybrid"}, s)
        self.assertTrue(simple_chain[0].startswith("ollama:"))
        self.assertTrue(complex_chain[0].startswith("gemini:"))

        called_specs = []

        async def fake_single(spec, system, user, **kwargs):
            called_specs.append(spec)
            return '{"mode":"CHAT_ONLY","chat_response":"ok","sql":""}', ""

        huge_prompt = "x" * 140000  # ~35033 est tokens -> exceeds groq (32000) and ollama (7500), fits gemini (120000)
        with patch("providers._call_single", side_effect=fake_single):
            res = asyncio.run(generate_with_failover("groq:openai/gpt-oss-120b", "sys", huge_prompt))
            self.assertEqual(res["executed_provider"], "gemini")
            self.assertNotIn("groq:openai/gpt-oss-120b", called_specs)

    def test_reconciliation_all_4_statuses_sno_and_summary_strip(self):
        import duckdb
        from db_engine import MultiDBEngine
        from staging_reconciler import ingest_tabular_to_staging, resolve_staged_table_name, run_deterministic_reconciliation

        iso = MultiDBEngine()
        iso.con = duckdb.connect(":memory:")
        iso.con.execute("CREATE SCHEMA IF NOT EXISTS staging")
        iso.con.execute("CREATE TABLE agg_daily_branch_kpi (sale_date DATE, branch_id INT, net_sales DOUBLE)")
        iso.con.execute(
            "INSERT INTO agg_daily_branch_kpi VALUES "
            "(DATE '2025-01-01', 1, 100.00), "
            "(DATE '2025-01-02', 1, 200.00), "
            "(DATE '2025-01-03', 1, 300.00), "
            "(DATE '2025-01-04', 1, 400.00)"
        )
        iso.databases = {"test": {"tables": {"agg_daily_branch_kpi": {"columns": [{"name": "sale_date", "type": "DATE"}, {"name": "net_sales", "type": "DOUBLE"}], "row_count": 4}}}}
        iso._rebuild_schema()

        # Report has: s_no, comma-formatted numbers, DISCREPANCY (01-02), DUPLICATE_IN_REPORT (01-03 x2),
        # MISSING_IN_REPORT (01-04 absent from report), MISSING_IN_DB (01-05), plus trailing Total / 5 rows
        headers = ["S.No", "Date", "Total Net Sales"]
        rows = [
            ["1", "2025-01-01", "100.00"],       # MATCH
            ["2", "2025-01-02", "250.50"],       # DISCREPANCY
            ["3", "2025-01-03", "300.00"],       # DUPLICATE_IN_REPORT
            ["4", "2025-01-03", "310.00"],       # DUPLICATE_IN_REPORT
            ["5", "2025-01-05", "1,500.00"],     # MISSING_IN_DB
            ["Total", "", "2,460.50"],           # summary row -> must be stripped
            ["5 rows", "", ""],                  # summary row -> must be stripped
        ]
        info = ingest_tabular_to_staging(iso, headers, rows, table_name="jan_sales", source_name="jan_sales.xlsx", source_type="xlsx")
        self.assertEqual(info["row_count"], 5)
        self.assertEqual(resolve_staged_table_name(iso, "compare @staging.jan_sales against prod"), "jan_sales")

        rec = run_deterministic_reconciliation(iso, "compare staging.jan_sales with db", table_name="jan_sales")
        self.assertTrue(rec["ok"], rec.get("error"))
        self.assertIn("net_sales", rec["metric_compared"])
        self.assertEqual(rec["duplicate_rows"], 2)  # must match actual DUPLICATE_IN_REPORT rows, never hardcoded 0
        statuses = [r[-2] for r in rec["rows"]]
        self.assertIn("DISCREPANCY", statuses)
        self.assertIn("DUPLICATE_IN_REPORT", statuses)
        self.assertIn("MISSING_IN_REPORT", statuses)
        self.assertIn("MISSING_IN_DB", statuses)

        # Verify MISSING_IN_REPORT has s_no == 'N/A' and report_value is None, and anomaly_hint is present
        self.assertIn("anomaly_hint", rec["columns"])
        missing_rpt = [r for r in rec["rows"] if r[-2] == "MISSING_IN_REPORT"][0]
        self.assertEqual(missing_rpt[0], "N/A")
        self.assertIsNone(missing_rpt[3])
        self.assertEqual(missing_rpt[-1], "missing_in_report")

        # Narrowed routing: reconciler MUST NOT hijack filtered, inspection, or short follow-up prompts
        for non_rec in (
            "only the missing entries",
            "only the duplicate ones",
            "top 3 largest amount mismatches",
            "dates where report net sales exceed database net sales",
            "show 3 missing dates",
            "show the whole table staging.jan_sales",
            "inspect staging.jan_sales",
            "what?",
            "what the?",
            "are you sure?",
            "sure??",
            "wdym?",
            "whaaat?",
            "v",
        ):
            self.assertIsNone(
                run_deterministic_reconciliation(iso, non_rec, table_name="jan_sales"),
                f"Reconciler should NOT hijack: {non_rec}",
            )

        iso.drop_staging_table("jan_sales")
        self.assertEqual(iso.list_staging_summary(), [])

    def test_greeting_stays_chat_only_and_zero_rows_is_truthful(self):
        from unittest.mock import patch
        import app as v2_app

        async def fake_failover(primary_spec, system, user, **kwargs):
            if kwargs.get("task_hint", {}).get("execution_mode") == "chat_only":
                return LiveDBAndCriticTests()._mock_res({"mode": "CHAT_ONLY", "chat_response": "Hello! How can I help?", "sql": ""})
            # Simulate optimistic LLM forecast claim on a 0-row query
            return LiveDBAndCriticTests()._mock_res({
                "mode": "HYBRID",
                "chat_response": "Here is your 2027 forecast showing strong growth.",
                "sql": "SELECT 1 AS sale_date, 0.0 AS net_sales WHERE 1 = 0",
            })

        with patch.object(v2_app, "generate_with_failover", side_effect=fake_failover):
            r_hi = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="hi", execution_mode="auto", session_id="test_truth"))
            )
            self.assertEqual(r_hi["mode"], "CHAT_ONLY")
            self.assertEqual(r_hi["sql"], "")

            r_zero = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="list sales for 2099", execution_mode="auto", session_id="test_truth"))
            )
            self.assertEqual(r_zero["row_count"], 0)
            self.assertIn("0 row(s) returned", r_zero["chat_response"])
            self.assertNotIn("strong growth", r_zero["chat_response"])

            # A forecast that cannot be modelled is stated once, deterministically, instead of
            # being handed to another model that answers with an invented trend.
            r_fc = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="forecast 2099 sales", execution_mode="auto", session_id="test_truth"))
            )
            self.assertEqual(r_fc["executed_model"], "ds_pipeline_unavailable")
            self.assertEqual(r_fc["row_count"], 0)
            self.assertNotIn("strong growth", r_fc["chat_response"])

        v2_app.sessions.clear("test_truth")

    def test_provider_outage_returns_a_result_not_a_bare_error(self):
        """A failed turn must still answer in words; the UI must never get a bare error event."""
        from unittest.mock import patch
        import app as v2_app

        async def outage(*args, **kwargs):
            raise RuntimeError("All providers in failover chain failed: simulated outage")

        sid = "test_provider_outage"
        v2_app.sessions.clear(sid)
        with patch.object(v2_app, "generate_with_failover", side_effect=outage):
            res = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(
                    question="top 5 products by net sales", execution_mode="auto", session_id=sid,
                ))
            )
        self.assertEqual(res["executed_model"], "provider_unavailable")
        self.assertEqual(res["mode"], "CHAT_ONLY")
        self.assertIn("will not guess", res["chat_response"])
        v2_app.sessions.clear(sid)

    def test_withheld_cloud_payload_retries_on_device(self):
        """The zero-data firewall withholds cloud egress; the turn continues on the local model."""
        from unittest.mock import patch
        import app as v2_app

        seen: list[str] = []

        async def firewall_then_local(spec, system, user, **kwargs):
            seen.append(str(spec))
            if str(spec).startswith(("gemini", "groq", "openrouter")):
                raise PermissionError(
                    "ZERO-DATA FIREWALL: Blocked outbound cloud call containing tabular data or query results."
                )
            return LiveDBAndCriticTests()._mock_res({
                "mode": "HYBRID",
                "chat_response": "Answer produced on-device.",
                "sql": "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_schema = 'main'",
            })

        sid = "test_firewall_local_retry"
        v2_app.sessions.clear(sid)
        with patch.object(v2_app, "generate_with_failover", side_effect=firewall_then_local):
            res = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(
                    question="how many tables are loaded", execution_mode="auto", session_id=sid,
                ))
            )
        self.assertTrue(any(s.startswith("ollama:") for s in seen), seen)
        self.assertIn(res["mode"], ("HYBRID", "SQL_ONLY"))
        self.assertEqual(res["executed_model"], "mock-model")
        v2_app.sessions.clear(sid)

    def test_reconciliation_fingerprint_skips_repeat_unless_recheck(self):
        import duckdb
        from unittest.mock import patch
        import app as v2_app
        from db_engine import MultiDBEngine
        from staging_reconciler import ingest_tabular_to_staging

        iso = MultiDBEngine()
        iso.con = duckdb.connect(":memory:")
        iso.con.execute("CREATE SCHEMA IF NOT EXISTS staging")
        iso.con.execute("CREATE TABLE agg_daily_branch_kpi (sale_date DATE, branch_id INT, net_sales DOUBLE)")
        iso.con.execute("INSERT INTO agg_daily_branch_kpi VALUES (DATE '2025-01-01', 1, 100.00), (DATE '2025-01-02', 1, 200.00)")
        iso.databases = {"test": {"tables": {"agg_daily_branch_kpi": {"columns": [{"name": "sale_date", "type": "DATE"}, {"name": "net_sales", "type": "DOUBLE"}], "row_count": 2}}}}
        iso._rebuild_schema()
        ingest_tabular_to_staging(iso, ["Date", "Net Sales"], [["2025-01-01", "100.00"], ["2025-01-02", "250.00"]], table_name="fp_rpt")

        llm_calls = {"n": 0}

        async def fake_failover(primary_spec, system, user, **kwargs):
            llm_calls["n"] += 1
            return LiveDBAndCriticTests()._mock_res({
                "mode": "HYBRID",
                "chat_response": "Targeted SQL query executed.",
                "sql": "SELECT date, net_sales FROM staging.fp_rpt WHERE net_sales > 200",
            })

        sid = "test_fp_dedup"
        v2_app.sessions.clear(sid)
        v2_app._LAST_RECONCILE_FP.pop(sid, None)

        with (
            patch.object(v2_app, "db_engine", iso),
            patch.object(v2_app, "generate_with_failover", side_effect=fake_failover),
        ):
            # Turn 1: full reconciliation runs deterministically (0 LLM calls)
            r1 = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="compare staging.fp_rpt with db", session_id=sid))
            )
            self.assertEqual(r1["executed_model"], "deterministic_reconciler")
            self.assertEqual(llm_calls["n"], 0)

            # Turn 2: follow-up on same fingerprint routes to SQL LLM instead of repeating full reconciliation
            r2 = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="compare staging.fp_rpt discrepancies > 200", session_id=sid))
            )
            self.assertEqual(llm_calls["n"], 1)
            self.assertEqual(r2["executed_model"], "mock-model")

            # Turn 3: explicit "recheck" re-runs deterministic reconciliation
            r3 = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="recheck and compare staging.fp_rpt with db", session_id=sid))
            )
            self.assertEqual(r3["executed_model"], "deterministic_reconciler")
            self.assertEqual(llm_calls["n"], 1)

        v2_app.sessions.clear(sid)
        v2_app._LAST_RECONCILE_FP.pop(sid, None)

    def test_cte_limit_injection_and_benign_keywords_in_literals(self):
        import duckdb
        from db_engine import MultiDBEngine

        eng = MultiDBEngine()
        eng.con = duckdb.connect(":memory:")
        eng.con.execute("CREATE TABLE t_items (id INT, label VARCHAR)")
        eng.con.execute("INSERT INTO t_items VALUES (1, 'update-a'), (2, 'create-b')")

        # Benign REPLACE() scalar function and 'update' string literal must NOT be blocked
        ok1, safe1, _, rows1, err1 = eng.guardrail_and_execute(
            "WITH cte AS (SELECT id, REPLACE(label, '-', '_') AS clean_lbl FROM t_items WHERE label LIKE '%update%') "
            "SELECT * FROM cte"
        )
        self.assertTrue(ok1, err1)
        self.assertIn("LIMIT 1000", safe1.upper())
        self.assertEqual(rows1, [[1, "update_a"]])

        # Mutating SQL must still be blocked
        ok2, _, _, _, err2 = eng.guardrail_and_execute("DELETE FROM t_items WHERE id = 1")
        self.assertFalse(ok2)
        self.assertIn("Blocked", err2)
        eng.con.close()

    def test_mutable_staging_ddl_dml_and_prod_protection(self):
        import tempfile
        from pathlib import Path
        import duckdb
        from db_engine import MultiDBEngine

        with tempfile.TemporaryDirectory() as tmp:
            prod_path = Path(tmp) / "prod_ro.duckdb"
            con = duckdb.connect(str(prod_path))
            con.execute("CREATE TABLE sales_fact (id INT, amt DOUBLE)")
            con.execute("INSERT INTO sales_fact VALUES (1, 50.0)")
            con.close()

            eng = MultiDBEngine()
            eng.attach_file(prod_path)

            # Mutable DDL/DML inside staging.* works
            ok1, _, _, _, e1 = eng.guardrail_and_execute(
                "CREATE TABLE staging.work_tbl AS SELECT * FROM sales_fact", allow_staging_ddl=True
            )
            self.assertTrue(ok1, e1)
            self.assertIn("work_tbl", eng.staging_tables)
            self.assertEqual(eng.staging_tables["work_tbl"]["area"], "staging")

            ok2, _, _, _, e2 = eng.guardrail_and_execute(
                "UPDATE staging.work_tbl SET amt = 99.0 WHERE id = 1", allow_staging_ddl=True
            )
            self.assertTrue(ok2, e2)

            ok3, _, _, _, e3 = eng.guardrail_and_execute(
                "INSERT INTO staging.work_tbl VALUES (2, 120.0)", allow_staging_ddl=True
            )
            self.assertTrue(ok3, e3)

            ok4, _, _, _, e4 = eng.guardrail_and_execute(
                "DELETE FROM staging.work_tbl WHERE id = 2", allow_staging_ddl=True
            )
            self.assertTrue(ok4, e4)

            # prod and main mutations remain strictly blocked even with allow_staging_ddl=True
            for bad_sql in (
                "DELETE FROM prod.sales_fact WHERE id = 1",
                "DROP TABLE sales_fact",
                "UPDATE main.sales_fact SET amt = 0",
            ):
                ok_b, _, _, _, err_b = eng.guardrail_and_execute(bad_sql, allow_staging_ddl=True)
                self.assertFalse(ok_b)
                self.assertIn("Blocked", err_b)
            eng.con.close()

    def test_ds_pipeline_forecast_chart_and_high_capacity_inspector(self):
        import asyncio
        from datetime import date, timedelta
        from unittest.mock import patch
        import duckdb
        import app as v2_app
        from db_engine import MultiDBEngine

        iso = MultiDBEngine()
        iso.con = duckdb.connect(":memory:")
        iso.con.execute("CREATE SCHEMA IF NOT EXISTS staging")
        iso.con.execute("CREATE TABLE agg_daily_branch_kpi (sale_date DATE, branch_id INT, net_sales DOUBLE)")
        start = date(2025, 1, 1)
        # Insert 120 days to verify high-capacity inspector (> 15 rows!) & ML forecast
        vals = [(start + timedelta(days=i), 1, round(1000.0 + i * 5.0 + (i % 7) * 20.0, 2)) for i in range(120)]
        iso.con.executemany("INSERT INTO agg_daily_branch_kpi VALUES (?, ?, ?)", vals)
        iso.databases = {"test": {"tables": {"agg_daily_branch_kpi": {"columns": [{"name": "sale_date", "type": "DATE"}, {"name": "net_sales", "type": "DOUBLE"}], "row_count": 120}}}}
        iso._rebuild_schema()

        with patch.object(v2_app, "db_engine", iso):
            res = self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="Predict next 14 days of net_sales into staging.sales_forecast and plot it", session_id="test_ds"))
            )
            self.assertEqual(res["mode"], "HYBRID")
            self.assertEqual(res["executed_model"], "ds_pipeline_ols")
            self.assertIn("sales_forecast", iso.staging_tables)
            self.assertEqual(iso.staging_tables["sales_forecast"]["area"], "staging")
            self.assertEqual(iso.staging_tables["sales_forecast"]["row_count"], 134)
            self.assertIsNotNone(res.get("chart"))
            # Actual history, in-sample fit, future forecast + a 7-day mean for readability
            self.assertEqual(len(res["chart"]["series"]), 4)
            self.assertEqual(
                [s["name"].split(" (")[0] for s in res["chart"]["series"]],
                ["Actual", "Fitted", "Forecast", "7-day avg"],
            )
            # The summary must explain the forecast with numbers, not only error metrics
            self.assertTrue(res.get("insights"), "forecast must return plain-English insights")
            self.assertTrue(
                any("Forecast:" in i for i in res["insights"]),
                f"insights should state the forecast level: {res['insights']}",
            )
            # The returned table must show real history, not forecast rows only
            self.assertTrue(any(s["data"][0] is not None for s in res["chart"]["series"][:1] if s["data"]))
            self.assertTrue(any(row[6] is False for row in res["rows"]))
            self.assertTrue(any(row[6] is True for row in res["rows"]))

            # Verify inspector returns > 15 rows (all 134 rows in one call!)
            insp = asyncio.run(v2_app.api_inspect_staging("sales_forecast", offset=0, limit=2000))
            self.assertEqual(insp["total_rows"], 134)
            self.assertEqual(len(insp["rows"]), 134)
            self.assertFalse(insp["has_more"])

        v2_app.sessions.clear("test_ds")
        iso.con.close()


class ZeroDataPrivacyFirewallTests(unittest.TestCase):
    """Verifies the Zero-Data Privacy Firewall: cloud LLMs are schema-only SQL generators."""

    def setUp(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        import memory_logger
        import providers

        providers._COOLDOWN_UNTIL.clear()
        # Keep test traffic out of the real egress audit trail
        self._egress_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._egress_tmp.cleanup)
        self._egress_patch = patch.object(
            memory_logger, "EGRESS_LOG", Path(self._egress_tmp.name) / "egress.jsonl"
        )
        self._egress_patch.start()
        self.addCleanup(self._egress_patch.stop)
        # Keep full request/response transcripts out of the real audit folder too
        tmp_io = Path(self._egress_tmp.name) / "llm_io"
        tmp_io.mkdir(parents=True, exist_ok=True)
        self._llm_io_patch = patch.object(memory_logger, "LLM_IO_DIR", tmp_io)
        self._llm_io_patch.start()
        self.addCleanup(self._llm_io_patch.stop)

    def _collect_sse_result(self, coro_or_resp):
        return LiveDBAndCriticTests()._collect_sse_result(coro_or_resp)

    # 1. System prompt must contain zero live values -----------------------------
    def test_system_prompt_is_schema_only_with_zero_live_values(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        import duckdb

        import app as v2_app
        from db_engine import MultiDBEngine
        from staging_reconciler import ingest_tabular_to_staging

        with tempfile.TemporaryDirectory() as tmp:
            prod_path = Path(tmp) / "secret_prod.duckdb"
            con = duckdb.connect(str(prod_path))
            con.execute(
                "CREATE TABLE fact_sales_line (line_id INT, sale_date DATE, net_amt DOUBLE, note VARCHAR)"
            )
            con.execute(
                "INSERT INTO fact_sales_line VALUES "
                "(1, DATE '2021-03-04', 424242.42, 'TOP_SECRET_CELL_VALUE'), "
                "(2, DATE '2021-03-05', 515151.51, 'TOP_SECRET_CELL_VALUE_2')"
            )
            con.execute("CREATE TABLE dim_date (date_id DATE, fiscal_year INT, fiscal_quarter VARCHAR)")
            con.execute("INSERT INTO dim_date VALUES (DATE '2021-03-04', 2021, 'Q4_SECRET')")
            con.close()

            eng = MultiDBEngine()
            eng.attach_file(prod_path)
            ingest_tabular_to_staging(
                eng,
                ["Rep Date", "Rep Net Sales", "Rep Label"],
                [
                    ["2021-03-04", "999999.99", "REPORT_SECRET_VALUE"],
                    ["2021-03-05", "888888.88", "REPORT_SECRET_VALUE"],
                ],
                table_name="secret_report",
            )

            # db_engine metadata helpers expose names/types only: no counts, no bounds
            self.assertEqual(
                eng.live_data_range(),
                f"Available Tables ({len(eng.schema)}): {', '.join(eng.schema.keys())}",
            )
            staging_meta = eng.staging_schema_metadata()
            self.assertIn("staging.secret_report", staging_meta)
            self.assertIn("rep_net_sales", staging_meta)
            self.assertNotIn("2 rows", staging_meta)

            with patch.object(v2_app, "db_engine", eng):
                sql_prompts = [
                    v2_app._build_system_prompt("Asia/Qatar", "privacy_sid", execution_mode="auto"),
                    v2_app._build_system_prompt("Asia/Qatar", "privacy_sid", execution_mode="hybrid"),
                    v2_app._build_system_prompt("Asia/Qatar", "privacy_sid", execution_mode="sql_only"),
                ]
                chat_prompt = v2_app._build_system_prompt("Asia/Qatar", "privacy_sid", execution_mode="chat_only")

            for prompt in sql_prompts:
                self.assertIn("SCHEMA-ONLY SQL GENERATOR", prompt)
                self.assertIn("Available Tables", prompt)
            self.assertIn("SCHEMA-ONLY SQL GENERATOR", chat_prompt)
            self.assertNotIn("Available Tables", chat_prompt)

            for prompt in sql_prompts + [chat_prompt]:
                for leaked in (
                    "424242.42",
                    "515151.51",
                    "TOP_SECRET_CELL_VALUE",
                    "Q4_SECRET",
                    "999999.99",
                    "888888.88",
                    "REPORT_SECRET_VALUE",
                    "2 rows",
                    "3 rows",
                ):
                    self.assertNotIn(leaked, prompt, f"System prompt leaked live data: {leaked}")

            # The one allowed data-level fact: a single date range, so user-requested
            # periods ('last week', 'this quarter') map onto the loaded data.
            for prompt in sql_prompts:
                self.assertIn("DATA COVERAGE", prompt)
                self.assertIn("2021-03-04 to 2021-03-05", prompt)
                self.assertEqual(prompt.count("2021-03-"), 2, "only the date range may reach the prompt")
            self.assertNotIn("2021-03-04", chat_prompt)
            self.assertNotIn("DATA COVERAGE", chat_prompt)
            eng.con.close()

    # 2. Outbound firewall blocks tabular / result payloads ----------------------
    def test_zero_data_egress_blocks_cloud_tabular_payloads(self):
        import asyncio
        from unittest.mock import patch

        from providers import (
            CLOUD_PROVIDERS,
            _assert_zero_data_egress,
            _call_single,
            generate_with_failover,
        )

        self.assertEqual(CLOUD_PROVIDERS, {"gemini", "groq", "openrouter"})

        tsv = "date\tnet_sales\n2025-01-01\t100.00\n2025-01-02\t999.99"
        csv_rows = "date,net_sales,branch\n2025-01-01,100.00,B01\n2025-01-02,999.99,B02"
        pipe_rows = "| date | net_sales |\n|---|---|\n| 2025-01-01 | 100.00 |\n| 2025-01-02 | 999.99 |"
        result_dump = (
            "Thinking & Execution Steps\n"
            "Turn #3 | Model: gemini:gemini-2.5-flash\n"
            "Executed DuckDB query in 4.2 ms -> 12 row(s)\n"
        )

        for prov in sorted(CLOUD_PROVIDERS):
            for payload in (tsv, csv_rows, pipe_rows):
                with self.assertRaises(PermissionError) as ctx:
                    _assert_zero_data_egress(prov, "Reply with JSON.", payload)
                self.assertIn("ZERO-DATA FIREWALL", str(ctx.exception))
            with self.assertRaises(PermissionError):
                _assert_zero_data_egress(prov, "Reply with JSON.", result_dump)

        # Schema-only instructions and ordinary prose are allowed
        schema_only = (
            "Schema: fact_sales_line(line_id INTEGER, sale_date DATE, net_amt DOUBLE)\n"
            "Question: total net sales by branch for last month, ordered by region"
        )
        # A date range (one or two values) is allowed; a whole row or table is not.
        with_coverage = (
            "Schema: fact_sales_line(line_id INTEGER, sale_date DATE, net_amt DOUBLE)\n"
            "DATA COVERAGE: the main fact table holds dates from 2021-03-04 to 2021-03-05.\n"
            "Question: show net sales for last week"
        )
        for prov in sorted(CLOUD_PROVIDERS):
            _assert_zero_data_egress(prov, "Reply with JSON.", schema_only)
            _assert_zero_data_egress(prov, "Reply with JSON.", with_coverage)
        # The local model runs on the user's machine and is not a cloud provider
        _assert_zero_data_egress("ollama", "Reply with JSON.", tsv)

        # Blocked payloads must never even construct an HTTP request
        constructed = {"n": 0}

        class _NoHttpClient:
            def __init__(self, *args, **kwargs):
                constructed["n"] += 1
                raise AssertionError("Blocked payload must never reach httpx")

        with patch("providers.httpx.AsyncClient", _NoHttpClient):
            with self.assertRaises(PermissionError):
                asyncio.run(_call_single("gemini:gemini-2.5-flash", "Reply with JSON.", tsv))
        self.assertEqual(constructed["n"], 0)

        # Failover must abort instead of forwarding the same payload to another cloud provider
        calls = []

        async def boom(spec, system, user, **kwargs):
            calls.append(spec)
            raise PermissionError(
                "ZERO-DATA FIREWALL: Blocked outbound cloud call containing tabular data or query results."
            )

        with patch("providers._call_single", side_effect=boom):
            with self.assertRaises(PermissionError):
                asyncio.run(generate_with_failover("gemini:gemini-2.5-flash", "Reply with JSON.", tsv))
        self.assertEqual(len(calls), 1)

    def test_provider_health_ping_uses_static_prompt_only(self):
        import asyncio
        from unittest.mock import patch

        import providers

        seen = []

        async def fake_single(spec, system, user, **kwargs):
            seen.append((spec, system, user))
            return "OK", ""

        class _FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"models": [{"name": "qwen2.5-coder:3b"}, {"name": "qwen3.5:4b"}]}

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, *args, **kwargs):
                return _FakeResp()

        with patch("providers._call_single", side_effect=fake_single), patch(
            "providers.httpx.AsyncClient", _FakeClient
        ):
            results = asyncio.run(providers.test_all_providers())

        self.assertTrue(results)
        self.assertTrue(seen)
        for spec, system, user in seen:
            self.assertEqual(user, "ping")
            self.assertEqual(system, "Reply with OK.")

    # 3. Critic payload + prompt history never carry rows/counts -----------------
    def test_critic_payload_and_prompt_history_are_data_free(self):
        from unittest.mock import patch

        import duckdb

        import app as v2_app
        from db_engine import MultiDBEngine

        iso = MultiDBEngine()
        iso.con = duckdb.connect(":memory:")
        iso.con.execute("CREATE TABLE secret_metrics (label VARCHAR, amount DOUBLE)")
        iso.con.execute(
            "INSERT INTO secret_metrics VALUES "
            "('CRITIC_SECRET_CELL', 777777.77), ('CRITIC_SECRET_CELL_2', 888888.88)"
        )
        iso._rebuild_schema()

        sid = "test_zero_data_critic"
        v2_app.sessions.clear(sid)
        calls = []

        async def fake_failover(primary_spec, system, user, **kwargs):
            calls.append({"system": system, "user": user})
            if "Verification Critic" in system:
                return LiveDBAndCriticTests()._mock_res({"verdict": "ACCEPT", "critique": "ok", "fix": ""})
            return LiveDBAndCriticTests()._mock_res(
                {
                    "mode": "HYBRID",
                    "sql": "SELECT label, amount FROM secret_metrics",
                    "chat_response": "This query will list stored metric labels and amounts.",
                }
            )

        with (
            patch.object(v2_app, "db_engine", iso),
            patch.object(v2_app, "generate_with_failover", side_effect=fake_failover),
        ):
            res = self._collect_sse_result(
                v2_app.chat(
                    v2_app.ChatRequest(
                        question="show secret metrics",
                        session_id=sid,
                        critic_enabled=True,
                        critic_model="groq:openai/gpt-oss-120b",
                    )
                )
            )
        self.assertEqual(res["row_count"], 2)
        self.assertEqual(
            res["rows"],
            [["CRITIC_SECRET_CELL", 777777.77], ["CRITIC_SECRET_CELL_2", 888888.88]],
        )

        critic_calls = [c for c in calls if "Verification Critic" in c["system"]]
        self.assertTrue(critic_calls)
        for call in critic_calls:
            self.assertNotIn("Row count", call["user"])
            self.assertNotIn("Columns:", call["user"])
            self.assertNotIn("CRITIC_SECRET_CELL", call["user"])
            self.assertNotIn("777777.77", call["user"])
            self.assertIn("secret_metrics", call["user"])  # schema DDL only

        hist = v2_app.sessions.format_prompt_history(sid)
        self.assertIn("show secret metrics", hist)
        self.assertIn("SELECT label, amount FROM secret_metrics", hist)
        self.assertNotIn("CRITIC_SECRET_CELL", hist)
        self.assertNotIn("777777.77", hist)
        self.assertNotIn("row(s) returned", hist)
        self.assertNotIn("2 row", hist)
        self.assertNotIn("This query will list", hist)

        v2_app.sessions.clear(sid)
        iso.con.close()

    # 4. User prompt scrubbing ---------------------------------------------------
    def test_user_prompt_scrubber_strips_pasted_rows_and_dumps(self):
        from memory_logger import scrub_prompt_data

        raw = (
            "compare this pasted output to the db:\n"
            "Thinking & Execution Steps\n"
            "date\tnet_sales\n"
            "2025-01-01\t100.00\n"
            "2025-01-02\t999.99\n"
            "Result for net_sales: 424242.42\n"
            "and list discrepancies"
        )
        cleaned = scrub_prompt_data(raw)
        self.assertIn("compare this pasted output to the db:", cleaned)
        self.assertIn("and list discrepancies", cleaned)
        for leaked in ("Thinking & Execution Steps", "2025-01-01", "999.99", "424242.42", "Result for net_sales"):
            self.assertNotIn(leaked, cleaned)

        # A single ordinary question containing a comma is never treated as data
        q = "show top 3 products by revenue, 2024"
        self.assertEqual(scrub_prompt_data(q), q)

    def test_chat_strips_residual_data_before_any_llm_call(self):
        from unittest.mock import patch

        import duckdb

        import app as v2_app
        from db_engine import MultiDBEngine

        iso = MultiDBEngine()
        iso.con = duckdb.connect(":memory:")
        iso.con.execute("CREATE TABLE t (id INT, label VARCHAR)")
        iso.con.execute("INSERT INTO t VALUES (1, 'x')")
        iso._rebuild_schema()

        sid = "test_zero_data_chat_scrub"
        v2_app.sessions.clear(sid)
        seen = []

        async def fake_failover(primary_spec, system, user, **kwargs):
            seen.append(user)
            return LiveDBAndCriticTests()._mock_res(
                {
                    "mode": "HYBRID",
                    "sql": "SELECT id, label FROM t",
                    "chat_response": "This query will list rows from t.",
                }
            )

        pasted = (
            "compare these two lines with the db\n"
            "date\tamount\n"
            "2025-02-02\t555555.55\n"
            "which dates are missing?"
        )

        with (
            patch.object(v2_app, "db_engine", iso),
            patch.object(v2_app, "generate_with_failover", side_effect=fake_failover),
        ):
            res = self._collect_sse_result(v2_app.chat(v2_app.ChatRequest(question=pasted, session_id=sid)))

        self.assertTrue(seen)
        for user_msg in seen:
            self.assertNotIn("555555.55", user_msg)
            self.assertNotIn("2025-02-02", user_msg)
            self.assertIn("compare these two lines", user_msg)
        self.assertEqual(res["mode"], "HYBRID")

        v2_app.sessions.clear(sid)
        iso.con.close()

    # 5. Engine error text echoed back to the LLM must be value-free ----------------
    def test_sql_error_retry_prompt_is_value_free(self):
        from unittest.mock import patch

        import duckdb

        import app as v2_app
        from db_engine import MultiDBEngine
        from memory_logger import sanitize_error_text

        err = (
            "Conversion Error: Could not convert string 'ACME CORP LTD' to INT32\n"
            "LINE 1: SELECT CAST(amount AS INT) FROM t WHERE amount > 424242.42"
        )
        clean = sanitize_error_text(err)
        self.assertNotIn("ACME CORP LTD", clean)
        self.assertNotIn("424242.42", clean)
        self.assertIn("Conversion Error", clean)
        self.assertIn("INT32", clean)

        iso = MultiDBEngine()
        iso.con = duckdb.connect(":memory:")
        iso.con.execute("CREATE TABLE secret_rows (id INT, label VARCHAR, amount DOUBLE)")
        iso.con.execute("INSERT INTO secret_rows VALUES (1, 'RETRY_SECRET_CELL', 424242.42)")
        iso._rebuild_schema()

        sid = "test_zero_data_err_retry"
        v2_app.sessions.clear(sid)
        seen: list[str] = []
        state = {"n": 0}

        async def fake_failover(primary_spec, system, user, **kwargs):
            seen.append(user)
            state["n"] += 1
            # First attempt deliberately raises a DuckDB Conversion Error that quotes a cell value
            sql = (
                "SELECT CAST(label AS INT) FROM secret_rows"
                if state["n"] == 1
                else "SELECT id FROM secret_rows"
            )
            return LiveDBAndCriticTests()._mock_res({"mode": "HYBRID", "sql": sql, "chat_response": "desc"})

        with (
            patch.object(v2_app, "db_engine", iso),
            patch.object(v2_app, "generate_with_failover", side_effect=fake_failover),
        ):
            self._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="cast the labels", session_id=sid))
            )

        retry_prompts = [u for u in seen if "Your SQL failed with error:" in u]
        self.assertTrue(retry_prompts, "expected a DuckDB error retry prompt")
        for prompt in retry_prompts:
            self.assertNotIn("RETRY_SECRET_CELL", prompt)
            self.assertNotIn("424242.42", prompt)
            self.assertIn("Conversion Error", prompt)

        v2_app.sessions.clear(sid)
        iso.con.close()

    # 6. Egress audit trail records payloads without their content ------------------
    def test_egress_audit_log_records_payloads_without_content(self):
        import asyncio
        import json as _json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        import memory_logger
        from providers import _call_single

        class _Resp:
            status_code = 200

            def json(self):
                return {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}

        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, *args, **kwargs):
                return _Resp()

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "egress.jsonl"
            with patch.object(memory_logger, "EGRESS_LOG", log_path):
                with patch("providers.httpx.AsyncClient", side_effect=AssertionError("no http")):
                    with self.assertRaises(PermissionError):
                        asyncio.run(
                            _call_single(
                                "gemini:gemini-2.5-flash",
                                "Reply with JSON.",
                                "date\tamount\n2025-01-01\t999.99\n2025-01-02\t888.88",
                            )
                        )
                with patch("providers.httpx.AsyncClient", _Client), patch.dict(
                    "os.environ", {"GEMINI_API_KEY": "test-key"}
                ):
                    txt, _ = asyncio.run(
                        _call_single(
                            "gemini:gemini-2.5-flash",
                            "Reply with JSON.",
                            "Question: total net sales by region?",
                        )
                    )
            self.assertEqual(txt, "OK")
            raw_log = log_path.read_text(encoding="utf-8")
            lines = [_json.loads(line) for line in raw_log.splitlines() if line.strip()]

        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0]["blocked"])
        self.assertTrue(lines[0]["cloud"])
        self.assertTrue(lines[0]["tabular_detected"])
        self.assertFalse(lines[1]["blocked"])
        self.assertFalse(lines[1]["tabular_detected"])
        self.assertFalse(lines[1]["result_dump_detected"])
        self.assertTrue(lines[1]["payload_sha256"])
        # The audit log must never store payload text (only names, lengths, hashes)
        for leaked in ("2025-01-01", "999.99", "888.88", "total net sales by region"):
            self.assertNotIn(leaked, raw_log)


class ForecastInsightAndAuditTests(unittest.TestCase):
    """Forecast follow-ups, plain-English insights, and the full LLM I/O transcript."""

    def test_forecast_followup_horizon_and_word_numbers(self):
        from datetime import date

        from ds_pipeline import _parse_forecast_window, is_ds_followup_request, is_growth_question

        forecast_turn = [{"executed_model": "ds_pipeline_ols"}]
        self.assertTrue(is_ds_followup_request("next two months", forecast_turn))
        self.assertFalse(is_ds_followup_request("next two months", [{"executed_model": "gemini"}]))
        self.assertFalse(is_ds_followup_request("do it datewise half of the month", forecast_turn))

        horizon, start, end, _ = _parse_forecast_window("predict for the next two months", date(2026, 11, 30))
        self.assertEqual(horizon, 60)
        self.assertEqual(start, date(2026, 12, 1))
        self.assertEqual(end, date(2027, 1, 29))

        self.assertTrue(is_growth_question("are the sales even growing or not?"))
        self.assertFalse(is_growth_question("which product is trending the most?"))

    def test_forecast_with_explanation_is_still_a_forecast(self):
        """Regression: "predict … and explain the trend" used to be demoted to chat.

        The first run answered "time-series forecasting requires fitting regression…" while a
        later repeat of the same question produced a forecast — a self-contradiction caused by
        the word "explain" appearing in this gate.
        """
        from ds_pipeline import is_ds_prediction_request

        self.assertTrue(
            is_ds_prediction_request(
                "Predict the next 30 days of net_sales with a 95% confidence band and explain what drives the trend"
            )
        )
        self.assertTrue(is_ds_prediction_request("Forecast the coming 6 weeks of revenue for region North"))
        self.assertTrue(is_ds_prediction_request("predict the sales for the next month"))
        # Post-hoc analysis of an existing forecast stays out of the pipeline
        self.assertFalse(is_ds_prediction_request("Why is the forecast so low? explain it"))
        self.assertFalse(is_ds_prediction_request("query staging.sales_forecast and show all rows"))

    def test_single_pasted_row_is_blocked_for_cloud(self):
        from providers import CLOUD_PROVIDERS, _assert_zero_data_egress

        single_row = "2025-01-01, 100.00, 12, 999.99, 3.5, 88"
        for prov in sorted(CLOUD_PROVIDERS):
            with self.assertRaises(PermissionError):
                _assert_zero_data_egress(prov, "Reply with JSON.", f"Here is the row: {single_row}")
        # Ordinary questions with a number or two stay allowed
        _assert_zero_data_egress(
            "gemini", "Reply with JSON.",
            "Question: top 3 products in 2026 for region North, ordered by net sales",
        )

    def test_full_llm_io_transcript_and_secret_redaction(self):
        import asyncio
        import json as _json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        import memory_logger
        import providers

        async def fake_call(spec, system, user, **kwargs):
            return '{"mode": "CHAT_ONLY", "chat_response": "ok", "sql": ""}', ""

        with tempfile.TemporaryDirectory() as tmp:
            io_dir = Path(tmp)
            # Full transcripts are opt-in (AUDIT_STORE_PROMPTS=1); the default stores
            # lengths and digests only. This test covers the opt-in transcript mode.
            with patch.object(memory_logger, "LLM_IO_DIR", io_dir), patch.object(
                providers, "_call_single", fake_call
            ), patch.dict("os.environ", {"AUDIT_STORE_PROMPTS": "1"}):
                asyncio.run(
                    providers.generate_with_failover(
                        "gemini:gemini-2.5-flash", "SYSTEM PROMPT", "Question: top 3 products",
                        purpose="chat",
                    )
                )
                files = sorted(io_dir.glob("llm_io_*.jsonl"))
                self.assertEqual(len(files), 1)
                records = [_json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines() if line.strip()]
                memory_logger.log_llm_exchange(
                    provider="gemini", model="gemini-2.5-flash",
                    system="sys", user="key AIzaSyD-EXAMPLEKEY012345678901234567",
                    response="done", cloud=True,
                )
                raw = files[0].read_text(encoding="utf-8")

        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["prompts_stored"])
        self.assertEqual(records[0]["system_prompt"], "SYSTEM PROMPT")
        self.assertEqual(records[0]["user_prompt"], "Question: top 3 products")
        self.assertIn("CHAT_ONLY", records[0]["response_text"])
        self.assertTrue(records[0]["ok"] and records[0]["cloud"])
        # A credential pasted into a prompt must never be persisted
        self.assertNotIn("AIzaSyD-EXAMPLEKEY", raw)
        self.assertIn("<redacted-gemini-key>", raw)


class ResultInterpretationAndAuditTests(unittest.TestCase):
    """The local result reader (zero egress) and per-purpose audit attribution."""

    def test_single_value_result(self):
        from result_interpreter import interpret_results

        txt = interpret_results("how many tables?", ["table_count"], [[10]])
        self.assertIn("table_count = 10", txt)

    def test_two_way_comparison_names_the_worse_decline(self):
        from result_interpreter import interpret_results

        cols = ["product_name", "net_sales_recent", "pct_change"]
        rows = [["Pro Desk", 12345.0, -12.4], ["Pro Sneaker", 8100.0, -3.1]]
        txt = interpret_results("pro desk or pro sneaker which one is more declining?", cols, rows)
        self.assertIn("Pro Desk", txt)
        self.assertIn("falling faster", txt)
        self.assertIn("-12.4%", txt)

    def test_ranking_by_biggest_drop(self):
        from result_interpreter import interpret_results

        cols = ["product_name", "units_change"]
        rows = [["Alpha", -500.0], ["Beta", -120.0], ["Gamma", -40.0]]
        txt = interpret_results("which products lost the most units?", cols, rows)
        self.assertTrue(txt.startswith("Biggest drop"), txt)
        # Most negative first: Alpha, then Beta — never the -40 row.
        self.assertLess(txt.index("Alpha"), txt.index("Beta"))
        self.assertLess(txt.index("Beta"), txt.index("Gamma"))

    def test_time_series_reading_uses_first_and_last_window(self):
        from result_interpreter import interpret_results

        cols = ["sale_date", "net_sales"]
        # Newest-first (ORDER BY DESC) must still read chronologically.
        rows = [[f"2026-01-{d:02d}", 100.0 + 10.0 * (d - 1)] for d in range(10, 0, -1)]
        txt = interpret_results("plot net sales", cols, rows)
        self.assertIn("2026-01-01", txt)
        self.assertIn("averaged", txt)
        self.assertIn("+90.0%", txt)

    def test_reader_stays_silent_when_shape_is_not_readable(self):
        from result_interpreter import interpret_results

        cols = ["employee_id", "role"]
        rows = [[i, "Cashier" if i % 2 else "Manager"] for i in range(1, 121)]
        self.assertEqual(interpret_results("show employees", cols, rows), "")

    def test_egress_event_records_purpose(self):
        import json as _json

        import memory_logger

        memory_logger.log_egress_event(
            "gemini", "gemini-2.5-flash", "sys", "Question: top products",
            cloud=True, purpose="critic",
        )
        rec = _json.loads(memory_logger.EGRESS_LOG.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(rec["purpose"], "critic")
        self.assertNotIn("top products", _json.dumps(rec))

    def test_failover_threads_purpose_to_provider(self):
        import asyncio

        import providers

        seen: dict = {}

        async def fake_call(spec, system, user, **kwargs):
            seen.update(kwargs)
            return "ok", ""

        with patch.object(providers, "_call_single", fake_call):
            asyncio.run(
                providers.generate_with_failover(
                    "gemini:gemini-2.5-flash", "sys", "Question: top products", purpose="critic",
                )
            )
        self.assertEqual(seen.get("purpose"), "critic")


class LeakGuardTests(unittest.TestCase):
    """Shape-based leak detection, incident logging, and false-positive control."""

    def test_json_ndjson_kv_and_box_dumps_are_blocked(self):
        import json as _json

        from providers import CLOUD_PROVIDERS, _assert_zero_data_egress

        payloads = [
            _json.dumps([
                {"sale_date": "2026-11-01", "net_sales": 12345.67, "branch_id": 12},
                {"sale_date": "2026-11-02", "net_sales": 22222.50, "branch_id": 13},
            ]),
            '{"sale_date": "2026-11-01", "net_sales": 12345.67, "branch_id": 12}',
            (
                "sale_date: 2026-11-01, net_sales: 12345.67, branch_id: 12\n"
                "sale_date: 2026-11-02, net_sales: 22222.50, branch_id: 13"
            ),
            "\u250c\u2500\u2500\u2500\u2500\u252c\u2500\u2500\u2500\u2500\u2510\n"
            "\u2502 1 \u2502 12345.67 \u2502\n"
            "\u2502 2 \u2502 22222.50 \u2502",
        ]
        for prov in sorted(CLOUD_PROVIDERS):
            for payload in payloads:
                with self.assertRaises(PermissionError):
                    _assert_zero_data_egress(prov, "Reply with JSON.", payload)

    def test_own_system_prompt_never_trips_the_firewall(self):
        """The app's own numbered instructions and sanitized history are not user data.

        Regression: these two shapes blocked 22 of 45 real cloud calls, including 8 repeats
        of one identical question, because prompt prose was scored like a result dump.
        """
        import leak_guard
        from providers import CLOUD_PROVIDERS, _assert_zero_data_egress

        system_prompt = (
            "You are a **Power BI, DBMS, and SQL Analytics Assistant**.\n"
            "2. GENERATE SQL FOR EVERY DATA QUESTION: For ANY question about table counts, "
            "schemas, row counts, metrics, OR follow-up challenges ('are you sure?', "
            "'check again', 'verify'), generate SQL that runs against live DuckDB. For table "
            "count questions, use: `SELECT COUNT(*) AS table_count FROM information_schema.tables`.\n"
            "3. Never write placeholder variables like `$X`; describe what the query computes.\n"
            "Turn 2 Prior SQL (reference only, re-query DB for results): WITH june_sales AS "
            "(SELECT EXTRACT(DAY FROM sale_date) AS day_of_month, SUM(net_sales) AS june_net_sales "
            "FROM agg_daily_branch_kpi WHERE EXTRACT(MONTH FROM sale_date) = 6 GROUP BY 1)\n"
            "Loaded Schema:\nCREATE TABLE agg_daily_branch_kpi (sale_date DATE, net_sales DOUBLE);"
        )
        user_prompt = "Summarize branch health: net sales, return rate %, and stockout count by branch"

        verdict = leak_guard.classify_payload(system_prompt, user_prompt)
        self.assertFalse(verdict["blocking"], verdict["reasons"])
        self.assertEqual(verdict["verdict"], "clean")
        for prov in sorted(CLOUD_PROVIDERS):
            _assert_zero_data_egress(prov, system_prompt, user_prompt)

        # Same guarantees on a second identical call (no history-dependent flapping).
        for prov in sorted(CLOUD_PROVIDERS):
            _assert_zero_data_egress(prov, system_prompt, user_prompt)

    def test_shape_strong_detectors_still_block_inside_system_text(self):
        """Trusting prompt prose must not weaken record-shaped detection."""
        from providers import CLOUD_PROVIDERS, _assert_zero_data_egress

        rows_json = '[{"sale_date": "2026-11-01", "net_sales": 98765.43, "branch_id": 12}]'
        for prov in sorted(CLOUD_PROVIDERS):
            with self.assertRaises(PermissionError):
                _assert_zero_data_egress(prov, f"Context:\n{rows_json}", "Summarize this")

    def test_blocked_payload_writes_masked_incident_and_egress_record(self):
        import asyncio
        import json as _json

        import memory_logger
        from providers import _call_single

        rows = _json.dumps([{"sale_date": "2026-11-01", "net_sales": 98765.43, "branch_id": 12}])
        with self.assertRaises(PermissionError):
            asyncio.run(
                _call_single("gemini:gemini-2.5-flash", "Reply with JSON.", rows, purpose="chat")
            )

        raw = memory_logger.LEAK_INCIDENTS_LOG.read_text(encoding="utf-8")
        incident = _json.loads(raw.splitlines()[-1])
        self.assertEqual(incident["event"], "data_leak_blocked")
        self.assertEqual(incident["action"], "blocked_not_sent")
        self.assertIn("json_records", incident["detectors"])
        self.assertEqual(incident["verdict"], "leak")
        # Evidence shows the shape only: no cell value may reach the incident log.
        for leaked in ("2026-11-01", "98765.43"):
            self.assertNotIn(leaked, raw)

        egress = _json.loads(memory_logger.EGRESS_LOG.read_text(encoding="utf-8").splitlines()[-1])
        self.assertTrue(egress["blocked"])
        self.assertEqual(egress["leak_verdict"], "leak")
        self.assertIn("json_records", egress["leak_detectors"])

    def test_normal_schema_and_date_context_prompt_is_clean(self):
        import leak_guard

        system = (
            "=== MANDATORY ZERO-DATA PRIVACY FIREWALL ===\n"
            'Respond ONLY with JSON: {"mode": "CHAT_ONLY", "chat_response": "...", "sql": ""}\n'
            "- Last Weekdays: last Monday=2026-11-30, last Tuesday=2026-12-01, "
            "last Wednesday=2026-12-02, last Thursday=2026-11-26, last Friday=2026-11-27, "
            "last Saturday=2026-11-28, last Sunday=2026-11-29\n"
            "- Second-Last Weekdays: second last Monday=2026-11-23, "
            "second last Tuesday=2026-11-24, second last Wednesday=2026-11-25\n"
            "Available Tables (2): agg_daily_branch_kpi, dim_branch\n"
            "Staging Tables:\n"
            "- staging.audit: s_no BIGINT, sale_date DATE, total_net_sales DOUBLE "
            "| join/key candidates: sale_date\n"
            "- staging.uploads: id BIGINT, amount DOUBLE | join/key candidates: id\n"
            "Loaded Schema:\nagg_daily_branch_kpi(sale_date DATE, net_sales DOUBLE)\n"
            "Rules: 1. Use mode='CHAT_ONLY' for greetings. 2. Never invent columns.\n"
        )
        user = (
            "WITH d AS (SELECT sale_date, SUM(net_sales) AS s FROM agg_daily_branch_kpi "
            "GROUP BY 1) SELECT * FROM d ORDER BY 1"
        )
        verdict = leak_guard.classify_payload(system, user)
        self.assertFalse(verdict["blocking"], verdict["reasons"])
        self.assertEqual(verdict["verdict"], "clean", verdict["reasons"])

        # A single row-shaped line is flagged for the audit trail but not blocked.
        single = leak_guard.classify_payload("", "| North | 12 |")
        self.assertEqual(single["verdict"], "suspect")
        self.assertFalse(single["blocking"])

        # Ordinary questions with numbers stay clean.
        q = leak_guard.classify_payload("", "top 3 products in 2026 for region North, ordered by net sales")
        self.assertEqual(q["verdict"], "clean")


class AntiRepetitionAndComparisonChartTests(unittest.TestCase):
    def test_month_comparison_never_hijacked_by_ds_and_chart_pivots_categories(self):
        from ds_pipeline import build_chart_from_results, is_ds_prediction_request

        q = "compare the net sales of june and net sales of july for each day and find the difference how the sales performed for both the months in the coinciding dates and plot the graph for it"
        self.assertFalse(is_ds_prediction_request(q))

        from ds_pipeline import is_ds_followup_request
        fake_hist = [{"executed_model": "ds_pipeline_ols", "user_prompt": "predict the sales for the next month"}]
        self.assertFalse(is_ds_followup_request("Compare the net sales of June and July for each day with their difference and plot the graph", fake_hist))
        self.assertTrue(is_ds_followup_request("next two months", fake_hist))

        # Long-format categorical result (sale_date, net_sales, month_name) auto-pivots into 2 series
        cols = ["sale_date", "total_net_sales", "month_name"]
        rows = [
            ["2026-06-04", 100.0, "June"],
            ["2026-06-05", 120.0, "June"],
            ["2026-07-04", 130.0, "July"],
            ["2026-07-05", 140.0, "July"],
        ]
        chart = build_chart_from_results(cols, rows, title="June vs July")
        self.assertIsNotNone(chart)
        self.assertEqual([s["name"] for s in chart["series"]], ["June", "July"])

    def test_consecutive_identical_sql_is_penalized(self):
        from unittest.mock import patch
        import app as v2_app

        sid = "test_anti_repeat"
        v2_app.sessions.clear(sid)
        step = {"n": 0}

        async def fake_failover(primary_spec, system, user, **kwargs):
            step["n"] += 1
            if step["n"] == 1:
                return LiveDBAndCriticTests()._mock_res({"mode": "HYBRID", "sql": "SELECT 1 AS a", "chat_response": "First."})
            if step["n"] == 2:
                # Model repeats identical SQL on a new prompt -> app must penalize & retry
                return LiveDBAndCriticTests()._mock_res({"mode": "HYBRID", "sql": "SELECT 1 AS a", "chat_response": "Repeated."})
            return LiveDBAndCriticTests()._mock_res({"mode": "HYBRID", "sql": "SELECT 2 AS b", "chat_response": "Updated."})

        with patch.object(v2_app, "generate_with_failover", side_effect=fake_failover):
            r1 = LiveDBAndCriticTests()._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="first question", session_id=sid))
            )
            self.assertEqual(r1["rows"], [[1]])

            r2 = LiveDBAndCriticTests()._collect_sse_result(
                v2_app.chat(v2_app.ChatRequest(question="now give me something else", session_id=sid))
            )
            self.assertEqual(r2["rows"], [[2]])
            self.assertEqual(step["n"], 3)

        v2_app.sessions.clear(sid)

    def test_two_way_picks_net_sales_over_days_count(self):
        from result_interpreter import interpret_results

        cols = ["day_type", "days_count", "total_net_sales", "avg_daily_net_sales", "total_receipts"]
        rows = [
            ["Weekend", 52, 1437963.01, 27653.13, 1466.0],
            ["Weekday", 128, 3442260.82, 26892.66, 3534.0],
        ]
        s_tot = interpret_results("weekend vs weekday total for net sales?", cols, rows)
        self.assertIn("total_net_sales:", s_tot)
        self.assertIn("1.44M", s_tot)
        self.assertIn("3.44M", s_tot)

        s_avg = interpret_results("weekend vs weekday average daily net sales", cols, rows)
        self.assertIn("avg_daily_net_sales:", s_avg)
        self.assertIn("27.7k", s_avg)

    def test_deterministic_stockout_risk_same_grain_and_unrounded_math(self):
        import duckdb
        from db_engine import MultiDBEngine
        from ds_pipeline import is_stockout_risk_request, run_deterministic_stockout_risk

        self.assertTrue(is_stockout_risk_request("Which branch-product combinations are at highest stockout risk given recent daily sales velocity?"))
        self.assertTrue(is_stockout_risk_request("which brand and product combo has the highest risk of stockout?"))
        self.assertFalse(is_stockout_risk_request("why is stockout risk 24.5 days?"))

        iso = MultiDBEngine()
        iso.con = duckdb.connect(":memory:")
        iso.con.execute("CREATE TABLE dim_branch (branch_id INT, branch_code VARCHAR, branch_name VARCHAR)")
        iso.con.execute("CREATE TABLE dim_product (product_id INT, brand VARCHAR, sku VARCHAR, product_name VARCHAR)")
        iso.con.execute("CREATE TABLE fact_inventory_daily (snapshot_date DATE, branch_id INT, product_id INT, stock_on_hand INT, reorder_point INT)")
        iso.con.execute("CREATE TABLE fact_sales_line (sale_date DATE, branch_id INT, product_id INT, quantity INT, is_return BOOLEAN)")
        iso.con.execute("CREATE TABLE fact_purchase_order_line (branch_id INT, product_id INT, expected_date DATE, quantity INT)")

        iso.con.execute("INSERT INTO dim_branch VALUES (131, 'BR-0131', 'Branch 131 South'), (25, 'BR-0025', 'Branch 25 North')")
        iso.con.execute("INSERT INTO dim_product VALUES (9, 'MaxTech', 'SKU-00009', 'Max Headset #9'), (5, 'VenixGear', 'SKU-00005', 'Pro Sneakers #5')")
        iso.con.execute("INSERT INTO fact_inventory_daily VALUES (DATE '2026-11-30', 131, 9, 7, 15), (DATE '2026-11-30', 25, 5, 5, 15), (DATE '2026-11-30', 131, 5, 95, 15)")
        # Branch 131 / Product 9 sold 4 units in last 14d -> 7 / (4/14.0) = 24.5 days!
        # Branch 25 / Product 5 sold 0 units (all 16 units of Product 5 were at Branch 131!)
        iso.con.execute("INSERT INTO fact_sales_line VALUES (DATE '2026-11-20', 131, 9, 4, FALSE), (DATE '2026-11-21', 131, 5, 16, FALSE)")
        # 14 units of Product 9 are on the way to Branch 131, due two days after the snapshot.
        iso.con.execute("INSERT INTO fact_purchase_order_line VALUES (131, 9, DATE '2026-12-02', 14)")

        iso.databases = {"test": {"tables": {
            "dim_branch": {"columns": [], "row_count": 2},
            "dim_product": {"columns": [], "row_count": 2},
            "fact_inventory_daily": {"columns": [], "row_count": 3},
            "fact_sales_line": {"columns": [], "row_count": 2},
            "fact_purchase_order_line": {"columns": [
                {"name": "branch_id", "type": "INTEGER"},
                {"name": "product_id", "type": "INTEGER"},
                {"name": "expected_date", "type": "DATE"},
                {"name": "quantity", "type": "INTEGER"},
            ], "row_count": 1},
        }}}
        iso._rebuild_schema()

        # 1. Branch+Product grain: same-grain rate (7 / (4/14.0) = 24.5) and no pair is hidden.
        res_bp = run_deterministic_stockout_risk(iso, "Which branch-product combinations are at highest stockout risk?")
        self.assertTrue(res_bp["ok"], res_bp.get("error"))
        cols = res_bp["columns"]
        i_b, i_p = cols.index("branch_id"), cols.index("product_id")
        i_days, i_status = cols.index("estimated_days_remaining"), cols.index("risk_status")
        i_inbound = cols.index("inbound_qty")
        rows = {(r[i_b], r[i_p]): r for r in res_bp["rows"]}

        # Branch 25 / Product 5 has zero branch sales: it must still be listed, with a status.
        self.assertIn((25, 5), rows)
        self.assertEqual(rows[(25, 5)][i_status], "NO_SALES")
        self.assertIsNone(rows[(25, 5)][i_days])
        # The open order is detected and added to the days of cover: (7 + 14) / (4/14.0) = 73.5
        self.assertTrue(res_bp["has_open_orders"])
        self.assertEqual(rows[(131, 9)][i_inbound], 14)
        self.assertEqual(rows[(131, 9)][i_days], 73.5)

        # 2. Brand+Product grain: stock (5+95=100) and sales (16) summed company-wide.
        res_brand = run_deterministic_stockout_risk(iso, "which brand and product combo has the highest risk of stockout?")
        self.assertTrue(res_brand["ok"], res_brand.get("error"))
        bcols = res_brand["columns"]
        b_i_p, b_i_days = bcols.index("product_id"), bcols.index("estimated_days_remaining")
        b_i_stock = bcols.index("stock_on_hand")
        brows = {r[b_i_p]: r for r in res_brand["rows"]}
        self.assertEqual(brows[5][b_i_stock], 100)
        self.assertEqual(brows[5][b_i_days], 87.5)
        # Product 9 keeps its open order: (7 + 14) / (4/14.0) = 73.5
        self.assertEqual(brows[9][b_i_stock], 7)
        self.assertEqual(brows[9][b_i_days], 73.5)
        iso.con.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
