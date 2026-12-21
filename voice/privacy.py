"""Data privacy enforcement for the Voice Analyst layer.

Rules:
1. Outbound LLMs receive ONLY question, schema, schema descriptions, history, and prior SQL.
2. DB errors sent back to an LLM are sanitized to error type + table/column names only.
3. TTS segments are tagged `schema_only` or `contains_data`; `contains_data` may NEVER
   be sent to cloud TTS engines.
4. Logs are redacted of result data.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

import leak_guard
from memory_logger import log_leak_incident, sanitize_error_text

TTS_SCOPE_SCHEMA_ONLY = "schema_only"
TTS_SCOPE_CONTAINS_DATA = "contains_data"
CLOUD_TTS_ENGINES = {"edge_tts", "elevenlabs", "vapi", "browser_cloud", "google_tts"}
LOCAL_TTS_ENGINES = {"piper", "os_voice", "browser_local", "text_only"}

_SINGLE_QUOTED_RE = re.compile(r"'(?:''|[^'])*'")
_DOUBLE_QUOTED_RE = re.compile(r'"(?:""|[^"])*"')
_NUM_TOKEN_RE = re.compile(r"(?<![A-Za-z_])\d+(?:\.\d+)?(?![A-Za-z_])")


def assert_schema_only_payload(
    system: str,
    user: str,
    *,
    provider: str,
    model: str,
    purpose: str = "voice_sql",
) -> dict[str, Any]:
    """Validate that an outbound LLM prompt contains zero result rows or data dumps."""
    if provider == "ollama":
        return {"verdict": "local", "blocking": False, "findings": []}
    verdict = leak_guard.classify_payload(system, user)
    if verdict.get("blocking"):
        log_leak_incident(
            provider=provider,
            model=model,
            purpose=purpose,
            classification=verdict,
            system=system,
            user=user,
        )
        err = PermissionError(leak_guard.LEAK_BLOCK_MESSAGE)
        err.leak_findings = verdict.get("findings", [])  # type: ignore[attr-defined]
        raise err
    return verdict


def sanitize_db_error(
    error_text: str,
    *,
    known_tables: Iterable[str] = (),
    known_columns: Iterable[str] = (),
) -> str:
    """Sanitize a DB error to error type + known table/column names only (strip all literals/values)."""
    cleaned = sanitize_error_text(error_text or "")
    # Extract error type prefix (e.g. "Binder Error", "Catalog Error", "Parser Error")
    err_type = "SQLError"
    m = re.match(r"^\s*([A-Za-z ]+Error)\s*:", cleaned)
    if m:
        err_type = m.group(1).strip()

    # Preserve only known schema identifiers; strip all quoted literals and numbers
    table_set = {t.lower(): t for t in known_tables if t}
    col_set = {c.lower(): c for c in known_columns if c}
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", _SINGLE_QUOTED_RE.sub(" ", cleaned))

    found_tables: list[str] = []
    found_cols: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in table_set and table_set[low] not in found_tables:
            found_tables.append(table_set[low])
        elif low in col_set and col_set[low] not in found_cols:
            found_cols.append(col_set[low])

    parts = [err_type]
    if found_tables:
        parts.append(f"tables=[{', '.join(found_tables[:6])}]")
    if found_cols:
        parts.append(f"columns=[{', '.join(found_cols[:8])}]")
    if not found_tables and not found_cols:
        # Fallback: strip all quoted strings and numbers from first line
        first = cleaned.splitlines()[0] if cleaned else "Query execution failed"
        first = _SINGLE_QUOTED_RE.sub("<val>", first)
        first = _DOUBLE_QUOTED_RE.sub("<ident>", first)
        first = _NUM_TOKEN_RE.sub("<n>", first)
        parts.append(first[:140])
    return " | ".join(parts)


def redact_log_text(text: str, *, canary_values: Iterable[str] = ()) -> str:
    """Redact result literals, numbers, and any explicit values from log lines."""
    out = sanitize_error_text(str(text or ""))
    for val in canary_values:
        s = str(val or "").strip()
        if s and len(s) >= 2:
            out = out.replace(s, "[REDACTED]")
    out = _SINGLE_QUOTED_RE.sub("'<val>'", out)
    return out


def assert_tts_privacy(scope: str, engine_kind: str) -> None:
    """Enforce that `contains_data` text never reaches a cloud TTS engine."""
    if scope not in (TTS_SCOPE_SCHEMA_ONLY, TTS_SCOPE_CONTAINS_DATA):
        raise ValueError(f"Invalid TTS scope: {scope!r}")
    if scope == TTS_SCOPE_CONTAINS_DATA and engine_kind in CLOUD_TTS_ENGINES:
        raise PermissionError(
            f"PRIVACY BLOCK: TTS segment tagged '{scope}' cannot use cloud engine '{engine_kind}'."
        )

