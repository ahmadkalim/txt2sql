"""One-click host log viewer: who asked what, what SQL and chat they got, and what happened.

Usage, from the sql_console_v2 folder:

    python check_api_logs.py              show the 20 newest requests once
    python check_api_logs.py 50           show the 50 newest requests once
    python check_api_logs.py --watch      refresh every 5 seconds (host_logs.bat)

The database is opened read-only, so this cannot change live data. It prints the
question text, the SQL and the chat reply (the API stores no row values), the
client name and address, the answer type, timing and execution results.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import api_store  # noqa: E402
import auth  # noqa: E402

API_DB = api_store.db_path()
AUTH_DB = auth._db_path()
LINE = "-" * 78


def _open(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    return con


def _one(value: object) -> str:
    return "" if value is None else " ".join(str(value).split())


def _short(text: str, limit: int) -> str:
    text = _one(text)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _indent_block(label: str, text: str, indent: int = 4) -> None:
    text = (text or "").strip()
    if not text:
        return
    pad = " " * indent
    lines = text.splitlines()
    print(f"{pad}{label}: {lines[0]}")
    for line in lines[1:]:
        print(f"{pad}{' ' * (len(label) + 2)}{line}")


def _render(limit: int) -> None:
    print("\n" + "=" * 78)
    print("  VENIX API LOGS   " + time.strftime("%Y-%m-%d %H:%M:%S"))
    print("=" * 78)

    con = _open(API_DB)
    if not con:
        print("  No api_state.db yet: no request has reached this folder.")
        _render_security(limit)
        return

    cols = {r[1] for r in con.execute("PRAGMA table_info(api_requests)")}
    chat_col = "chat_text" if "chat_text" in cols else "NULL AS chat_text"

    totals = con.execute(
        "SELECT answer_type, COUNT(*) AS n FROM api_requests GROUP BY answer_type"
    ).fetchall()
    counts = {str(r["answer_type"] or ""): int(r["n"]) for r in totals}
    total = sum(counts.values())
    print(
        f"  Requests: {total}   SQL: {counts.get('sql', 0)}   "
        f"chat: {counts.get('chat', 0)}   error: {counts.get('error', 0)}   "
        f"blocked: {counts.get('blocked', 0)}"
    )

    # Per-client summary.
    print("\n--- Users (by client name) " + "-" * 50)
    users = con.execute(
        "SELECT client, COALESCE(ip, '') AS ip, COUNT(*) AS n, "
        "SUM(CASE WHEN answer_type = 'sql' THEN 1 ELSE 0 END) AS sqls, "
        "SUM(CASE WHEN answer_type = 'error' THEN 1 ELSE 0 END) AS errs, "
        "MAX(ts) AS last_ts "
        "FROM api_requests GROUP BY client, COALESCE(ip, '') ORDER BY n DESC"
    ).fetchall()
    if not users:
        print("  (no requests yet)")
    for u in users:
        print(
            f"  {_one(u['client']):<16} {_one(u['ip']):<16} "
            f"total {u['n']:>4}  sql {u['sqls']:>4}  error {u['errs']:>3}  "
            f"last {_one(u['last_ts'])}"
        )

    # Latest requests with question, SQL, chat, execution outcome.
    print(f"\n--- Latest {limit} requests (newest first) " + "-" * 36)
    rows = con.execute(
        "SELECT request_id, ts, client, COALESCE(ip, '') AS ip, prompt, answer_type, "
        f"COALESCE(sql_text, '') AS sql_text, {chat_col}, model, latency_ms, "
        "COALESCE(error_code, '') AS error_code "
        "FROM api_requests ORDER BY rowid DESC LIMIT ?",
        (limit,),
    ).fetchall()
    if not rows:
        print("  (no requests yet)")
    for i, r in enumerate(rows, 1):
        kind = str(r["answer_type"] or "").upper()
        model = _one(r["model"])
        meta = [f"{_one(r['ts'])}", f"user={_one(r['client'])}", f"ip={_one(r['ip'])}"]
        print(f"\n  [{i}] {kind or '?'}  " + "  ".join(meta))
        print(f"      request_id : {r['request_id']}   ({r['latency_ms']} ms"
              + (f", {model}" if model else "") + ")")
        print(f"      question   : {_short(r['prompt'], 300) or '(not stored)'}")
        if r["error_code"]:
            print(f"      error_code : {r['error_code']}")
        _indent_block("SQL", r["sql_text"], indent=6)
        _indent_block("chat", r["chat_text"] or "", indent=6)
        execs = con.execute(
            "SELECT ts, status, row_count, error_number, error_message, retried "
            "FROM api_executions WHERE request_id = ? ORDER BY id DESC",
            (r["request_id"],),
        ).fetchall()
        for e in execs:
            line = f"{_one(e['ts'])}  {_one(e['status']).upper()}"
            if e["row_count"] is not None:
                line += f"  rows={e['row_count']}"
            if e["error_number"]:
                line += f"  error #{e['error_number']}"
            if e["error_message"]:
                line += f"  {_short(e['error_message'], 160)}"
            if e["retried"]:
                line += "  -> repair requested"
            print(f"      run result : {line}")
    con.close()

    _render_security(limit)
    print(f"\n  Raw files: {API_DB}  |  {api_store.jsonl_path()}")
    print("  A 401 answer makes no request row. A blocked address shows below as api_ip_blocked.\n")


def _render_security(limit: int) -> None:
    con = _open(AUTH_DB)
    if not con:
        return
    print("\n--- Latest security events (sign-ins, blocked addresses, key use) " + "-" * 12)
    try:
        rows = con.execute(
            "SELECT timestamp, event_type, actor_username, ip_address, ok, detail "
            "FROM security_audit ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    if not rows:
        print("  (none)")
    for r in rows:
        mark = "ok" if r["ok"] else "FAIL"
        print(
            f"  {_one(r['timestamp']):<20} {mark:<4} {_one(r['event_type']):<18} "
            f"{_one(r['actor_username']):<12} {_one(r['ip_address']):<15} "
            f"{_short(r['detail'], 60)}"
        )
    con.close()


def main() -> int:
    args = sys.argv[1:]
    watch = any(a in ("--watch", "-w") for a in args)
    nums = [a for a in args if a.isdigit()]
    limit = max(1, min(int(nums[0]), 200)) if nums else 20
    if not watch:
        _render(limit)
        return 0
    interval = 5
    try:
        while True:
            os.system("cls" if os.name == "nt" else "clear")
            _render(limit)
            print(f"  Live view. Refreshes every {interval} s. Press Ctrl+C to stop.")
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
