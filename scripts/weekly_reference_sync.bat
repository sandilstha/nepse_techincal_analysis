@echo off
REM Weekly reference-data sync, driven by Windows Task Scheduler (Monday 10:00, before the session).
REM   1. sync_company_details : NEPSE code, trading flag, listing date (+ any new companies)
REM   2. sync_lockins         : promoter / MF lock-in periods (checklist "No lock-in")
REM   3. sync_power_grid      : transmission lines + substations for the hydro map (OpenStreetMap)
REM   4. sync_doed --years 2  : DoED monthly energy + royalty (Hydropower desk; DoED posts ~3 months late)
REM   5. detect_hydro_disruptions : record months down 40%+ vs last year, with revenue lost
REM Both read public Hathway Stock analytics pages (one request each). The hydro analyst sheet
REM syncs daily on its own task (scripts\hydro_research_sync.bat). Kept out of the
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
"%PY%" manage.py sync_power_grid >> "%LOG%" 2>&1
set "RC3=%ERRORLEVEL%"
"%PY%" manage.py sync_doed --years 2 >> "%LOG%" 2>&1
set "RC4=%ERRORLEVEL%"
"%PY%" manage.py detect_hydro_disruptions >> "%LOG%" 2>&1
set "RC5=%ERRORLEVEL%"
echo exit codes: company_details=%RC1% lockins=%RC2% power_grid=%RC3% doed=%RC4% disruptions=%RC5% >> "%LOG%"
endlocal & if not "%RC1%%RC2%%RC3%%RC4%%RC5%"=="00000" exit /b 1
