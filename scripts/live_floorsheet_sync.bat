@echo off
REM Live floorsheet capture, driven by Windows Task Scheduler (task "NEPSE Live Floorsheet",
REM every minute 10:45-15:40, Monday-Friday; after the close it copies the broker numbers). One poll of the office live-floorsheet feed
REM (LIVE_FLOORSHEET_URL, default http://192.168.1.29:5173/api/live-floorsheet/); new trades
REM go to the live_floorsheet_trades table. Outside market hours it exits immediately.
REM Output is appended to logs\live_floorsheet.log.

setlocal
set "ROOT=%~dp0.."
cd /d "%ROOT%"
if not exist "logs" mkdir "logs"
set "PY=%ROOT%\venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "LOG=logs\live_floorsheet.log"

for /f "tokens=*" %%t in ('time /t') do set "NOW=%%t"
"%PY%" manage.py sync_live_floorsheet >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" echo %DATE% %NOW% poll failed, exit %RC% >> "%LOG%"
endlocal & exit /b %RC%
