@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Install project dependencies first. See README.md.
  exit /b 1
)
".venv\Scripts\python.exe" -m uvicorn qa_app.main:app --host 127.0.0.1 --port 8765
