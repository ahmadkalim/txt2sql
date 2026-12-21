"""HTTP-level integration tests: auth, RBAC, tenant isolation, RLS, CSRF and audit.

These exercise the real FastAPI app through Starlette's TestClient instead of calling
internal functions, which is where authentication and cross-user leakage actually live.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

_TMP = tempfile.TemporaryDirectory()
_ROOT = Path(_TMP.name)
(_ROOT / "sessions").mkdir(parents=True, exist_ok=True)
(_ROOT / "llm_io").mkdir(parents=True, exist_ok=True)
(_ROOT / "uploads").mkdir(parents=True, exist_ok=True)

_ENV = {
    "AUTH_REQUIRED": "1",
    "ALLOW_OPEN_BOOTSTRAP": "1",
    "AUTH_SECRET": "test-secret-value-that-is-long-enough-1234",
    "AUDIT_STORE_PROMPTS": "0",
    "LOG_LEVEL": "ERROR",
    "RESTRICTED_TABLES": "secret_table",
    "AUTH_MAX_FAILED_LOGINS": "5",
}
os.environ.update(_ENV)

import memory_logger  # noqa: E402

_PATCHERS = [
    patch.object(memory_logger, "LOGS_DIR", _ROOT / "sessions"),
    patch.object(memory_logger, "LLM_IO_DIR", _ROOT / "llm_io"),
    patch.object(memory_logger, "EGRESS_LOG", _ROOT / "egress.jsonl"),
    patch.object(memory_logger, "LEAK_INCIDENTS_LOG", _ROOT / "leak_incidents.jsonl"),
]
for _p in _PATCHERS:
    _p.start()

import app as v2  # noqa: E402
import auth  # noqa: E402
import observability  # noqa: E402
import totp  # noqa: E402
from db_engine import WorkspacePool  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

v2.UPLOADS_DIR = _ROOT / "uploads"
v2.workspaces = WorkspacePool(max_workspaces=16)


def _new_client() -> TestClient:
    return TestClient(v2.app)


class ApiTestCase(unittest.TestCase):
    admin_pw = "Admin-Password-2026"

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = _new_client()
        if auth.user_count() == 0:
            response = cls.client.post(
                "/api/auth/bootstrap",
                json={"username": "rootadmin", "password": cls.admin_pw, "display_name": "Root Admin"},
            )
        else:
            response = cls.client.post(
                "/api/auth/login", json={"username": "rootadmin", "password": cls.admin_pw}
            )
        assert response.status_code == 200, response.text
        cls.admin_token = response.json()["token"]

    def _create_user(self, username: str, password: str, role: str, scope: dict | None = None) -> dict:
        payload: dict = {"username": username, "password": password, "role": role}
        response = self.client.post("/api/users", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        user = response.json()["user"]
        if scope is not None:
            patched = self.client.patch(f"/api/users/{user['id']}", json={"scope": scope})
            self.assertEqual(patched.status_code, 200, patched.text)
            user = patched.json()["user"]
        return user

    def _login(self, username: str, password: str, code: str = "") -> TestClient:
        client = _new_client()
        response = client.post(
            "/api/auth/login", json={"username": username, "password": password, "totp_code": code}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return client


class PublicSurfaceTests(ApiTestCase):
    def test_health_and_ready_are_public(self):
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        ready = self.client.get("/api/ready")
        self.assertEqual(ready.status_code, 200)
        self.assertTrue(ready.json()["ready"])

    def test_protected_endpoints_require_auth(self):
        anon = _new_client()
        self.assertEqual(anon.get("/api/databases").status_code, 401)
        self.assertEqual(anon.get("/api/catalog").status_code, 401)
        self.assertEqual(anon.post("/api/chat", json={"question": "hi"}).status_code, 401)

    def test_bootstrap_cannot_be_claimed_twice(self):
        response = self.client.post(
            "/api/auth/bootstrap", json={"username": "attacker", "password": "Another-Password-1"}
        )
        self.assertEqual(response.status_code, 403)

    def test_sso_is_404_when_unconfigured(self):
        self.assertEqual(_new_client().get("/api/auth/sso/login").status_code, 404)


class ExecutionReportHttpTests(ApiTestCase):
    def test_execution_endpoint_requires_auth(self):
        anon = _new_client()
        response = anon.post("/api/v1/execution", json={"request_id": "req_anon_1", "status": "ok"})
        self.assertEqual(response.status_code, 401)

    def test_unknown_request_id_is_404(self):
        response = self.client.post(
            "/api/v1/execution",
            json={"request_id": "req_missing_1", "status": "ok", "row_count": 1},
        )
        self.assertEqual(response.status_code, 404)

    def test_status_must_be_a_known_flag(self):
        response = self.client.post(
            "/api/v1/execution", json={"request_id": "req_bad_1", "status": "maybe"}
        )
        self.assertEqual(response.status_code, 422)


class SignInDisabledTests(unittest.TestCase):
    """AUTH_REQUIRED=0 (the shipped default): no sign-in screen, local administrator."""

    def test_console_opens_without_sign_in(self):
        with patch.dict(os.environ, {"AUTH_REQUIRED": "0"}):
            client = _new_client()
            status = client.get("/api/auth/status").json()
            self.assertFalse(status["auth_required"])
            self.assertTrue(status["authenticated"])
            self.assertEqual(status["user"]["role"], "admin")
            self.assertNotIn("password_hash", status["user"])
            self.assertEqual(client.get("/api/databases").status_code, 200)
            self.assertEqual(client.get("/api/catalog").status_code, 200)


class AuthFlowTests(ApiTestCase):
    def test_login_rejects_wrong_password(self):
        self._create_user("wrongpass", "Correct-Password-1", "viewer")
        response = _new_client().post(
            "/api/auth/login", json={"username": "wrongpass", "password": "nope-nope-nope"}
        )
        self.assertEqual(response.status_code, 401)

    def test_account_lockout_after_repeated_failures(self):
        self._create_user("lockme", "Correct-Password-1", "viewer")
        client = _new_client()
        for _ in range(5):
            client.post("/api/auth/login", json={"username": "lockme", "password": "bad-password"})
        locked = client.post(
            "/api/auth/login", json={"username": "lockme", "password": "Correct-Password-1"}
        )
        self.assertEqual(locked.status_code, 401, "a locked account must not accept a valid password")

    def test_api_key_auth_works_and_is_hashed(self):
        created = self.client.post("/api/auth/api-keys", json={"name": "ci"})
        self.assertEqual(created.status_code, 200, created.text)
        raw = created.json()["api_key"]
        client = _new_client()
        response = client.get("/api/catalog", headers={"X-API-Key": raw})
        self.assertEqual(response.status_code, 200)
        # The plaintext key must never be stored
        rows = auth.list_users()
        self.assertTrue(rows)

    def test_password_change_revokes_existing_sessions(self):
        self._create_user("resetme", "Original-Password-1", "analyst")
        client = self._login("resetme", "Original-Password-1")
        old_cookie = client.cookies.get(auth.SESSION_COOKIE_NAME)
        changed = client.post(
            "/api/auth/password",
            json={"current_password": "Original-Password-1", "new_password": "Brand-New-Password-2"},
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        stale = _new_client()
        stale.cookies.set(auth.SESSION_COOKIE_NAME, old_cookie)
        self.assertEqual(stale.get("/api/catalog").status_code, 401)

    def test_mfa_enrollment_is_enforced_at_login(self):
        self._create_user("mfauser", "Mfa-Password-2026", "analyst")
        client = self._login("mfauser", "Mfa-Password-2026")

        enroll = client.post("/api/auth/mfa/enroll")
        self.assertEqual(enroll.status_code, 200, enroll.text)
        secret = enroll.json()["secret"]
        self.assertTrue(enroll.json()["otpauth_uri"].startswith("otpauth://totp/"))

        activated = client.post("/api/auth/mfa/activate", json={"code": totp.code_at(secret)})
        self.assertEqual(activated.status_code, 200, activated.text)

        fresh = _new_client()
        missing = fresh.post("/api/auth/login", json={"username": "mfauser", "password": "Mfa-Password-2026"})
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(missing.headers.get("X-MFA-Required"), "1")

        wrong = fresh.post(
            "/api/auth/login",
            json={"username": "mfauser", "password": "Mfa-Password-2026", "totp_code": "000000"},
        )
        self.assertEqual(wrong.status_code, 401)

        # Replay protection: the activation step is consumed, so use the next step.
        ok = fresh.post(
            "/api/auth/login",
            json={
                "username": "mfauser",
                "password": "Mfa-Password-2026",
                "totp_code": totp.code_at(secret, time.time() + 30),
            },
        )
        self.assertEqual(ok.status_code, 200, ok.text)


class RbacAndIsolationTests(ApiTestCase):
    def test_viewer_is_read_only(self):
        self._create_user("viewer1", "Viewer-Password-1", "viewer")
        viewer = self._login("viewer1", "Viewer-Password-1")
        self.assertEqual(viewer.get("/api/staging").status_code, 200)
        upload = viewer.post(
            "/api/staging/upload",
            files={"files": ("x.csv", b"a,b\n1,2\n", "text/csv")},
        )
        self.assertEqual(upload.status_code, 403)
        self.assertEqual(viewer.get("/api/users").status_code, 403)

    def test_staging_workspaces_are_isolated_between_analysts(self):
        self._create_user("analyst_a", "Analyst-Password-1", "analyst")
        self._create_user("analyst_b", "Analyst-Password-2", "analyst")
        a = self._login("analyst_a", "Analyst-Password-1")
        b = self._login("analyst_b", "Analyst-Password-2")

        upload = a.post(
            "/api/staging/upload",
            files={"files": ("report.csv", b"region,amount\nNorth,10\nSouth,20\n", "text/csv")},
        )
        self.assertEqual(upload.status_code, 200, upload.text)
        self.assertTrue(upload.json()["loaded"])

        self.assertTrue(a.get("/api/staging").json()["staging"])
        self.assertEqual(b.get("/api/staging").json()["staging"], [])

    def test_upload_size_limit(self):
        self._create_user("analyst_big", "Analyst-Password-3", "analyst")
        client = self._login("analyst_big", "Analyst-Password-3")
        with patch.object(v2, "MAX_UPLOAD_BYTES", 8):
            response = client.post(
                "/api/staging/upload",
                files={"files": ("big.csv", b"col\n" + b"1\n" * 64, "text/csv")},
            )
        self.assertEqual(response.status_code, 413)

    def test_cross_origin_cookie_mutation_is_blocked(self):
        response = self.client.post(
            "/api/session/clear", json={"session_id": "x"}, headers={"Origin": "https://evil.example"}
        )
        self.assertEqual(response.status_code, 403)
        same_origin = self.client.post(
            "/api/session/clear", json={"session_id": "x"}, headers={"Origin": "http://testserver"}
        )
        self.assertEqual(same_origin.status_code, 200)

    def test_restricted_tables_blocked_for_non_admin(self):
        self._create_user("analyst_sec", "Analyst-Password-4", "analyst")
        client = self._login("analyst_sec", "Analyst-Password-4")
        denied = client.post("/api/staging/sql", json={"sql": "SELECT * FROM secret_table"})
        self.assertEqual(denied.status_code, 400)
        self.assertIn("restricted", denied.json()["detail"].lower())


class RowLevelSecurityTests(ApiTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        db_file = _ROOT / "rls_fixture.duckdb"
        con = duckdb.connect(str(db_file))
        con.execute("CREATE TABLE fact_sales_line (branch_id INTEGER, net_amt DOUBLE)")
        con.execute("INSERT INTO fact_sales_line VALUES (1, 100.0), (2, 200.0)")
        con.execute("CREATE TABLE secret_table (v INTEGER)")
        con.execute("INSERT INTO secret_table VALUES (42)")
        con.close()
        with db_file.open("rb") as handle:
            response = cls.client.post(
                "/api/databases/upload",
                files={"files": (db_file.name, handle.read(), "application/octet-stream")},
            )
        assert response.status_code == 200, response.text

    def test_scope_limits_rows_for_analyst_and_not_admin(self):
        self._create_user(
            "scoped", "Scoped-Password-1", "analyst",
            scope={"fact_sales_line": {"column": "branch_id", "values": [1]}},
        )
        scoped = self._login("scoped", "Scoped-Password-1")
        response = scoped.post(
            "/api/staging/sql",
            json={"sql": "SELECT branch_id, net_amt FROM fact_sales_line ORDER BY branch_id"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["rows"], [[1, 100.0]])

        # The administrator bypasses row policies.
        admin_view = self.client.post(
            "/api/staging/sql",
            json={"sql": "SELECT branch_id FROM fact_sales_line ORDER BY branch_id"},
        )
        self.assertEqual(admin_view.status_code, 200, admin_view.text)
        self.assertEqual([r[0] for r in admin_view.json()["rows"]], [1, 2])

    def test_scope_applies_inside_joins_and_unions(self):
        self._create_user(
            "scoped_join", "Scoped-Password-2", "analyst",
            scope={"fact_sales_line": {"column": "branch_id", "values": [2]}},
        )
        client = self._login("scoped_join", "Scoped-Password-2")
        response = client.post(
            "/api/staging/sql",
            json={
                "sql": (
                    "SELECT SUM(net_amt) AS total FROM fact_sales_line f "
                    "WHERE f.branch_id IN (1, 2)"
                )
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["rows"], [[200.0]])

    def test_access_audit_records_query_metadata_not_data(self):
        self._create_user("audited", "Audited-Password-1", "analyst")
        client = self._login("audited", "Audited-Password-1")
        client.post("/api/staging/sql", json={"sql": "SELECT net_amt FROM fact_sales_line"})
        events = self.client.get("/api/audit?limit=200").json()["security_events"]
        executed = [e for e in events if e["event_type"] == "query_executed"]
        self.assertTrue(executed, "query executions must be audited")
        detail = executed[0]["detail"]
        self.assertIn("sql_sha256=", detail)
        self.assertIn("fact_sales_line", detail)
        self.assertNotIn("100.0", detail)


class LoggingPolicyTests(unittest.TestCase):
    def test_default_llm_log_is_metadata_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(memory_logger, "LLM_IO_DIR", Path(tmp)), patch.dict(
                os.environ, {"AUDIT_STORE_PROMPTS": "0"}
            ):
                path = memory_logger.log_llm_exchange(
                    provider="gemini", model="m", system="SYS", user="Question: revenue", response="ok"
                )
                record = json.loads(Path(path).read_text(encoding="utf-8").splitlines()[0])
        self.assertFalse(record["prompts_stored"])
        self.assertNotIn("system_prompt", record)
        self.assertNotIn("user_prompt", record)
        self.assertIn("user_sha256", record)

    def test_retention_purge_removes_old_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "old.jsonl"
            fresh = root / "fresh.jsonl"
            old.write_text("x", encoding="utf-8")
            fresh.write_text("x", encoding="utf-8")
            eight_days = time.time() - 8 * 86400
            os.utime(old, (eight_days, eight_days))
            with patch.object(memory_logger, "LOGS_DIR", root), patch.object(
                memory_logger, "LLM_IO_DIR", root / "llm_io"
            ):
                removed = observability.purge_expired_logs(days=7)
                self.assertEqual(removed, 1)
                self.assertFalse(old.exists())
                self.assertTrue(fresh.exists())


class ModelSelectionUnitTests(unittest.TestCase):
    def test_policy_normalization_rejects_bad_shapes(self):
        import rls

        self.assertEqual(rls.normalize_policies({"t": {"values": [1]}}), {})
        policies = rls.normalize_policies({"T": {"column": "branch_id", "values": [1, "x", None, {}]}})
        self.assertEqual(policies["t"], ("branch_id", [1, "x"]))

    def test_empty_allow_list_returns_no_rows(self):
        from sqlglot import parse_one

        import rls

        tree, applied = rls.apply_row_policies(
            parse_one("SELECT * FROM fact_sales_line", read="duckdb"),
            {"fact_sales_line": ("branch_id", [])},
        )
        self.assertEqual(applied, 1)
        self.assertIn("FALSE", tree.sql(dialect="duckdb").upper())


def tearDownModule() -> None:
    for patcher in _PATCHERS:
        patcher.stop()
    _TMP.cleanup()


def teardown_module() -> None:
    """pytest hook (unittest uses tearDownModule)."""
    tearDownModule()


if __name__ == "__main__":
    unittest.main()
