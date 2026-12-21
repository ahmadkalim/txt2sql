@echo off
REM One-click host log viewer: who asked what, the SQL and chat they got, and the results.
REM Refreshes every 5 seconds. Press Ctrl+C to stop.
cd /d "%~dp0"
title Venix API logs

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 check_api_logs.py 25 --watch
) else (
  python check_api_logs.py 25 --watch
)
echo.
pause
