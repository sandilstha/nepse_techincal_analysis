@echo off
REM NEPSE-API server + live floorsheet collector (http://127.0.0.1:7000).
REM The collector polls NEPSE only 10:45-15:40 Nepal time (after the close only to fill in the broker
REM numbers), rate-limited; the Django task
REM "NEPSE Live Floorsheet" copies its trades (with brokers) into live_floorsheet_trades.
REM Output: NEPSE-API\logs\server.log
setlocal
cd /d "%~dp0"
if not exist "logs" mkdir "logs"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
  python -m venv .venv
  "%~dp0.venv\Scripts\python.exe" -m pip install -q -r requirements.txt
)
"%PY%" -m uvicorn main:app --host 127.0.0.1 --port 7000 >> "logs\server.log" 2>&1
endlocal
