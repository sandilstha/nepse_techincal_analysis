@echo off
REM NRB "Banking and Financial Statistics, Monthly": bank-wise balance sheet, P&L and loans.
REM Driven by Windows Task Scheduler (task "NEPSE NRB Monthly Sync", every day 09:05; runs on the
REM next start-up if the PC was off). Each run reads one NRB list page and downloads a workbook
REM only when a new month has been published (about once a month), then cross-checks it
REM against funda.aurasrp.com.np. Then sync_nrb_rates reads the last 60 days of NRB's interest
REM rates (NEPSE Data -> NRB Data), about 2 minutes of small requests. Output is appended to
REM logs\nrb_monthly_sync.log. (Kalash Stock statements are paused: run "manage.py sync_kalash" by hand.)

setlocal
set "ROOT=%~dp0.."
cd /d "%ROOT%"
if not exist "logs" mkdir "logs"
set "PY=%ROOT%\venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "LOG=logs\nrb_monthly_sync.log"

echo. >> "%LOG%"
echo ================ %DATE% %TIME% : NRB monthly sync ================ >> "%LOG%"
"%PY%" manage.py sync_nrb_monthly >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
"%PY%" manage.py sync_nrb_rates >> "%LOG%" 2>&1
set "RC2=%ERRORLEVEL%"
REM each bank's own monthly interest spread (about 1 minute, only sites that allow scripts)
"%PY%" manage.py sync_bank_spreads >> "%LOG%" 2>&1
set "RC3=%ERRORLEVEL%"
echo exit codes: monthly=%RC% rates=%RC2% spreads=%RC3% >> "%LOG%"
if "%RC%"=="0" set "RC=%RC2%"
if "%RC%"=="0" set "RC=%RC3%"
endlocal & exit /b %RC%
