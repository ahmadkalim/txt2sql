"""Enterprise authentication, RBAC, token signing, audit trail, and rate limiting.

Designed for 100+ organizational users:
- PBKDF2-HMAC-SHA256 password hashing (310,000 iterations, random per-user salt)
- HMAC-SHA256 signed bearer / HttpOnly-cookie session tokens with expiry & revocation
- Hashed API keys (`sc_<prefix>_<secret>`) for programmatic integrations
- Role-based access control: `admin` | `analyst` | `viewer`
- Persistent SQLite (WAL) user, token revocation, and security audit tables
- Zero hardcoded backdoor passwords: uses `AUTH_ADMIN_PASSWORD` env var or interactive
  one-time `/api/auth/bootstrap` when the organization has 0 users.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import memory_logger
import state_store
import totp

ROLES = ("admin", "analyst", "viewer")
SESSION_COOKIE_NAME = "sc_session"
TOKEN_TTL_SECONDS = int(os.environ.get("AUTH_TOKEN_TTL_SECONDS", str(12 * 3600)))
PBKDF2_ITERATIONS = 310_000
USERNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._@-]{2,63}$")
MAX_FAILED_LOGINS = int(os.environ.get("AUTH_MAX_FAILED_LOGINS", "5"))
LOCKOUT_SECONDS = int(os.environ.get("AUTH_LOCKOUT_SECONDS", str(15 * 60)))
SCHEMA_VERSION = 2
_AUDIT_LOG = logging.getLogger("audit")

_AUTH_LOCK = threading.RLock()
_INIT_DBS: set[str] = set()
_RUNTIME_FALLBACK_SECRET: str | None = None


def _db_path() -> Path:
    override = os.environ.get("CONSOLE_STATE_DB", "").strip()
    if override:
        return Path(override)
    return memory_logger.LOGS_DIR.parent / "console_state.db"


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10.0)
    key = str(path)
    if key not in _INIT_DBS:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin','analyst','viewer')),
                password_hash TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_login_at TEXT
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS api_keys (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                name TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT UNIQUE NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_used_at TEXT
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS revoked_tokens (
                jti TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS server_secrets (
                name TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS security_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                event_type TEXT NOT NULL,
                actor_id TEXT,
                actor_username TEXT,
                ip_address TEXT,
                detail TEXT NOT NULL,
                ok INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        _migrate(con)
        con.commit()
        _INIT_DBS.add(key)
    return con


def _migrate(con: sqlite3.Connection) -> None:
    """Forward-only, idempotent schema migration (no external migration tool)."""
    con.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    row = con.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    current = int(row[0] or 0) if row else 0
    existing = {str(r[1]) for r in con.execute("PRAGMA table_info(users)").fetchall()}
    additions = {
        "scope_json": "TEXT NOT NULL DEFAULT '{}'",
        "totp_secret": "TEXT",
        "totp_enabled": "INTEGER NOT NULL DEFAULT 0",
        "totp_last_step": "INTEGER",
        "must_change_password": "INTEGER NOT NULL DEFAULT 0",
        "failed_attempts": "INTEGER NOT NULL DEFAULT 0",
        "locked_until": "REAL",
        "auth_source": "TEXT NOT NULL DEFAULT 'local'",
        "last_seen_at": "TEXT",
        "token_version": "INTEGER NOT NULL DEFAULT 0",
    }
    for name, ddl in additions.items():
        if name not in existing:
            con.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
    con.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON security_audit(timestamp)")
    if current < SCHEMA_VERSION:
        con.execute(
            "INSERT OR REPLACE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (SCHEMA_VERSION, datetime.now().isoformat(timespec="seconds")),
        )


def _json_obj(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def _user_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map a users row (id, username, display_name, role, is_active, scope_json,
    must_change_password, totp_enabled, auth_source, token_version) to a dict."""
    return {
        "id": row[0],
        "username": row[1],
        "display_name": row[2],
        "role": row[3],
        "is_active": bool(row[4]),
        "scope": _json_obj(row[5]),
        "must_change_password": bool(row[6]),
        "totp_enabled": bool(row[7]),
        "auth_source": row[8],
        "token_version": int(row[9]),
    }


_USER_SELECT = (
    "SELECT id, username, display_name, role, is_active, scope_json, must_change_password, "
    "totp_enabled, auth_source, token_version FROM users"
)


