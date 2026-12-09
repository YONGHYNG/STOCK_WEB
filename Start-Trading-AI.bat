@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=%~dp0.venv\Scripts\python.exe"
set "APP_URL=http://127.0.0.1:8010"

if not exist "%PYTHON%" (
  echo [ERROR] Project virtual environment was not found.
  echo Expected: %PYTHON%
  pause
  exit /b 1
)

powershell -NoProfile -Command "try { $r=Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8010/terminal.css' -TimeoutSec 2; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; exit 1"
if errorlevel 1 (
  powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 8010 -State Listen -ErrorAction SilentlyContinue) { exit 1 }"
  if errorlevel 1 (
    echo [ERROR] Port 8010 already has a server without the new terminal assets.
    echo Close the previous dashboard server window and run this launcher again.
    pause
    exit /b 1
  )
  echo [INFO] Starting Bitget quant dashboard and paper trading...
  start "Bitget Quant Dashboard" /min "%PYTHON%" -m backend.quant.dashboard --paper --collect
  powershell -NoProfile -Command "1..40 | ForEach-Object { try { $r=Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8010/terminal.css' -TimeoutSec 1; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; Start-Sleep -Milliseconds 500 }; exit 1"
  if errorlevel 1 (
    echo [ERROR] Quant server did not start on port 8010.
    pause
    exit /b 1
  )
) else (
  echo [INFO] Quant dashboard is already running.
)

start "" "%APP_URL%"
exit /b 0
