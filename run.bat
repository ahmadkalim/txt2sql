@echo off
cd /d "%~dp0"
python -m pip install -q -r requirements.txt
start "" /b cmd /c "timeout /t 2 /nobreak >nul && start http://localhost:8000"
python -m uvicorn app:app --host 0.0.0.0 --port 8000
