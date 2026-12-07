"""Cross-process runtime state: rate-limit windows and short-lived OIDC state.

The previous implementation kept both in process memory, so ``--workers N`` (or a
restart) silently reset rate limits and dropped an in-flight SSO handshake. This
module stores them in the same SQLite database as users/audit, using WAL and
``BEGIN IMMEDIATE`` so multiple worker processes on one host share one view.

DuckDB workspaces remain per-process by design; see docs/ADR-001.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
_INIT: set[str] = set()


def db_path() -> Path:
    override = os.environ.get("STATE_DB_PATH", "").strip()
    if override:
        return Path(override)
    import memory_logger  # late import: tests patch LOGS_DIR at runtime

    return memory_logger.LOGS_DIR.parent / "runtime_state.db"


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=15.0)
    key = str(path)
    if key not in _INIT:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA busy_timeout=15000")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS rate_events (
                namespace TEXT NOT NULL,
                key TEXT NOT NULL,
                ts REAL NOT NULL
            )
            """
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_rate_events_lookup ON rate_events(namespace, key, ts)")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS oidc_states (
                state TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        con.commit()
        _INIT.add(key)
    return con


class SqliteRateLimiter:
    """Sliding-window limiter shared by every worker process on this host."""

    def __init__(self, namespace: str = "default") -> None:
        self.namespace = namespace

    def check(self, key: str, limit: int, window_seconds: int = 60) -> tuple[bool, int]:
        if limit <= 0:
            return True, 0
        now = time.time()
        cutoff = now - window_seconds
        with _LOCK:
            try:
                con = _connect()
                try:
                    con.execute("BEGIN IMMEDIATE")
                    con.execute("DELETE FROM rate_events WHERE ts < ?", (now - max(window_seconds * 4, 3600),))
                    rows = con.execute(
                        "SELECT ts FROM rate_events WHERE namespace = ? AND key = ? AND ts >= ? ORDER BY ts",
                        (self.namespace, str(key), cutoff),
                    ).fetchall()
                    if len(rows) >= limit:
                        oldest = float(rows[0][0])
                        retry_after = max(1, int(window_seconds - (now - oldest)))
                        con.commit()
                        return False, retry_after
                    con.execute(
                        "INSERT INTO rate_events (namespace, key, ts) VALUES (?, ?, ?)",
                        (self.namespace, str(key), now),
                    )
                    con.commit()
                    return True, 0
                finally:
                    con.close()
            except sqlite3.Error:
                # Fail closed: a broken limiter must not become a free-for-all.
                return False, window_seconds


def save_oidc_state(state: str, payload: str, ttl_seconds: int = 600) -> None:
    now = time.time()
    with _LOCK:
        con = _connect()
        try:
            con.execute("DELETE FROM oidc_states WHERE expires_at < ?", (now,))
            con.execute(
                "INSERT OR REPLACE INTO oidc_states (state, payload, expires_at) VALUES (?, ?, ?)",
                (state, payload, now + ttl_seconds),
            )
            con.commit()
        finally:
            con.close()


def pop_oidc_state(state: str) -> str | None:
    if not state:
        return None
    now = time.time()
    with _LOCK:
        con = _connect()
        try:
            row = con.execute("SELECT payload, expires_at FROM oidc_states WHERE state = ?", (state,)).fetchone()
            con.execute("DELETE FROM oidc_states WHERE state = ?", (state,))
            con.commit()
        finally:
            con.close()
    if not row:
        return None
    payload, expires_at = str(row[0]), float(row[1])
    return payload if expires_at >= now else None


def stats() -> dict[str, Any]:
    with _LOCK:
        con = _connect()
        try:
            events = con.execute("SELECT COUNT(*) FROM rate_events").fetchone()[0]
            states = con.execute("SELECT COUNT(*) FROM oidc_states").fetchone()[0]
        finally:
            con.close()
    return {"rate_events": int(events), "oidc_states": int(states), "backend": "sqlite"}
