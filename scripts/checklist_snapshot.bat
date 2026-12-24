@echo off
REM Daily Checklist snapshot, driven by Windows Task Scheduler (16:20, after the 16:00 verify sync).
REM Saves the session's Selected / Top 5 picks for the track record, even if nobody opens the tab.
REM Output is appended to logs\checklist_snapshot.log.

setlocal
set "ROOT=%~dp0.."
cd /d "%ROOT%"
if not exist "logs" mkdir "logs"
set "PY=%ROOT%\venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "PYTHONIOENCODING=utf-8"

echo. >> "logs\checklist_snapshot.log"
echo ================ %DATE% %TIME% : checklist snapshot ================ >> "logs\checklist_snapshot.log"
"%PY%" manage.py checklist_snapshot >> "logs\checklist_snapshot.log" 2>&1
endlocal
