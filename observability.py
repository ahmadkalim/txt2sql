"""Structured JSON logging, request correlation and log-retention helpers."""
from __future__ import annotations

import json
import logging
import os
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")
actor_ctx: ContextVar[str] = ContextVar("actor", default="-")

_CONFIGURED = False


class JsonFormatter(logging.Formatter):
    """One JSON object per line — ingestible by Loki/ELK/Datadog without a parser."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_ctx.get(),
            "actor": actor_ctx.get(),
        }
        for key in ("method", "path", "status", "duration_ms", "event", "sql_sha256", "tables", "rows"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for noisy in ("uvicorn.access", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, root.level))
    _CONFIGURED = True


def purge_expired_logs(days: int | None = None) -> int:
    """Delete audit/log files older than the retention window.

    Enterprise data-protection baselines require a bounded retention period; the
    default is 30 days and can be changed with ``LOG_RETENTION_DAYS``.
    """
    if days is None:
        try:
            days = int(os.environ.get("LOG_RETENTION_DAYS", "30"))
        except ValueError:
            days = 30
    if days <= 0:
        return 0
    import memory_logger

    cutoff = time.time() - days * 86400
    removed = 0
    targets = [memory_logger.LLM_IO_DIR, memory_logger.LOGS_DIR]
    for directory in targets:
        try:
            for path in Path(directory).glob("*"):
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
        except OSError:
            continue
    return removed
