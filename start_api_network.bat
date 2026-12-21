@echo off
REM Start the network API for the allowed colleague PCs.
REM The allowed IP list comes from allowed_ips.txt (written by host_setup.bat).
REM Keep this window open while colleagues use the API. Close it to stop the server.
cd /d "%~dp0"

if not exist "allowed_ips.txt" (
  echo allowed_ips.txt is missing. Run host_setup.bat first.
  echo.
  pause
  exit /b 1
)

set API_ALLOWED_IPS=
set /p API_ALLOWED_IPS=<allowed_ips.txt
if "%API_ALLOWED_IPS%"=="" (
  echo allowed_ips.txt is empty. Run host_setup.bat first.
  echo.
  pause
  exit /b 1
)

call run_api_network.bat
echo.
echo The API server stopped. Press any key to close this window.
pause >nul
