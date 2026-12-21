@echo off
REM Create a self-signed HTTPS certificate for the API, valid 825 days.
REM Needs Git for Windows (it ships openssl). Change the addresses if they change.
cd /d "%~dp0"

if not exist "certs" mkdir certs

set API_CERT_IP=192.168.22.106

openssl req -x509 -newkey rsa:2048 -nodes -days 825 ^
  -keyout certs\api.key -out certs\api.crt ^
  -subj "/CN=venix-api" ^
  -addext "subjectAltName=IP:127.0.0.1,IP:%API_CERT_IP%,DNS:localhost,DNS:venix-api"
if errorlevel 1 (
  echo Could not create the certificate. Run this file from Git Bash instead:
  echo   mkdir -p certs
  echo   openssl req -x509 -newkey rsa:2048 -nodes -days 825 -keyout certs/api.key -out certs/api.crt -subj "/CN=venix-api" -addext "subjectAltName=IP:127.0.0.1,IP:%API_CERT_IP%,DNS:localhost,DNS:venix-api"
  exit /b 1
)

echo Done. Copy certs\api.crt to each client computer and add it to Trusted Root.
