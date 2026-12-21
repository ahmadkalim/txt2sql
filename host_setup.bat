@echo off
REM One-click host setup: certificate, API key per colleague, client folders,
REM firewall rule, allowed client list, then start the server.
cd /d "%~dp0"
title Venix API host setup

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 setup_host.py
) else (
  python setup_host.py
)
echo.
pause
