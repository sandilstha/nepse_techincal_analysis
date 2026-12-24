@echo off
REM Daily Hydropower-desk data: (1) the analyst Google Sheet (Analyst research view) and
REM (2) the NEA homepage "Energy Details" panel (yesterday's generation / import / export / demand).
REM Driven by Windows Task Scheduler (task "NEPSE Hydro Research Sync", every day 09:00;
REM runs on the next start-up if the PC was off). One small request each.
REM Output is appended to logs\hydro_research_sync.log. Run by hand any time: double-click.

setlocal
set "ROOT=%~dp0.."
cd /d "%ROOT%"
if not exist "logs" mkdir "logs"
set "PY=%ROOT%\venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "LOG=logs\hydro_research_sync.log"

echo. >> "%LOG%"
echo ================ %DATE% %TIME% : hydro research sync ================ >> "%LOG%"
"%PY%" manage.py sync_hydro_research >> "%LOG%" 2>&1
set "RC1=%ERRORLEVEL%"
"%PY%" manage.py sync_nea_energy >> "%LOG%" 2>&1
set "RC2=%ERRORLEVEL%"
echo exit codes: hydro_research=%RC1% nea_energy=%RC2% >> "%LOG%"
endlocal & if not "%RC1%%RC2%"=="00" exit /b 1
