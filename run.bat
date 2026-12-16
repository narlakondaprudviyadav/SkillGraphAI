@echo off
cd /d "%~dp0"
set "PYTHON_EXE=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"
if not exist .venv\Scripts\python.exe "%PYTHON_EXE%" -m venv .venv
if errorlevel 1 goto failed
if not exist .env (
  echo PostgreSQL is required. Copy .env.example to .env and set your local database password first.
  pause
  exit /b 1
)
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto failed
.venv\Scripts\python.exe app.py
pause
exit /b %errorlevel%
:failed
echo Setup failed. Review Python and dependency installation, then retry.
pause
exit /b 1
