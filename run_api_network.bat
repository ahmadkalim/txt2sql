@echo off
REM Network profile for the hosted API. HTTPS only, API key only, client allow-list required.
REM Set API_ALLOWED_IPS to the client computers, in this file or before you run it.
REM Example: set API_ALLOWED_IPS=192.168.22.50,192.168.22.77
cd /d "%~dp0"

set API_MODE=1
set API_RATE_LIMIT=30
set API_RETRY_MAX=1
set API_RETRY_LIMIT=30
set API_EXPLAIN_VALIDATE=1

REM Model work queue for many clients: slots that work at the same time, and how many
REM may wait in line (the rest get HTTP 503 "busy").
set API_MAX_CONCURRENT=2
set API_QUEUE_MAX=10

REM Leave empty unless a reverse proxy on this computer sends the requests.
set API_TRUSTED_PROXIES=

if "%API_ALLOWED_IPS%"=="" (
  echo Refused to start: set API_ALLOWED_IPS to the client addresses first.
  echo Example: set API_ALLOWED_IPS=192.168.22.50
  exit /b 1
)
if "%API_BIND_HOST%"=="" set API_BIND_HOST=192.168.22.106

if not exist "certs\api.crt" (
  echo Refused to start: certs\api.crt is missing. Run make_cert.bat first.
  exit /b 1
)
if not exist "certs\api.key" (
  echo Refused to start: certs\api.key is missing. Run make_cert.bat first.
  exit /b 1
)

echo Listen on https://%API_BIND_HOST%:8443  clients: %API_ALLOWED_IPS%
python -m uvicorn app:app --host %API_BIND_HOST% --port 8443 --ssl-keyfile certs\api.key --ssl-certfile certs\api.crt
