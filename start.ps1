Set-Location $PSScriptRoot
$python = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe'
if (-not (Test-Path $python)) { $python = (Get-Command python -ErrorAction Stop).Source }
if (-not (Test-Path '.venv\Scripts\python.exe')) { & $python -m venv .venv }
if ($LASTEXITCODE -ne 0) { throw 'Python virtual environment setup failed.' }
if (-not (Test-Path '.env')) { throw 'PostgreSQL is required. Copy .env.example to .env and set your local database password first.' }
& '.\.venv\Scripts\python.exe' -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
& '.\.venv\Scripts\python.exe' app.py
