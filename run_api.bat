@echo off
REM Hosted API mode: API key only, no uploads, no /docs page.
REM Credentials are in logs\API_CREDENTIALS.txt (not in git).
cd /d "%~dp0"

set API_MODE=1
set API_RATE_LIMIT=60
set API_RETRY_MAX=1
set API_RETRY_LIMIT=30
set API_EXPLAIN_VALIDATE=1
REM Optional: comma-separated client addresses. Remove this line to accept any address.
set API_ALLOWED_IPS=127.0.0.1,::1,192.168.22.106

REM 127.0.0.1 = this computer only. Use --host 0.0.0.0 for the office network.
python -m uvicorn app:app --host 127.0.0.1 --port 8081
