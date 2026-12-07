@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo Creating a local Python environment...
  call :create_env
  if errorlevel 1 (
    echo Could not create .venv. Install Python 3.13 and run start.cmd again.
    exit /b 1
  )
)
"%PY%" -c "import sys; sys.exit(sys.prefix == sys.base_prefix)" >nul 2>&1
if errorlevel 1 (
  echo Cannot use .venv. Create a new environment on this PC. See README.md.
  exit /b 1
)
"%PY%" -c "import uvicorn, fastapi, pydantic, playwright.sync_api, httpx; from cryptography.hazmat.primitives.ciphers.aead import AESGCM" >nul 2>&1
if errorlevel 1 (
  echo Installing project dependencies into .venv...
  "%PY%" -m pip install -r requirements.txt
  if errorlevel 1 (
    echo Installation failed. Check the pip error above and see README.md.
    exit /b 1
  )
)
"%PY%" -m uvicorn qa_app.main:app --host 127.0.0.1 --port 8765
exit /b %errorlevel%

:create_env
for %%V in (3.13 3.12) do (
  py -%%V -c "import sys" >nul 2>&1
  if not errorlevel 1 (
    py -%%V -m venv .venv
    exit /b
  )
)
python -m venv .venv
exit /b
