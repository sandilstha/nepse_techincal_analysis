@echo off
REM Weekly reference-data sync, driven by Windows Task Scheduler (Monday 10:00, before the session).
REM   1. sync_company_details : NEPSE code, trading flag, listing date (+ any new companies)
REM   2. sync_lockins         : promoter / MF lock-in periods (checklist "No lock-in")
REM Both read public Hathway Stock analytics pages (one request each). Kept out of the
REM daily market_close_sync so a slow or changed website can never block price/floorsheet data.
REM Output is appended to logs\weekly_reference_sync.log. Run by hand any time: double-click.

setlocal
set "ROOT=%~dp0.."
cd /d "%ROOT%"
if not exist "logs" mkdir "logs"
set "PY=%ROOT%\venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "LOG=logs\weekly_reference_sync.log"

echo. >> "%LOG%"
echo ================ %DATE% %TIME% : weekly reference sync ================ >> "%LOG%"
"%PY%" manage.py sync_company_details >> "%LOG%" 2>&1
set "RC1=%ERRORLEVEL%"
"%PY%" manage.py sync_lockins >> "%LOG%" 2>&1
set "RC2=%ERRORLEVEL%"
echo exit codes: company_details=%RC1% lockins=%RC2% >> "%LOG%"
endlocal & if not "%RC1%%RC2%"=="00" exit /b 1
