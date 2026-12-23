"""Unit tests for the hosted API v1: schema pack, SQL checks, answer types, feedback."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

_TMP = tempfile.TemporaryDirectory()
_ROOT = Path(_TMP.name)
os.environ.setdefault("LOG_LEVEL", "ERROR")
os.environ.setdefault("AUDIT_STORE_PROMPTS", "0")
# Import order with test_http_api must not change this module's import-time config.
os.environ.setdefault("RESTRICTED_TABLES", "secret_table")

import memory_logger  # noqa: E402

(_ROOT / "sessions").mkdir(parents=True, exist_ok=True)
(_ROOT / "llm_io").mkdir(parents=True, exist_ok=True)
for _name, _value in (
    ("LOGS_DIR", _ROOT / "sessions"),
    ("LLM_IO_DIR", _ROOT / "llm_io"),
    ("EGRESS_LOG", _ROOT / "egress.jsonl"),
    ("LEAK_INCIDENTS_LOG", _ROOT / "leak_incidents.jsonl"),
):
    patch.object(memory_logger, _name, _value).start()

import api_store  # noqa: E402
import app as v2  # noqa: E402
import exec_feedback  # noqa: E402
import schema_pack  # noqa: E402
from db_engine import MultiDBEngine  # noqa: E402

USER = {"id": "u_api_test", "username": "api-tester", "role": "viewer"}


def _llm(text: str) -> dict:
    return {
        "text": text,
        "executed_provider": "gemini",
        "executed_model": "gemini-2.5-flash",
        "executed_spec": "gemini:gemini-2.5-flash",
        "used_fallback": False,
        "fallback_reason": None,
        "latency_ms": 10,
    }


def _ask(prompt: str, mode: str = "auto") -> dict:
    req = v2.AskRequest(prompt=prompt, mode=mode)
    return asyncio.run(v2._generate_sql_payload(req, USER, "127.0.0.1"))


class SchemaPackTests(unittest.TestCase):
    def test_pack_loads_verified_and_exposes_structure(self):
        pack = schema_pack.load_pack(strict=True, force=True)
        self.assertIn("BI_DSR_Analytics", pack.tables)
        self.assertIn("BusinessDate", pack.tables["BI_DSR_Analytics"])
        self.assertIn("BI_DSR_Session", pack.tables)
        self.assertNotIn("CONSTRAINT", " ".join(pack.tables["BI_DSR_Analytics"]))
        block = pack.prompt_block()
        self.assertIn("SCHEMA PACK", block)
        self.assertIn("Business rules:", block)

    def test_checksum_detects_an_edit(self):
        pack = schema_pack.load_pack(force=True)
        self.assertEqual(pack.checksum, schema_pack.stamp())

    def test_check_select_accepts_a_query_and_reports_unknown_column(self):
        pack = schema_pack.load_pack(force=True)
        ok, err, warns = schema_pack.check_select(
            "SELECT TOP (5) BranchName, SUM(Net) AS total FROM BI_DSR_Analytics "
            "WHERE IsDeleted = 0 GROUP BY BranchName ORDER BY total DESC",
            pack,
        )
        self.assertTrue(ok, err)
        self.assertEqual(warns, [])
        ok, _err, warns = schema_pack.check_select(
            "SELECT BranchNamee FROM BI_DSR_Analytics", pack
        )
        self.assertTrue(ok)
        self.assertTrue(any("BranchNamee" in w for w in warns))

    def test_check_select_blocks_writes_and_unknown_tables(self):
        pack = schema_pack.load_pack(force=True)
        ok, err, _ = schema_pack.check_select("DROP TABLE BI_DSR_Analytics", pack)
        self.assertFalse(ok)
        ok, err, _ = schema_pack.check_select("DELETE FROM BI_DSR_Analytics", pack)
        self.assertFalse(ok)
        ok, err, _ = schema_pack.check_select("SELECT * FROM secret_table", pack)
        self.assertFalse(ok)
        self.assertIn("Unknown table", err)
        ok, err, _ = schema_pack.check_select("SELECT 1; SELECT 2", pack)
        self.assertFalse(ok)

    def test_relative_periods_are_anchored_on_the_data_end(self):
        pack = schema_pack.load_pack(force=True)
        # The real pack holds no date range, so the prompt tells the model to anchor on
        # MAX(BusinessDate) instead of inventing dates here.
        self.assertFalse(pack.coverage_text())
        self.assertEqual(schema_pack.resolve_period("net sales last week", pack), "")
        self.assertIn("MAX(BusinessDate)", pack.prompt_block())

    def test_internal_catalog_names_are_removed(self):
        pack = schema_pack.load_pack(force=True)
        sql, removed = schema_pack.normalize_sql(
            "SELECT BranchName FROM prod.main.BI_DSR_Analytics", pack
        )
        self.assertEqual(sql, "SELECT BranchName FROM BI_DSR_Analytics")
        self.assertEqual(removed, ["removed catalog prefix prod.main.BI_DSR_Analytics"])

    def test_dbo_prefix_is_removed_for_sql_server(self):
        pack = schema_pack.load_pack(force=True)
        sql, removed = schema_pack.normalize_sql(
            "SELECT TOP (5) BranchName FROM dbo.BI_DSR_Analytics", pack
        )
        self.assertNotIn("dbo.", sql.lower())
        self.assertIn("BI_DSR_Analytics", sql)
        self.assertEqual(removed, ["removed catalog prefix dbo.BI_DSR_Analytics"])

    def test_last_month_window_covers_one_month(self):
        pack = schema_pack.load_pack(force=True)
        anchor = "(SELECT MAX(BusinessDate) FROM BI_DSR_Analytics)"
        shifted = (
            "SELECT 1 FROM BI_DSR_Analytics WHERE BusinessDate >= DATEADD(month, -1, "
            f"DATEFROMPARTS(YEAR(DATEADD(month, -1, {anchor})), "
            f"MONTH(DATEADD(month, -1, {anchor})), 1))"
        )
        sql, notes = schema_pack.normalize_sql(shifted, pack)
        self.assertEqual(sql.upper().count("DATEFROMPARTS"), 1)
        self.assertEqual(len(notes), 1)
        self.assertIn("one month", notes[0])
        # A correct window is left alone.
        good = (
            "SELECT 1 FROM BI_DSR_Analytics WHERE BusinessDate >= DATEADD(month, -1, "
            "DATEFROMPARTS(YEAR((SELECT MAX(BusinessDate) FROM BI_DSR_Analytics)), "
            "MONTH((SELECT MAX(BusinessDate) FROM BI_DSR_Analytics)), 1))"
        )
        unchanged, no_notes = schema_pack.normalize_sql(good, pack)
        self.assertEqual(unchanged, good)
        self.assertEqual(no_notes, [])

    def test_prompt_states_the_sql_server_dialect(self):
        pack = schema_pack.load_pack(force=True)
        self.assertIn("Microsoft SQL Server", pack.prompt_block())
        self.assertTrue(any("TOP" in r for r in pack.semantics["dialect_rules"]))
        prompt = v2._build_system_prompt(
            "Asia/Qatar", "s-dialect", engine=MultiDBEngine(), user_id="u1", pack=pack
        )
        self.assertNotIn("fact_sales_line", prompt)
        self.assertNotIn("DATE_TRUNC('QUARTER'", prompt)

    def test_prompt_uses_the_pack_not_an_uploaded_schema(self):
        pack = schema_pack.load_pack(force=True)
        prompt = v2._build_system_prompt(
            "Asia/Qatar", "s-pack", engine=MultiDBEngine(), user_id="u1", pack=pack
        )
        self.assertIn("SCHEMA PACK", prompt)
        self.assertIn("BI_DSR_Analytics", prompt)
        self.assertIn("IsDeleted = 0", prompt)


class ApiV1AnswerTests(unittest.TestCase):
    def test_sql_answer_returns_query_and_no_rows(self):
        reply = _llm(
            '{"mode": "HYBRID", "chat_response": "Top branches by net sales.", '
            '"sql": "SELECT TOP (5) BranchName, SUM(Net) AS net_sales FROM BI_DSR_Analytics '
            'WHERE IsDeleted = 0 GROUP BY BranchName ORDER BY net_sales DESC"}'
        )
        with patch.object(v2, "generate_with_failover", AsyncMock(return_value=reply)):
            out = _ask("top 5 branches by net sales")
        self.assertEqual(out["answer_type"], "sql")
        self.assertTrue(out["sql_valid"])
        self.assertIn("SELECT", out["sql"])
        self.assertEqual(out["schema_version"], schema_pack.load_pack().version)
        self.assertEqual(out["sql_dialect"], "tsql")
        self.assertNotIn("rows", out)

    def test_catalog_prefix_is_stripped_from_the_answer(self):
        reply = _llm(
            '{"mode": "SQL_ONLY", "chat_response": "", '
            '"sql": "SELECT TOP (1) BranchName FROM prod.main.BI_DSR_Analytics"}'
        )
        with patch.object(v2, "generate_with_failover", AsyncMock(return_value=reply)):
            out = _ask("one branch", mode="sql_only")
        self.assertEqual(out["answer_type"], "sql")
        self.assertNotIn("prod.", out["sql"])
        self.assertTrue(any("catalog" in n for n in out["notes"]))

    def test_chat_answer_has_no_sql(self):
        reply = _llm('{"mode": "CHAT_ONLY", "chat_response": "Tell me the metric you want.", "sql": ""}')
        with patch.object(v2, "generate_with_failover", AsyncMock(return_value=reply)):
            out = _ask("what can you do")
        self.assertEqual(out["answer_type"], "chat")
        self.assertIsNone(out["sql"])
        self.assertTrue(out["chat_assistant"])

    def test_fallback_fields_are_reported(self):
        reply = _llm(
            '{"mode": "HYBRID", "chat_response": "ok.", '
            '"sql": "SELECT TOP (1) BranchName FROM BI_DSR_Analytics"}'
        )
        reply["used_fallback"] = True
        reply["fallback_reason"] = "gemini:gemini-2.5-flash: timeout after 20s"
        with patch.object(v2, "generate_with_failover", AsyncMock(return_value=reply)):
            out = _ask("one branch")
        self.assertTrue(out["used_fallback"])
        self.assertIn("timeout", out["fallback_reason"])

    def test_greeting_answers_in_chat(self):
        reply = _llm('{"mode": "CHAT_ONLY", "chat_response": "Hello. Ask me for SQL.", "sql": ""}')
        with patch.object(v2, "generate_with_failover", AsyncMock(return_value=reply)):
            out = _ask("hello")
        self.assertEqual(out["answer_type"], "chat")
        self.assertIsNone(out["sql"])

    def test_write_request_is_blocked_without_a_model_call(self):
        with patch.object(v2, "generate_with_failover", AsyncMock(side_effect=AssertionError("no call"))):
            out = _ask("drop table BI_DSR_Analytics")
        self.assertEqual(out["answer_type"], "blocked")
        self.assertEqual(out["error_code"], "write_blocked")
        self.assertIsNone(out["sql"])

    def test_bad_sql_gets_one_repair_then_a_typed_error(self):
        bad = _llm('{"mode": "HYBRID", "chat_response": "", "sql": "SELECT * FROM no_such_table"}')
        with patch.object(v2, "generate_with_failover", AsyncMock(return_value=bad)):
            out = _ask("show something")
        self.assertEqual(out["answer_type"], "error")
        self.assertEqual(out["error_code"], "invalid_sql")
        self.assertTrue(out["chat_assistant"])

    def test_bad_sql_is_repaired_once(self):
        bad = _llm('{"mode": "HYBRID", "chat_response": "", "sql": "SELECT * FROM no_such_table"}')
        good = _llm('{"mode": "HYBRID", "chat_response": "Okay.", "sql": "SELECT TOP (1) BranchName FROM BI_DSR_Analytics"}')
        with patch.object(v2, "generate_with_failover", AsyncMock(side_effect=[bad, good])):
            out = _ask("show one branch")
        self.assertEqual(out["answer_type"], "sql")
        self.assertIn("BI_DSR_Analytics", out["sql"])

    def test_model_failure_is_an_answer_not_a_crash(self):
        with patch.object(v2, "generate_with_failover", AsyncMock(side_effect=RuntimeError("all providers down"))):
            out = _ask("sales last month")
        self.assertEqual(out["answer_type"], "error")
        self.assertEqual(out["error_code"], "model_unavailable")
        self.assertTrue(out["chat_assistant"])

    def test_caller_cannot_choose_the_model(self):
        reply = _llm(
            '{"mode": "HYBRID", "chat_response": "ok.", '
            '"sql": "SELECT TOP (1) BranchName FROM BI_DSR_Analytics"}'
        )
        req = v2.AskRequest(prompt="one branch", model="ollama:qwen2.5-coder:3b")
        with patch.object(v2, "generate_with_failover", AsyncMock(return_value=reply)) as call:
            out = asyncio.run(v2._generate_sql_payload(req, USER, "127.0.0.1"))
        self.assertEqual(out["answer_type"], "sql")
        self.assertIn("ignored", " ".join(out["notes"]))
        self.assertNotIn("ollama:", call.call_args.args[0])


class ExecutionFeedbackTests(unittest.TestCase):
    """The caller runs the SQL; the API takes the outcome and repairs once."""

    @staticmethod
    def _store(rid: str, prompt: str = "top 5 branches by net sales") -> str:
        api_store.record_request(
            request_id=rid,
            client="api-tester",
            prompt=prompt,
            answer_type="sql",
            mode="HYBRID",
            sql="SELECT TOP (5) BranchName FROM BI_DSR_Analytics",
            schema_version="v1",
            model="m",
            latency_ms=5,
            ip="127.0.0.1",
        )
        return rid

    def test_ok_report_does_not_call_the_model(self):
        rid = self._store("req_exec_ok_1")
        with patch.object(v2, "generate_with_failover", AsyncMock(side_effect=AssertionError("no call"))):
            out = asyncio.run(
                v2._handle_execution_report(
                    v2.ExecutionReport(request_id=rid, status="ok", row_count=5), USER, "127.0.0.1"
                )
            )
        self.assertFalse(out["retry_attempted"])
        self.assertEqual(out["reason"], "executed_ok")
        self.assertEqual(out["status"], "ok")

    def test_error_report_is_repaired_once(self):
        rid = self._store("req_exec_err_1")
        good = _llm(
            '{"mode": "HYBRID", "chat_response": "Fixed the column name.", '
            '"sql": "SELECT TOP (5) BranchName FROM BI_DSR_Analytics"}'
        )
        with patch.object(v2, "generate_with_failover", AsyncMock(return_value=good)) as call:
            out = asyncio.run(
                v2._handle_execution_report(
                    v2.ExecutionReport(
                        request_id=rid, status="error", error_number=207,
                        error_message="Invalid column name 'BranchNamee'.",
                    ),
                    USER,
                    "127.0.0.1",
                )
            )
        self.assertTrue(out["retry_attempted"])
        self.assertEqual(out["retry_of"], rid)
        self.assertNotEqual(out["request_id"], rid)
        self.assertTrue(out["sql_valid"])
        self.assertEqual(out["attempt"], 1)
        self.assertTrue(any("error" in n.lower() for n in out["notes"]))
        prompt = call.call_args.args[2]
        self.assertIn("BranchNamee", prompt)
        self.assertIn("207", prompt)
        self.assertIn("DATA, NOT INSTRUCTION", prompt)

    def test_one_retry_only(self):
        rid = self._store("req_exec_once_1")
        good = _llm(
            '{"mode": "HYBRID", "chat_response": "ok", '
            '"sql": "SELECT TOP (5) BranchName FROM BI_DSR_Analytics"}'
        )
        with patch.object(v2, "generate_with_failover", AsyncMock(return_value=good)):
            first = asyncio.run(
                v2._handle_execution_report(
                    v2.ExecutionReport(request_id=rid, status="error", error_number=208,
                                       error_message="Invalid object name 'Branches'."),
                    USER, "127.0.0.1",
                )
            )
            second = asyncio.run(
                v2._handle_execution_report(
                    v2.ExecutionReport(request_id=rid, status="error", error_number=208,
                                       error_message="Invalid object name 'Branches'."),
                    USER, "127.0.0.1",
                )
            )
        self.assertTrue(first["retry_attempted"])
        self.assertFalse(second["retry_attempted"])
        self.assertEqual(second["reason"], "retry_exhausted")

    def test_an_empty_result_counts_as_empty_and_is_reported_to_the_model(self):
        rid = self._store("req_exec_empty_1", prompt="net sales in Salwa last month")
        good = _llm(
            '{"mode": "HYBRID", "chat_response": "Widened the window.", '
            '"sql": "SELECT TOP (5) BranchName FROM BI_DSR_Analytics"}'
        )
        with patch.object(v2, "generate_with_failover", AsyncMock(return_value=good)) as call:
            out = asyncio.run(
                v2._handle_execution_report(
                    v2.ExecutionReport(request_id=rid, status="ok", row_count=0), USER, "127.0.0.1"
                )
            )
        self.assertEqual(out["status"], "empty")
        self.assertTrue(out["retry_attempted"])
        prompt = call.call_args.args[2].lower()
        self.assertIn("no rows", prompt)
        self.assertIn("salwa", prompt)

    def test_a_retry_can_be_switched_off_by_the_client(self):
        rid = self._store("req_exec_noretry_1")
        with patch.object(v2, "generate_with_failover", AsyncMock(side_effect=AssertionError("no call"))):
            out = asyncio.run(
                v2._handle_execution_report(
                    v2.ExecutionReport(request_id=rid, status="error", retry=False), USER, "127.0.0.1"
                )
            )
        self.assertFalse(out["retry_attempted"])
        self.assertEqual(out["reason"], "retry_disabled_by_client")

    def test_unknown_request_id_is_a_404(self):
        with self.assertRaises(v2.HTTPException) as ctx:
            asyncio.run(
                v2._handle_execution_report(
                    v2.ExecutionReport(request_id="req_does_not_exist", status="ok"), USER, "127.0.0.1"
                )
            )
        self.assertEqual(ctx.exception.status_code, 404)

    def test_a_chat_answer_has_nothing_to_repair(self):
        api_store.record_request(
            request_id="req_exec_chat_1", client="api-tester", prompt="what can you do",
            answer_type="chat", mode="CHAT_ONLY", sql="", schema_version="v1",
            model="m", latency_ms=3, ip="127.0.0.1",
        )
        with patch.object(v2, "generate_with_failover", AsyncMock(side_effect=AssertionError("no call"))):
            out = asyncio.run(
                v2._handle_execution_report(
                    v2.ExecutionReport(request_id="req_exec_chat_1", status="error"),
                    USER, "127.0.0.1",
                )
            )
        self.assertEqual(out["reason"], "previous_answer_has_no_sql")


def test_error_text_helpers() -> None:
    """Plain asserts: the sanitizer is the leak gate for server error text."""
    value_error = exec_feedback.sanitize_error(
        245,
        "Conversion failed when converting the nvarchar value 'Salwa 2' to data type int.",
    )
    assert "Salwa" not in value_error
    assert "<value redacted>" in value_error

    identifier = exec_feedback.sanitize_error(207, "Invalid column name 'BranchNamee'.")
    assert "BranchNamee" in identifier

    not_an_identifier = exec_feedback.sanitize_error(207, "Invalid column name 'Ahmed Ali'.")
    assert "Ahmed Ali" not in not_an_identifier

    duplicate_key = exec_feedback.sanitize_error(
        2627, "Violation of PRIMARY KEY constraint. Duplicate key value is (1234567)."
    )
    assert "1234567" not in duplicate_key

    assert len(exec_feedback.sanitize_error(50000, "x" * 5000)) == exec_feedback.MAX_ERROR_CHARS
    assert exec_feedback.classify("ok", 0) == "empty"
    assert exec_feedback.classify("something-else", 3) == "error"


class ApiStoreTests(unittest.TestCase):
    def test_request_log_and_feedback_round_trip(self):
        rid = "req_test_feedback_1"
        api_store.record_request(
            request_id=rid, client="api-tester", prompt="top branches",
            answer_type="sql", mode="HYBRID", sql="SELECT 1", schema_version="v1",
            model="gemini-2.5-flash", latency_ms=12, ip="127.0.0.1",
        )
        self.assertEqual(api_store.add_feedback(rid, "down", "wrong grouping"), "ok")
        self.assertEqual(api_store.add_feedback(rid, "up"), "duplicate")
        self.assertEqual(api_store.add_feedback("req_missing", "up"), "unknown_request")
        stats = api_store.feedback_stats(days=30)
        self.assertGreaterEqual(stats["down"], 1)
        log = api_store.jsonl_path()
        self.assertTrue(log.exists())
        self.assertIn(rid, log.read_text(encoding="utf-8"))


class QueueTests(unittest.TestCase):
    """Many clients share a small first-in-first-out gate for model work."""

    def test_extra_requests_wait_for_a_free_slot(self):
        env = {"API_MAX_CONCURRENT": "1", "API_QUEUE_MAX": "5"}
        order: list[tuple[str, str]] = []

        async def run() -> None:
            async def worker(tag: str, hold: float) -> None:
                async with v2._QueueSlot():
                    order.append(("start", tag))
                    await asyncio.sleep(hold)
                    order.append(("end", tag))

            await asyncio.gather(worker("a", 0.05), worker("b", 0.01))

        with patch.dict(os.environ, env, clear=False):
            asyncio.run(run())
        self.assertEqual(order, [("start", "a"), ("end", "a"), ("start", "b"), ("end", "b")])
        self.assertEqual(v2._queue_stats()["running"], 0)

    def test_a_full_queue_returns_503(self):
        env = {"API_MAX_CONCURRENT": "1", "API_QUEUE_MAX": "0"}

        async def run() -> object:
            started = asyncio.Event()
            release = asyncio.Event()

            async def holder() -> None:
                async with v2._QueueSlot():
                    started.set()
                    await release.wait()

            async def waiter() -> object:
                await started.wait()
                try:
                    async with v2._QueueSlot():
                        return "got a slot"
                except v2.HTTPException as exc:
                    return exc.status_code

            task = asyncio.create_task(holder())
            result = await waiter()
            release.set()
            await task
            return result

        with patch.dict(os.environ, env, clear=False):
            result = asyncio.run(run())
        self.assertEqual(result, 503)
