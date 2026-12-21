@echo off
REM Test the Venix SQL API from this laptop. Run it in a normal command window.
REM First put the key after "set KEY=" on the next line, with no spaces around "=".
set KEY=
REM ---------------------------------------------------------------

if "%KEY%"=="" (
  echo Set KEY first: open this file in Notepad and type the key after "set KEY=".
  pause
  exit /b 1
)

echo.
echo [1/3] Health. No key needed. Expect HTTP 200.
curl.exe -sS -o NUL -w "      HTTP %%{http_code}\n" -k https://192.168.22.106:8443/api/health

echo.
echo [2/3] Ask with NO key. Expect HTTP 401.
curl.exe -sS -o NUL -w "      HTTP %%{http_code}\n" -k -X POST ^
  https://192.168.22.106:8443/api/v1/ask ^
  -H "Content-Type: application/json" ^
  -d "{\"prompt\":\"top 5 branches by net sales last month\"}"

echo.
echo [3/3] Ask WITH the key. Expect answer_type "sql". Takes 8 to 35 seconds.
curl.exe -sS -k -X POST https://192.168.22.106:8443/api/v1/ask ^
  -H "Content-Type: application/json" -H "X-API-Key: %KEY%" ^
  -d "{\"prompt\":\"top 5 branches by net sales last month\"}"
echo.

echo.
echo Done. Send this window's text to Ahmad.
echo The -k flag skips the certificate check. To remove it, import api.crt:
echo   certutil -addstore -f Root api.crt    (in an admin window)
pause
