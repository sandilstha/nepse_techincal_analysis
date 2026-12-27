@echo off
REM Post-close data sync, driven by Windows Task Scheduler.
REM   %1 = extra args passed to the command (e.g. --verify)
REM Registered by scripts\register_sync_tasks.ps1 as three daily tasks:
REM   15:15 (full sync)  15:30 (--verify)  16:00 (--verify)
REM Output is appended to logs\market_close_sync.log so a failed night can be
REM read back the next morning. Then sync_market_depth and sync_listed_shares (weekly refresh, see below).

setlocal
set "ROOT=%~dp0.."
cd /d "%ROOT%"
if not exist "logs" mkdir "logs"

echo. >> "logs\market_close_sync.log"
echo ================ %DATE% %TIME% : market_close_sync %* ================ >> "logs\market_close_sync.log"
"%ROOT%\venv\Scripts\python.exe" manage.py market_close_sync %* >> "logs\market_close_sync.log" 2>&1
set "RC=%ERRORLEVEL%"
REM Listed share counts for our own index contributors (NEPSE-API, running 10:40-18:40).
REM Only counts older than 7 days are refetched, so this is ~15 minutes once a week
REM and a single quick request on the other runs.
REM Market depth (top-5 order book) from the feed host. Not part of market_close_sync,
REM so it was only ever loaded by hand and most days were missed. Rows already stored
REM are skipped; the last 3 days are re-read so one missed run heals itself.
"%ROOT%\venv\Scripts\python.exe" manage.py sync_market_depth --days 3 >> "logs\market_close_sync.log" 2>&1
"%ROOT%\venv\Scripts\python.exe" manage.py sync_listed_shares >> "logs\market_close_sync.log" 2>&1
endlocal & exit /b %RC%
