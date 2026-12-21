"""Request log and thumbs feedback for the hosted API.

One SQLite table for queries and one for votes, plus an append-only JSONL file that a
log shipper can read. A row never stores data values: only the question text (or its
SHA-256 when LOG_STORE_QUESTIONS=0), the generated SQL, timing and the answer type.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
_INIT: set[str] = set()


def _logs_dir() -> Path:
    import memory_logger  # late import: tests patch this at runtime

    return memory_logger.LOGS_DIR


def db_path() -> Path:
    override = os.environ.get("API_DB_PATH", "").strip()
    if override:
        return Path(override)
    return _logs_dir().parent / "api_state.db"


def jsonl_path() -> Path:
    override = os.environ.get("API_LOG_PATH", "").strip()
    if override:
        return Path(override)
    return _logs_dir() / "api_requests.jsonl"


def store_questions() -> bool:
    return os.environ.get("LOG_STORE_QUESTIONS", "1").strip().lower() not in ("0", "false", "no", "off")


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
            CREATE TABLE IF NOT EXISTS api_requests (
                request_id TEXT PRIMARY KEY,
                ts TEXT NOT NULL,
                client TEXT NOT NULL,
                prompt TEXT NOT NULL,
                prompt_sha TEXT NOT NULL,
                answer_type TEXT NOT NULL,
                mode TEXT,
                sql_text TEXT,
                schema_version TEXT,
                model TEXT,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                error_code TEXT,
                warnings TEXT,
                ip TEXT,
                chat_text TEXT
            )
            """
        )
        cols = {r[1] for r in con.execute("PRAGMA table_info(api_requests)")}
        if "chat_text" not in cols:
            con.execute("ALTER TABLE api_requests ADD COLUMN chat_text TEXT")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS api_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id TEXT UNIQUE NOT NULL,
                rating TEXT NOT NULL CHECK (rating IN ('up','down')),
                comment TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS api_executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                status TEXT NOT NULL,
                row_count INTEGER,
                elapsed_ms INTEGER,
                error_number INTEGER,
                error_message TEXT NOT NULL DEFAULT '',
                retried INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_exec_request ON api_executions(request_id)"
        )
        con.commit()
        _INIT.add(key)
    return con


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def record_request(
    *,
    request_id: str,
    client: str,
    prompt: str,
    answer_type: str,
    mode: str = "",
    sql: str = "",
    schema_version: str = "",
    model: str = "",
    latency_ms: int = 0,
    error_code: str = "",
    warnings: list[str] | None = None,
    ip: str = "",
    chat: str = "",
) -> None:
    """Write one request line. Never raises: logging must not break an answer."""
    ts = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    stored_prompt = prompt if store_questions() else ""
    row = {
        "request_id": request_id,
        "ts": ts,
        "client": client,
        "prompt": stored_prompt,
        "prompt_sha": _sha(prompt),
        "answer_type": answer_type,
        "mode": mode,
        "sql": sql,
        "schema_version": schema_version,
        "model": model,
        "latency_ms": int(latency_ms),
        "error_code": error_code,
        "warnings": warnings or [],
        "ip": ip,
        "chat": chat or "",
    }
    try:
        path = jsonl_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK, path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    try:
        with _LOCK:
            con = _connect()
            try:
                con.execute(
                    "INSERT OR REPLACE INTO api_requests (request_id, ts, client, prompt, prompt_sha, "
                    "answer_type, mode, sql_text, schema_version, model, latency_ms, error_code, "
                    "warnings, ip, chat_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row["request_id"], row["ts"], row["client"], row["prompt"], row["prompt_sha"],
                        row["answer_type"], row["mode"], row["sql"], row["schema_version"],
                        row["model"], row["latency_ms"], row["error_code"],
                        json.dumps(row["warnings"]), row["ip"], row["chat"],
                    ),
                )
                con.commit()
            finally:
                con.close()
    except sqlite3.Error:
        pass


