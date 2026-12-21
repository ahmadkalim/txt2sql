"""Clean per-session conversation memory, persistent SQLite store & JSONL activity logger.
Stores ONLY clean (user_prompt, assistant_answer, sql, result_summary, error) turns.
Prompt history is strictly ZERO-DATA: sanitized user instructions + reference SQL only.
Never feeds internal critic prompts, retry scratchpads, pasted data blocks, previous
answers, or query-result values back into the prompt.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sqlite3
import threading
from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

LOGS_DIR = (
    Path("/tmp/logs/sessions")
    if os.environ.get("VERCEL")
    else (Path(__file__).resolve().parent / "logs" / "sessions")
)
LOGS_DIR.mkdir(parents=True, exist_ok=True)

_LOG_LOCK = threading.RLock()


def json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, float, str)):
        if isinstance(obj, float) and (obj != obj or obj in (float("inf"), float("-inf"))):
            return None
        return obj
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [json_safe(v) for v in obj]
    return str(obj)


# ---------------------------------------------------------------------------
# Zero-Data prompt scrubbing (shared by the app layer and the egress firewall)
# ---------------------------------------------------------------------------
_NUM_CELL_RE = re.compile(r"^[\s$€£¥()+\-]*[-+]?\d[\d,.\s]*%?[\s)]*$")
_DATE_CELL_RE = re.compile(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}$")
_SEP_ROW_RE = re.compile(r"^[\s|:\-+=_]+$")

# Markers of a pasted console dump / previous answer rather than a genuine instruction.
_RESULT_DUMP_RE = re.compile(
    r"thinking\s*(?:&|and)\s*execution\s*steps"
    r"|^\s*row\s*count\s*[:=]\s*\d+"
    r"|\brow\(s\)\s+returned\b"
    r"|^\s*result\s+for\b"
    r"|^\s*result\s+table\b"
    r"|\bexecuted\s+duckdb\s+query\b"
    r"|^\s*turn\s*#?\s*\d+\s*\|",
    re.IGNORECASE | re.MULTILINE,
)


def _split_row(line: str, delim: str) -> list[str]:
    if delim == "\t":
        cells = line.split("\t")
    elif delim == "|":
        cells = line.strip().strip("|").split("|")
    else:
        try:
            cells = next(csv.reader([line]))
        except Exception:
            cells = line.split(",")
    return [c.strip() for c in cells if c and c.strip()]


def is_tabular_data_line(line: str) -> bool:
    """True when a line looks like a pasted row of tabular data (TSV / pipe / CSV), never plain prose."""
    s = (line or "").strip()
    if not s or _SEP_ROW_RE.match(s):
        return False
    if s[0] in "{[":
        # JSON example/record: the JSON detector owns this shape, and the prompt's own
        # `{"mode": "A" | "B"}` template is not a pipe-delimited table.
        return False
    if "\t" in s and len(_split_row(s, "\t")) >= 2:
        return True
    if "|" in s:
        cells = _split_row(s, "|")
        # "|" is also an ordinary prose/schema separator ("schema hints: a | b"), so a
        # legitimate system prompt can contain several of them. Require a real table
        # shape: 3+ columns, or 2 columns where at least one cell is a number/date.
        if len(cells) >= 3 or (
            len(cells) >= 2 and any(_NUM_CELL_RE.match(c) or _DATE_CELL_RE.match(c) for c in cells)
        ):
            return True
    if "," in s:
        cells = _split_row(s, ",")
        if len(cells) >= 2:
            # Require 2+ data-looking cells so ordinary prose with commas is never treated as data.
            data_cells = sum(1 for c in cells if _NUM_CELL_RE.match(c) or _DATE_CELL_RE.match(c))
            if data_cells >= 2:
                return True
    return False


def contains_result_dump(text: str) -> bool:
    """True when the text carries pasted chat output / execution traces / result headers."""
    return bool(_RESULT_DUMP_RE.search(text or ""))


def contains_tabular_data(text: str, min_lines: int = 2) -> bool:
    """True when the text carries at least `min_lines` tabular data rows."""
    count = sum(1 for line in (text or "").splitlines() if is_tabular_data_line(line))
    return count >= max(1, min_lines)


def contains_single_data_row(text: str, min_cells: int = 5) -> bool:
    """True when even ONE line looks like a copied database row.

    `contains_tabular_data()` needs two consecutive rows, so a single pasted row
    (the most likely copy-paste leak) could slip past it. A line with 5+ numeric /
    date cells is a data row, not a sentence, so the firewall rejects it too.
    """
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or _SEP_ROW_RE.match(s):
            continue
        for delim in ("\t", "|", ","):
            if delim not in s:
                continue
            cells = _split_row(s, delim)
            data_cells = sum(1 for c in cells if _NUM_CELL_RE.match(c) or _DATE_CELL_RE.match(c))
            if data_cells >= min_cells:
                return True
    return False


def scrub_prompt_data(text: str) -> str:
    """Strip pasted tabular blocks (consecutive or blank-line-separated) and result dumps.

    Raw rows must be ingested into `staging.*` locally, never carried into an LLM prompt.
    """
    raw = text or ""
    if not raw.strip():
        return ""
    lines = raw.splitlines()
    drop = [False] * len(lines)
    tabular_indices: list[int] = []

    for i, line in enumerate(lines):
        if _RESULT_DUMP_RE.search(line) or contains_single_data_row(line):
            drop[i] = True
            continue
        if is_tabular_data_line(line):
            tabular_indices.append(i)

    # Drop ALL tabular lines whenever 2+ tabular data lines appear in the prompt
    # (even if separated by blank lines or commentary), plus 2+ consecutive runs.
    if len(tabular_indices) >= 2:
        for i in tabular_indices:
            drop[i] = True
    else:
        i = 0
        while i < len(lines):
            if not drop[i] and is_tabular_data_line(lines[i]):
                j = i
                while j < len(lines) and not drop[j] and is_tabular_data_line(lines[j]):
                    j += 1
                if j - i >= 2:
                    for k in range(i, j):
                        drop[k] = True
                i = j
            else:
                i += 1

    kept: list[str] = []
    for i, line in enumerate(lines):
        if drop[i]:
            continue
        if line.strip() or (kept and kept[-1].strip()):
            kept.append(line)
    return "\n".join(kept).strip()


_QUOTED_VALUE_RE = re.compile(r"'(?:''|[^'])*'")
_DBL_QUOTED_VALUE_RE = re.compile(r'"(?:""|[^"])*"')
_DECIMAL_NUMBER_RE = re.compile(r"(?<![\w.])[-+]?\d+\.\d+(?![\w])")
_LONG_NUMBER_RE = re.compile(r"(?<![\w.])\d{4,}(?:[.,]\d+)?(?![\w])")
_OP_NUMBER_RE = re.compile(r"([=<>!]+\s*)[-+]?\d+(?:\.\d+)?(?![\w.])")


def sanitize_error_text(text: str, max_len: int = 400) -> str:
    """Strip cell values and identifiers from engine error text before echoing to any LLM.

    DuckDB errors can quote the value that failed (e.g. "Could not convert string
    'ACME CORP' to INT64" or 'Referenced column "CONFIDENTIAL" not found'), which would
    otherwise leak data through the SQL-retry prompt. Type names (e.g. INT32) and the
    error class survive so the model can still fix the query.
    """
    clean = str(text or "")
    clean = _QUOTED_VALUE_RE.sub("'<value redacted>'", clean)
    clean = _DBL_QUOTED_VALUE_RE.sub('"<identifier redacted>"', clean)
    clean = _OP_NUMBER_RE.sub(r"\1<number redacted>", clean)
    clean = _DECIMAL_NUMBER_RE.sub("<number redacted>", clean)
    clean = _LONG_NUMBER_RE.sub("<number redacted>", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:max_len]


EGRESS_LOG = LOGS_DIR.parent / "egress.jsonl"
LEAK_INCIDENTS_LOG = LOGS_DIR.parent / "leak_incidents.jsonl"
LLM_IO_DIR = LOGS_DIR.parent / "llm_io"
LLM_IO_DIR.mkdir(parents=True, exist_ok=True)

# Never persist provider credentials, even if a prompt or error echoes one.
_SECRET_PATTERNS = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "<redacted-gemini-key>"),
    (re.compile(r"\bgsk_[0-9A-Za-z]{16,}"), "<redacted-groq-key>"),
    (re.compile(r"\bsk-or-v1-[0-9A-Za-z]{16,}"), "<redacted-openrouter-key>"),
    (re.compile(r"\bsk-[0-9A-Za-z_\-]{16,}"), "<redacted-api-key>"),
    (re.compile(r"(?i)\b(api[_\- ]?key|authorization|bearer|x-goog-api-key)\b\s*[:=]\s*\S+"), "<redacted-credential>"),
)


def _redact_secrets(text: str) -> str:
    out = str(text or "")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def log_egress_event(
    provider: str,
    model: str,
    system: str,
    user: str,
    *,
    cloud: bool = False,
    blocked: bool = False,
    purpose: str = "chat",
    verdict: str = "clean",
    detectors: list[str] | None = None,
) -> None:
    """Append a DATA-FREE fingerprint of an outbound LLM payload (thread-safe audit trail)."""
    payload = f"{system or ''}\n{user or ''}"
    record = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "purpose": purpose,
        "provider": provider,
        "model": model,
        "cloud": cloud,
        "blocked": blocked,
        "system_chars": len(system or ""),
        "user_chars": len(user or ""),
        "payload_sha256": hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()[:16],
        "tabular_detected": contains_tabular_data(user or "", min_lines=2),
        "single_row_detected": contains_single_data_row(user or ""),
        "result_dump_detected": contains_result_dump(payload),
        "leak_verdict": verdict,
        "leak_detectors": sorted(detectors or []),
    }
    try:
        with _LOG_LOCK:
            EGRESS_LOG.parent.mkdir(parents=True, exist_ok=True)
            with EGRESS_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def log_leak_incident(
    *,
    provider: str,
    model: str,
    purpose: str,
    classification: dict[str, Any],
    system: str = "",
    user: str = "",
) -> None:
    """Record a blocked data-leak attempt (payload never left the machine)."""
    findings = list(classification.get("findings") or [])[:6]
    payload = f"{system or ''}\n{user or ''}"
    record = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "event": "data_leak_blocked",
        "action": "blocked_not_sent",
        "provider": provider,
        "model": model,
        "purpose": purpose,
        "verdict": classification.get("verdict"),
        "detectors": sorted({str(f.get("detector")) for f in findings if f.get("detector")}),
        "finding_count": len(classification.get("findings") or []),
        "reasons": [_redact_secrets(str(r))[:300] for r in (classification.get("reasons") or [])[:6]],
        "system_chars": len(system or ""),
        "user_chars": len(user or ""),
        "payload_sha256": hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()[:16],
        "evidence": [
            {
                "detector": str(f.get("detector")),
                "source": str(f.get("source")),
                "severity": str(f.get("severity")),
                "count": f.get("count"),
                "data_values": f.get("data_values"),
                "sample_masked": _redact_secrets(str(f.get("sample_masked") or ""))[:240],
            }
            for f in findings
        ],
        "note": "Payload was not transmitted. Samples are shape-only; cell values are masked.",
    }
    try:
        with _LOG_LOCK:
            LEAK_INCIDENTS_LOG.parent.mkdir(parents=True, exist_ok=True)
            with LEAK_INCIDENTS_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def log_llm_exchange(
    *,
    provider: str,
    model: str,
    system: str,
    user: str,
    response: str = "",
    reasoning: str = "",
    cloud: bool = False,
    ok: bool = True,
    blocked: bool = False,
    error: str = "",
    latency_ms: float | None = None,
    purpose: str = "chat",
) -> Path | None:
    """Persist an LLM exchange (thread-safe).

    Prompt/response text is only written when ``AUDIT_STORE_PROMPTS=1``; the default
    stores lengths and SHA-256 digests, which keeps troubleshooting and forensics
    possible without retaining business content at rest.
    """
    now = datetime.now()
    store_prompts = os.environ.get("AUDIT_STORE_PROMPTS", "0").strip() in ("1", "true", "yes")
    record = {
        "timestamp": now.isoformat(timespec="seconds"),
        "purpose": purpose,
        "provider": provider,
        "model": model,
        "cloud": cloud,
        "ok": ok,
        "blocked": blocked,
        "latency_ms": latency_ms,
        "system_chars": len(system or ""),
        "user_chars": len(user or ""),
        "response_chars": len(response or ""),
        "prompts_stored": store_prompts,
        "system_sha256": hashlib.sha256((system or "").encode("utf-8", "replace")).hexdigest()[:32],
        "user_sha256": hashlib.sha256((user or "").encode("utf-8", "replace")).hexdigest()[:32],
        "response_sha256": hashlib.sha256((response or "").encode("utf-8", "replace")).hexdigest()[:32],
        "error": _redact_secrets(error),
    }
    if store_prompts:
        record.update(
            {
                "system_prompt": _redact_secrets(system),
                "user_prompt": _redact_secrets(user),
                "response_text": _redact_secrets(response),
                "reasoning_text": _redact_secrets(reasoning),
            }
        )
    path = LLM_IO_DIR / f"llm_io_{now.strftime('%Y-%m-%d')}.jsonl"
    try:
        with _LOG_LOCK:
            LLM_IO_DIR.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return path
    except OSError:
        return None


class SessionStore:
    """Thread-safe, SQLite-backed session history with bounded LRU RAM cache.

    Supports multi-user scoping (`user_id` prefixing) while preserving simple `session_id`
    APIs for direct unit tests. Derives its SQLite path from `LOGS_DIR.parent` so tests
    patching `memory_logger.LOGS_DIR` never touch production state.
    """

    def __init__(self, max_turns_in_prompt: int = 8, max_cached_sessions: int = 256) -> None:
        self.max_turns = max_turns_in_prompt
        self.max_cached_sessions = max_cached_sessions
        self._lock = threading.RLock()
        self._history: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
        self._counters: dict[str, int] = {}
        self._init_dbs: set[str] = set()

    def _db_path(self) -> Path:
        return LOGS_DIR.parent / "console_state.db"

    def _connect(self) -> sqlite3.Connection:
        db_path = self._db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(db_path), timeout=10.0)
        key = str(db_path)
        if key not in self._init_dbs:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS session_counters (
                    session_key TEXT PRIMARY KEY,
                    last_turn INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS session_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_key TEXT NOT NULL,
                    turn_index INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    executed_model TEXT NOT NULL,
                    user_prompt TEXT NOT NULL,
                    assistant_answer TEXT NOT NULL,
                    sql TEXT NOT NULL,
                    result_summary TEXT NOT NULL,
                    error TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_session_turns_key_idx ON session_turns(session_key, turn_index)"
            )
            con.commit()
            self._init_dbs.add(key)
        return con

    @staticmethod
    def _scope_key(session_id: str, user_id: str | None = None) -> str:
        sid = session_id or "default"
        if user_id and not sid.startswith(f"{user_id}::"):
            return f"{user_id}::{sid}"
        return sid

    def _evict_if_needed(self) -> None:
        while len(self._history) > self.max_cached_sessions:
            old_key, _ = self._history.popitem(last=False)
            self._counters.pop(old_key, None)

    def _load_turns_locked(self, skey: str) -> list[dict[str, Any]]:
        if skey in self._history:
            self._history.move_to_end(skey)
            return self._history[skey]
        try:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT turn_index, mode, executed_model, user_prompt, assistant_answer, sql, result_summary, error "
                    "FROM session_turns WHERE session_key = ? ORDER BY turn_index DESC LIMIT ?",
                    (skey, self.max_turns),
                ).fetchall()
                cnt_row = con.execute(
                    "SELECT last_turn FROM session_counters WHERE session_key = ?",
                    (skey,),
                ).fetchone()
            finally:
                con.close()
            turns = [
                {
                    "turn_index": r[0],
                    "mode": r[1],
                    "executed_model": r[2],
                    "user_prompt": r[3],
                    "assistant_answer": r[4],
                    "sql": r[5],
                    "result_summary": r[6],
                    "error": r[7],
                }
                for r in reversed(rows)
            ]
            self._history[skey] = turns
            if cnt_row:
                self._counters[skey] = int(cnt_row[0])
            self._evict_if_needed()
            return turns
        except sqlite3.Error:
            return self._history.setdefault(skey, [])

    def next_turn_index(self, session_id: str, user_id: str | None = None) -> int:
        skey = self._scope_key(session_id, user_id)
        with self._lock:
            now_iso = datetime.now().isoformat(timespec="seconds")
            idx = self._counters.get(skey)
            try:
                con = self._connect()
                try:
                    row = con.execute(
                        "SELECT last_turn FROM session_counters WHERE session_key = ?", (skey,)
                    ).fetchone()
                    cur = int(row[0]) if row else (idx or 0)
                    nxt = cur + 1
                    con.execute(
                        "INSERT INTO session_counters (session_key, last_turn, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(session_key) DO UPDATE SET last_turn = excluded.last_turn, updated_at = excluded.updated_at",
                        (skey, nxt, now_iso),
                    )
                    con.commit()
                finally:
                    con.close()
            except sqlite3.Error:
                nxt = (idx or 0) + 1
            self._counters[skey] = nxt
            return nxt

    def get_history(self, session_id: str, user_id: str | None = None) -> list[dict[str, Any]]:
        skey = self._scope_key(session_id, user_id)
        with self._lock:
            return list(self._load_turns_locked(skey))

    def clear(self, session_id: str, user_id: str | None = None) -> None:
        skey = self._scope_key(session_id, user_id)
        with self._lock:
            self._history.pop(skey, None)
            self._counters.pop(skey, None)
            try:
                con = self._connect()
                try:
                    con.execute("DELETE FROM session_turns WHERE session_key = ?", (skey,))
                    con.execute("DELETE FROM session_counters WHERE session_key = ?", (skey,))
                    con.commit()
                finally:
                    con.close()
            except sqlite3.Error:
                pass

    def format_prompt_history(self, session_id: str, user_id: str | None = None) -> str:
        """ZERO-DATA history: only sanitized user instructions + reference SQL.

        `assistant_answer`, `result_summary`, row counts, and result cell values are NEVER
        included, so no cloud LLM can ever read prior data from conversation memory.
        """
        turns = self.get_history(session_id, user_id=user_id)[-self.max_turns:]
        if not turns:
            return ""
        lines = [
            "CONVERSATIONAL CONTEXT ONLY (sanitized user instructions and reference SQL only — "
            "NEVER contains prior answers, row counts, result cells, or data values; ALWAYS run a "
            "fresh SQL query against the live DB instead of trusting earlier turns, even when the user repeats an earlier question):"
        ]
        for i, t in enumerate(turns, start=1):
            user_prompt = scrub_prompt_data(str(t.get("user_prompt", "")))
            if user_prompt:
                lines.append(f"Turn {i} User: {user_prompt}")
            if str(t.get("executed_model") or "") in ("ds_pipeline_ols", "ds_trend_summary"):
                continue
            sql = str(t.get("sql") or "").strip()
            if sql:
                lines.append(f"Turn {i} Prior SQL (reference only, re-query DB for results): {sql}")
        return "\n".join(lines)

    def record_turn(
        self,
        *,
        session_id: str,
        turn_index: int,
        user_prompt: str,
        assistant_answer: str,
        mode: str,
        executed_provider: str,
        executed_model: str,
        fallback_reason: str | None = None,
        sql: str = "",
        result_summary: str = "",
        error: str = "",
        thinking_steps: list[str] | None = None,
        user_id: str | None = None,
    ) -> Path:
        skey = self._scope_key(session_id, user_id)
        clean_user = scrub_prompt_data(user_prompt)
        now_iso = datetime.now().isoformat(timespec="seconds")
        clean_entry = json_safe({
            "turn_index": turn_index,
            "mode": mode,
            "executed_model": executed_model,
            "user_prompt": clean_user,
            "assistant_answer": assistant_answer,
            "sql": sql,
            "result_summary": result_summary,
            "error": error,
        })
        with self._lock:
            turns = self._load_turns_locked(skey)
            turns.append(clean_entry)
            if len(turns) > self.max_turns:
                del turns[:-self.max_turns]
            self._history[skey] = turns
            self._history.move_to_end(skey)
            self._evict_if_needed()

            try:
                con = self._connect()
                try:
                    con.execute(
                        "INSERT INTO session_turns "
                        "(session_key, turn_index, mode, executed_model, user_prompt, assistant_answer, sql, result_summary, error, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            skey,
                            int(turn_index),
                            str(mode),
                            str(executed_model),
                            str(clean_user),
                            str(assistant_answer),
                            str(sql),
                            str(result_summary),
                            str(error),
                            now_iso,
                        ),
                    )
                    con.commit()
                finally:
                    con.close()
            except sqlite3.Error:
                pass

            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", skey or "default") or "default"
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            log_path = LOGS_DIR / f"session_{safe_id}.jsonl"
            log_record = json_safe({
                "timestamp": now_iso,
                "session_id": session_id,
                "user_id": user_id or "anonymous",
                "turn_index": turn_index,
                "mode": mode,
                "executed_provider": executed_provider,
                "executed_model": executed_model,
                "fallback_reason": fallback_reason,
                # Scrubbed prompt only: pasted rows are never written to disk.
                "user_prompt": clean_user,
                "user_prompt_sha256": hashlib.sha256(
                    str(user_prompt or "").encode("utf-8", "replace")
                ).hexdigest()[:32],
                "assistant_answer": assistant_answer,
                "sql": sql,
                "result_summary": result_summary,
                "error": error,
                "thinking_steps": thinking_steps or [],
            })
            try:
                with log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(log_record, ensure_ascii=False) + "\n")
            except OSError:
                pass
            return log_path
