"""Create one API key per client application and append it to logs/API_CREDENTIALS.txt.

Usage (from the sql_console_v2 folder):

    python new_api_key.py venix.admin dashboard
    python new_api_key.py venix.admin reporting

The full key is written to the credentials file only, never to the screen, so it does
not enter chat history or logs.
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import auth

BASE_DIR = Path(__file__).resolve().parent
CRED_FILE = BASE_DIR / "logs" / "API_CREDENTIALS.txt"


def main() -> int:
    if len(sys.argv) < 3:
        print("Usage: python new_api_key.py <username> <application name>")
        return 2
    username, app_name = sys.argv[1].strip(), sys.argv[2].strip()
    user = next((u for u in auth.list_users() if u["username"] == username), None)
    if not user:
        print(f"No user named {username!r}.")
        return 1
    if not user["is_active"]:
        print(f"User {username!r} is inactive.")
        return 1

    key = auth.create_api_key(user["id"], name=app_name)
    CRED_FILE.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().isoformat(timespec="seconds")
    with CRED_FILE.open("a", encoding="utf-8") as fh:
        fh.write(
            f"\n[{stamp}] API key for {username} / {app_name}\n"
            f"   API key : {key['api_key']}\n"
            f"   prefix  : {key['prefix']}\n"
            f"   key id  : {key['id']}\n"
        )
    print(f"Created key {key['prefix']} for {username} / {app_name}.")
    print(f"Full key written to {CRED_FILE}. Give it to the client app owner only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