def get_request(request_id: str) -> dict[str, Any] | None:
    """One logged request, or None. Used by the execution feedback retry."""
    with _LOCK:
        con = _connect()
        try:
            row = con.execute(
                "SELECT request_id, prompt, answer_type, sql_text, mode, schema_version, ts "
                "FROM api_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
        finally:
            con.close()
    if not row:
        return None
    return {
        "request_id": row[0],
        "prompt": row[1] or "",
        "answer_type": row[2] or "",
        "sql": row[3] or "",
        "mode": row[4] or "",
        "schema_version": row[5] or "",
        "ts": row[6],
    }


def record_execution(
    *,
    request_id: str,
    status: str,
    row_count: int | None = None,
    elapsed_ms: int | None = None,
    error_number: int | None = None,
    error_message: str = "",
) -> int:
    """Store what the caller's database did with the SQL. Returns the execution id."""
    with _LOCK:
        con = _connect()
        try:
            cur = con.execute(
                "INSERT INTO api_executions (request_id, ts, status, row_count, elapsed_ms, "
                "error_number, error_message, retried) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    request_id,
                    time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    status,
                    row_count,
                    elapsed_ms,
                    error_number,
                    (error_message or "")[:400],
                ),
            )
            con.commit()
            return int(cur.lastrowid or 0)
        finally:
            con.close()


def mark_retried(execution_id: int) -> None:
    """Flag one execution report as the one that caused a repair attempt."""
    if not execution_id:
        return
    with _LOCK:
        con = _connect()
        try:
            con.execute("UPDATE api_executions SET retried = 1 WHERE id = ?", (int(execution_id),))
            con.commit()
        finally:
            con.close()


def execution_retry_count(request_id: str) -> int:
    """How many repair attempts this request already used. Caps the loop."""
    with _LOCK:
        con = _connect()
        try:
            row = con.execute(
                "SELECT COUNT(*) FROM api_executions WHERE request_id = ? AND retried = 1",
                (request_id,),
            ).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            con.close()


def executions(request_id: str) -> list[dict[str, Any]]:
    """Every execution report for one request, oldest first."""
    with _LOCK:
        con = _connect()
        try:
            rows = con.execute(
                "SELECT ts, status, row_count, elapsed_ms, error_number, error_message, retried "
                "FROM api_executions WHERE request_id = ? ORDER BY id",
                (request_id,),
            ).fetchall()
        finally:
            con.close()
    return [
        {
            "ts": r[0], "status": r[1], "row_count": r[2], "elapsed_ms": r[3],
            "error_number": r[4], "error_message": r[5], "retried": bool(r[6]),
        }
        for r in rows
    ]


def add_feedback(request_id: str, rating: str, comment: str = "") -> str:
    """Store one vote per request. Returns 'ok', 'unknown_request' or 'duplicate'."""
    if rating not in ("up", "down"):
        return "bad_rating"
    with _LOCK:
        con = _connect()
        try:
            row = con.execute(
                "SELECT 1 FROM api_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not row:
                return "unknown_request"
            try:
                con.execute(
                    "INSERT INTO api_feedback (request_id, rating, comment, created_at) VALUES (?, ?, ?, ?)",
                    (request_id, rating, (comment or "")[:2000], time.strftime("%Y-%m-%dT%H:%M:%S%z")),
                )
                con.commit()
            except sqlite3.IntegrityError:
                return "duplicate"
            return "ok"
        finally:
            con.close()


def feedback_stats(days: int = 30) -> dict[str, Any]:
    """Counts of votes and the worst rated questions in the window."""
    days = max(1, min(int(days), 365))
    with _LOCK:
        con = _connect()
        try:
            totals = dict(
                con.execute(
                    "SELECT rating, COUNT(*) FROM api_feedback GROUP BY rating"
                ).fetchall()
            )
            since = time.strftime(
                "%Y-%m-%dT00:00:00", time.localtime(time.time() - days * 86400)
            )
            worst = con.execute(
                "SELECT r.prompt, r.sql_text, r.answer_type, r.ts "
                "FROM api_feedback f JOIN api_requests r ON r.request_id = f.request_id "
                "WHERE f.rating = 'down' AND f.created_at >= ? ORDER BY f.created_at DESC LIMIT 50",
                (since,),
            ).fetchall()
            return {
                "up": int(totals.get("up", 0)),
                "down": int(totals.get("down", 0)),
                "window_days": days,
                "recent_down": [
                    {"prompt": r[0], "sql": r[1], "answer_type": r[2], "ts": r[3]} for r in worst
                ],
            }
        finally:
            con.close()