def _get_signing_secret() -> bytes:
    env_sec = os.environ.get("AUTH_SECRET", "").strip()
    if env_sec and len(env_sec) >= 16:
        return env_sec.encode("utf-8")
    global _RUNTIME_FALLBACK_SECRET
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute("SELECT value FROM server_secrets WHERE name = 'jwt_hmac_secret'").fetchone()
            if row and row[0]:
                return str(row[0]).encode("utf-8")
            generated = secrets.token_hex(32)
            con.execute(
                "INSERT INTO server_secrets (name, value, created_at) VALUES (?, ?, ?)",
                ("jwt_hmac_secret", generated, datetime.now().isoformat(timespec="seconds")),
            )
            con.commit()
            _RUNTIME_FALLBACK_SECRET = generated
            return generated.encode("utf-8")
        except sqlite3.Error:
            if not _RUNTIME_FALLBACK_SECRET:
                _RUNTIME_FALLBACK_SECRET = secrets.token_hex(32)
            return _RUNTIME_FALLBACK_SECRET.encode("utf-8")
        finally:
            con.close()


def hash_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < 10:
        raise ValueError("Password must be at least 10 characters long.")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters_s, salt_b64, dk_b64 = stored.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iters_s))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


def issue_token(user: dict[str, Any], ttl_seconds: int = TOKEN_TTL_SECONDS) -> str:
    now = int(time.time())
    header = _b64u_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64u_encode(
        json.dumps(
                {
                    "sub": user["id"],
                    "username": user["username"],
                    "role": user["role"],
                    "ver": int(user.get("token_version", 0) or 0),
                    "iat": now,
                    "exp": now + max(60, ttl_seconds),
                    "jti": secrets.token_hex(12),
                },
                separators=(",", ":"),
            ).encode()
        )
    msg = f"{header}.{payload}".encode("ascii")
    sig = _b64u_encode(hmac.new(_get_signing_secret(), msg, hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def verify_token(token: str) -> dict[str, Any] | None:
    if not token or token.count(".") != 2:
        return None
    try:
        header_s, payload_s, sig_s = token.split(".", 2)
        msg = f"{header_s}.{payload_s}".encode("ascii")
        expected_sig = _b64u_encode(hmac.new(_get_signing_secret(), msg, hashlib.sha256).digest())
        if not hmac.compare_digest(sig_s, expected_sig):
            return None
        payload = json.loads(_b64u_decode(payload_s).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        jti = str(payload.get("jti", ""))
        uid = str(payload.get("sub", ""))
        with _AUTH_LOCK:
            con = _connect()
            try:
                if jti and con.execute("SELECT 1 FROM revoked_tokens WHERE jti = ?", (jti,)).fetchone():
                    return None
                row = con.execute(f"{_USER_SELECT} WHERE id = ?", (uid,)).fetchone()
            finally:
                con.close()
        if not row or not int(row[4]):
            return None
        if int(payload.get("ver", 0)) != int(row[9]):
            # Password reset / forced logout bumps token_version.
            return None
        user = _user_dict(row)
        user["jti"] = jti
        user["exp"] = int(payload.get("exp", 0))
        return user
    except Exception:
        return None


def revoke_token(token: str) -> None:
    try:
        _, payload_s, _ = token.split(".", 2)
        payload = json.loads(_b64u_decode(payload_s).decode("utf-8"))
        jti = str(payload.get("jti", ""))
        exp = int(payload.get("exp", 0))
        if not jti:
            return
        with _AUTH_LOCK:
            con = _connect()
            try:
                now = int(time.time())
                con.execute("DELETE FROM revoked_tokens WHERE expires_at < ?", (now,))
                con.execute("INSERT OR IGNORE INTO revoked_tokens (jti, expires_at) VALUES (?, ?)", (jti, exp))
                con.commit()
            finally:
                con.close()
    except Exception:
        pass


def user_count() -> int:
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute("SELECT COUNT(*) FROM users").fetchone()
            return int(row[0]) if row else 0
        finally:
            con.close()


LOCAL_OPERATOR_USERNAME = "local-operator"


def ensure_local_operator() -> dict[str, Any]:
    """Built-in administrator used while sign-in is disabled (AUTH_REQUIRED=0).

    The row is created with a random, discarded password, so it can never be used
    to sign in: setting AUTH_REQUIRED=1 closes the console again immediately.
    """
    uname = os.environ.get("AUTH_OPERATOR_USER", LOCAL_OPERATOR_USERNAME).strip().lower() or LOCAL_OPERATOR_USERNAME
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute(f"{_USER_SELECT} WHERE username = ?", (uname,)).fetchone()
            if row and not int(row[4]):
                con.execute("UPDATE users SET is_active = 1 WHERE id = ?", (row[0],))
                con.commit()
                row = con.execute(f"{_USER_SELECT} WHERE username = ?", (uname,)).fetchone()
        finally:
            con.close()
    if row:
        return _user_dict(row)
    try:
        return create_user(
            username=uname,
            password=secrets.token_urlsafe(32),
            role="admin",
            display_name="Local Administrator",
            auth_source="sign-in-disabled",
        )
    except ValueError:
        # Another worker created it between our read and insert.
        with _AUTH_LOCK:
            con = _connect()
            try:
                row = con.execute(f"{_USER_SELECT} WHERE username = ?", (uname,)).fetchone()
            finally:
                con.close()
        if row:
            return _user_dict(row)
        raise


def ensure_env_admin() -> bool:
    """If AUTH_ADMIN_PASSWORD is set and 0 users exist, create the initial admin safely."""
    pw = os.environ.get("AUTH_ADMIN_PASSWORD", "").strip()
    if not pw:
        return False
    uname = os.environ.get("AUTH_ADMIN_USER", "admin").strip() or "admin"
    with _AUTH_LOCK:
        if user_count() > 0:
            return False
        create_user(username=uname, password=pw, role="admin", display_name="Organization Admin")
        return True


def create_user(
    *,
    username: str,
    password: str,
    role: str = "analyst",
    display_name: str = "",
    scope: dict[str, Any] | None = None,
    must_change_password: bool = False,
    auth_source: str = "local",
) -> dict[str, Any]:
    uname = (username or "").strip().lower()
    if not USERNAME_RE.match(uname):
        raise ValueError("Username must be 3-64 characters (letters, digits, ., _, @, -).")
    if role not in ROLES:
        raise ValueError(f"Role must be one of {ROLES}.")
    pw_hash = hash_password(password)
    uid = f"u_{secrets.token_hex(8)}"
    dname = (display_name or uname).strip()[:80]
    now = datetime.now().isoformat(timespec="seconds")
    with _AUTH_LOCK:
        con = _connect()
        try:
            if con.execute("SELECT 1 FROM users WHERE username = ?", (uname,)).fetchone():
                raise ValueError(f"User '{uname}' already exists.")
            con.execute(
                "INSERT INTO users (id, username, display_name, role, password_hash, is_active, created_at, "
                "scope_json, must_change_password, auth_source) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
                (
                    uid, uname, dname, role, pw_hash, now,
                    json.dumps(scope or {}, separators=(",", ":")),
                    1 if must_change_password else 0,
                    auth_source,
                ),
            )
            con.commit()
        finally:
            con.close()
    return {
        "id": uid, "username": uname, "display_name": dname, "role": role, "is_active": True,
        "created_at": now, "scope": scope or {}, "must_change_password": must_change_password,
        "totp_enabled": False, "auth_source": auth_source,
    }


def bootstrap_admin(*, username: str, password: str, display_name: str = "Organization Admin") -> dict[str, Any]:
    with _AUTH_LOCK:
        if user_count() > 0:
            raise PermissionError("Organization is already initialized; ask an admin to create your account.")
        return create_user(username=username, password=password, role="admin", display_name=display_name)


def authenticate_user(username: str, password: str) -> dict[str, Any] | None:
    """Verify a password (not a second factor) and return the user record.

    Failed attempts are counted and the account is locked for LOCKOUT_SECONDS after
    MAX_FAILED_LOGINS, which makes online guessing impractical.
    """
    uname = (username or "").strip().lower()
    now = time.time()
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute(
                "SELECT id, username, display_name, role, password_hash, is_active, locked_until, "
                "failed_attempts, scope_json, must_change_password, totp_enabled, auth_source, token_version "
                "FROM users WHERE username = ?",
                (uname,),
            ).fetchone()
            if not row or not int(row[5]):
                return None
            if row[6] and float(row[6]) > now:
                return None
            if not verify_password(password or "", row[4]):
                attempts = int(row[7] or 0) + 1
                locked_until = (now + LOCKOUT_SECONDS) if attempts >= MAX_FAILED_LOGINS else None
                con.execute(
                    "UPDATE users SET failed_attempts = ?, locked_until = ? WHERE id = ?",
                    (attempts, locked_until, row[0]),
                )
                con.commit()
                return None
            stamp = datetime.now().isoformat(timespec="seconds")
            con.execute(
                "UPDATE users SET last_login_at = ?, last_seen_at = ?, failed_attempts = 0, locked_until = NULL "
                "WHERE id = ?",
                (stamp, stamp, row[0]),
            )
            con.commit()
            return {
                "id": row[0], "username": row[1], "display_name": row[2], "role": row[3],
                "is_active": True, "scope": _json_obj(row[8]),
                "must_change_password": bool(row[9]), "totp_enabled": bool(row[10]),
                "auth_source": row[11], "token_version": int(row[12] or 0),
            }
        finally:
            con.close()


def create_api_key(user_id: str, name: str = "default") -> dict[str, Any]:
    raw = f"sc_{secrets.token_hex(4)}_{secrets.token_urlsafe(24)}"
    key_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    prefix = raw[:11]
    kid = f"k_{secrets.token_hex(6)}"
    now = datetime.now().isoformat(timespec="seconds")
    with _AUTH_LOCK:
        con = _connect()
        try:
            con.execute(
                "INSERT INTO api_keys (id, user_id, name, key_prefix, key_hash, is_active, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?)",
                (kid, user_id, (name or "default")[:64], prefix, key_hash, now),
            )
            con.commit()
        finally:
            con.close()
    return {"id": kid, "name": name, "prefix": prefix, "api_key": raw, "created_at": now}


def verify_api_key(raw_key: str) -> dict[str, Any] | None:
    if not raw_key or not raw_key.startswith("sc_"):
        return None
    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute(
                "SELECT u.id, u.username, u.display_name, u.role, u.is_active, k.id "
                "FROM api_keys k JOIN users u ON u.id = k.user_id "
                "WHERE k.key_hash = ? AND k.is_active = 1",
                (key_hash,),
            ).fetchone()
            if not row or not int(row[4]):
                return None
            now = datetime.now().isoformat(timespec="seconds")
            con.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now, row[5]))
            con.commit()
            return {"id": row[0], "username": row[1], "display_name": row[2], "role": row[3], "auth_type": "api_key"}
        finally:
            con.close()


def list_users() -> list[dict[str, Any]]:
    with _AUTH_LOCK:
        con = _connect()
        try:
            rows = con.execute(
                "SELECT id, username, display_name, role, is_active, created_at, last_login_at, "
                "scope_json, totp_enabled, auth_source, locked_until FROM users ORDER BY created_at"
            ).fetchall()
            return [
                {
                    "id": r[0],
                    "username": r[1],
                    "display_name": r[2],
                    "role": r[3],
                    "is_active": bool(r[4]),
                    "created_at": r[5],
                    "last_login_at": r[6],
                    "scope": _json_obj(r[7]),
                    "totp_enabled": bool(r[8]),
                    "auth_source": r[9],
                    "locked": bool(r[10]) and float(r[10]) > time.time(),
                }
                for r in rows
            ]
        finally:
            con.close()


def get_user(user_id: str) -> dict[str, Any] | None:
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute(f"{_USER_SELECT} WHERE id = ?", (user_id,)).fetchone()
            return _user_dict(row) if row else None
        finally:
            con.close()


def update_user(
    user_id: str,
    *,
    role: str | None = None,
    is_active: bool | None = None,
    display_name: str | None = None,
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if role is not None and role not in ROLES:
        raise ValueError(f"Role must be one of {ROLES}.")
    if scope is not None and not isinstance(scope, dict):
        raise ValueError("scope must be a JSON object")
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute("SELECT id, role, is_active FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise KeyError(user_id)
            if role is not None and row[1] == "admin" and role != "admin":
                admins = con.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1").fetchone()[0]
                if admins <= 1:
                    raise ValueError("Cannot demote the last active admin.")
            if is_active is False and row[1] == "admin":
                admins = con.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1").fetchone()[0]
                if admins <= 1:
                    raise ValueError("Cannot deactivate the last active admin.")
            if role is not None:
                con.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
            if is_active is not None:
                con.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if is_active else 0, user_id))
            if display_name is not None:
                con.execute("UPDATE users SET display_name = ? WHERE id = ?", (display_name.strip()[:80], user_id))
            if scope is not None:
                con.execute(
                    "UPDATE users SET scope_json = ? WHERE id = ?",
                    (json.dumps(scope, separators=(",", ":")), user_id),
                )
            con.commit()
            u = con.execute(
                "SELECT id, username, display_name, role, is_active, created_at, last_login_at, "
                "scope_json, totp_enabled, auth_source, locked_until FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            return {
                "id": u[0], "username": u[1], "display_name": u[2], "role": u[3],
                "is_active": bool(u[4]), "created_at": u[5], "last_login_at": u[6],
                "scope": _json_obj(u[7]), "totp_enabled": bool(u[8]), "auth_source": u[9],
                "locked": bool(u[10]) and float(u[10]) > time.time(),
            }
        finally:
            con.close()


def revoke_user_tokens(user_id: str) -> None:
    """Invalidate every issued session token for a user (password reset, forced logout)."""
    with _AUTH_LOCK:
        con = _connect()
        try:
            con.execute("UPDATE users SET token_version = token_version + 1 WHERE id = ?", (user_id,))
            con.commit()
        finally:
            con.close()


def set_password(user_id: str, password: str, *, must_change: bool = False, revoke_sessions: bool = True) -> None:
    pw_hash = hash_password(password)
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise KeyError(user_id)
            con.execute(
                "UPDATE users SET password_hash = ?, must_change_password = ? WHERE id = ?",
                (pw_hash, 1 if must_change else 0, user_id),
            )
            if revoke_sessions:
                con.execute("UPDATE users SET token_version = token_version + 1 WHERE id = ?", (user_id,))
            con.commit()
        finally:
            con.close()


def verify_user_password(user_id: str, password: str) -> bool:
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
        finally:
            con.close()
    return bool(row and verify_password(password or "", row[0]))


def change_password(user_id: str, current_password: str, new_password: str) -> None:
    if not verify_user_password(user_id, current_password):
        raise ValueError("Current password is incorrect.")
    if current_password == new_password:
        raise ValueError("New password must differ from the current password.")
    set_password(user_id, new_password, must_change=False, revoke_sessions=True)


def start_mfa_enrollment(user_id: str, issuer: str = "SQL Analytics Console") -> dict[str, Any]:
    """Create a pending TOTP secret; it is not enforced until activate_mfa succeeds."""
    user = get_user(user_id)
    if not user:
        raise KeyError(user_id)
    secret = totp.generate_secret()
    with _AUTH_LOCK:
        con = _connect()
        try:
            con.execute("UPDATE users SET totp_secret = ?, totp_enabled = 0, totp_last_step = NULL WHERE id = ?", (secret, user_id))
            con.commit()
        finally:
            con.close()
    return {
        "secret": secret,
        "otpauth_uri": totp.provisioning_uri(secret, user["username"], issuer),
        "issuer": issuer,
        "digits": totp.DEFAULT_DIGITS,
        "period": totp.DEFAULT_PERIOD,
    }


def activate_mfa(user_id: str, code: str) -> None:
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute("SELECT totp_secret FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row or not row[0]:
                raise ValueError("Start enrollment before activating MFA.")
            ok, counter = totp.verify(str(row[0]), code)
            if not ok:
                raise ValueError("Invalid or expired authenticator code.")
            con.execute(
                "UPDATE users SET totp_enabled = 1, totp_last_step = ? WHERE id = ?", (counter, user_id)
            )
            con.commit()
        finally:
            con.close()


def disable_mfa(user_id: str, password: str, code: str) -> None:
    if not verify_user_password(user_id, password):
        raise ValueError("Password is incorrect.")
    if not verify_user_totp(user_id, code):
        raise ValueError("Invalid or expired authenticator code.")
    with _AUTH_LOCK:
        con = _connect()
        try:
            con.execute(
                "UPDATE users SET totp_enabled = 0, totp_secret = NULL, totp_last_step = NULL WHERE id = ?",
                (user_id,),
            )
            con.commit()
        finally:
            con.close()


def verify_user_totp(user_id: str, code: str) -> bool:
    """Verify and consume one TOTP step (replay-safe)."""
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute(
                "SELECT totp_secret, totp_enabled, totp_last_step FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if not row or not row[0] or not int(row[1]):
                return False
            ok, counter = totp.verify(str(row[0]), code, last_counter=int(row[2]) if row[2] is not None else None)
            if not ok:
                return False
            con.execute("UPDATE users SET totp_last_step = ? WHERE id = ?", (counter, user_id))
            con.commit()
            return True
        finally:
            con.close()


def reset_mfa(user_id: str) -> None:
    """Admin recovery path: remove a lost authenticator so the user can re-enroll."""
    with _AUTH_LOCK:
        con = _connect()
        try:
            con.execute("UPDATE users SET totp_enabled = 0, totp_secret = NULL, totp_last_step = NULL WHERE id = ?", (user_id,))
            con.commit()
        finally:
            con.close()


def upsert_sso_user(username: str, display_name: str, role: str) -> dict[str, Any]:
    """Just-in-time provision an SSO user, keeping role/display name in sync."""
    uname = (username or "").strip().lower()[:64]
    if not uname:
        raise ValueError("SSO identity carried no username")
    if role not in ROLES:
        role = "viewer"
    with _AUTH_LOCK:
        con = _connect()
        try:
            row = con.execute(f"{_USER_SELECT} WHERE username = ?", (uname,)).fetchone()
            if row:
                con.execute(
                    "UPDATE users SET display_name = ?, role = ?, auth_source = 'oidc', "
                    "last_login_at = ?, last_seen_at = ?, failed_attempts = 0, locked_until = NULL WHERE id = ?",
                    (display_name[:80], role, datetime.now().isoformat(timespec="seconds"),
                     datetime.now().isoformat(timespec="seconds"), row[0]),
                )
                con.commit()
        finally:
            con.close()
    if not row:
        created = create_user(
            username=uname,
            password=secrets.token_urlsafe(32),  # unusable local password
            role=role,
            display_name=display_name,
            auth_source="oidc",
            must_change_password=False,
        )
        return created
    user = get_user(row[0])
    if not user:
        raise ValueError("SSO user provisioning failed")
    return user


def record_audit(
    event_type: str,
    *,
    actor: dict[str, Any] | None = None,
    ip_address: str = "",
    detail: str = "",
    ok: bool = True,
) -> None:
    try:
        with _AUTH_LOCK:
            con = _connect()
            try:
                con.execute(
                    "INSERT INTO security_audit (timestamp, event_type, actor_id, actor_username, ip_address, detail, ok) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        datetime.now().isoformat(timespec="seconds"),
                        event_type[:64],
                        (actor or {}).get("id", ""),
                        (actor or {}).get("username", ""),
                        ip_address[:64],
                        detail[:400],
                        1 if ok else 0,
                    ),
                )
                con.commit()
            finally:
                con.close()
    except sqlite3.Error:
        # An audit trail that loses records silently is worse than one that fails loudly.
        _AUDIT_LOG.exception(
            "security audit write failed",
            extra={"event": event_type, "actor": (actor or {}).get("username", "-")},
        )
        if os.environ.get("AUDIT_STRICT", "0").strip() in ("1", "true", "yes"):
            raise


def list_audit(limit: int = 100) -> list[dict[str, Any]]:
    with _AUTH_LOCK:
        con = _connect()
        try:
            rows = con.execute(
                "SELECT id, timestamp, event_type, actor_id, actor_username, ip_address, detail, ok "
                "FROM security_audit ORDER BY id DESC LIMIT ?",
                (max(1, min(500, int(limit))),),
            ).fetchall()
            return [
                {
                    "id": r[0], "timestamp": r[1], "event_type": r[2],
                    "actor_id": r[3], "actor_username": r[4], "ip_address": r[5],
                    "detail": r[6], "ok": bool(r[7]),
                }
                for r in rows
            ]
        finally:
            con.close()


class SlidingWindowRateLimiter:
    """Cross-process sliding-window limiter (SQLite, WAL, ``BEGIN IMMEDIATE``).

    Shared by every uvicorn worker on the host, so ``--workers N`` or a restart no
    longer resets login/chat quotas. Fails closed if the state database is broken.
    """

    def __init__(self, namespace: str = "api") -> None:
        self._limiter = state_store.SqliteRateLimiter(namespace=namespace)

    def check(self, key: str, limit: int, window_seconds: int = 60) -> tuple[bool, int]:
        return self._limiter.check(key, limit=limit, window_seconds=window_seconds)
