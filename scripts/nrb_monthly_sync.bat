@echo off
REM NRB "Banking and Financial Statistics, Monthly": bank-wise balance sheet, P&L and loans.
REM Driven by Windows Task Scheduler (task "NEPSE NRB Monthly Sync", every day 09:05; runs on the
REM next start-up if the PC was off). Each run reads one NRB list page and downloads a workbook
REM only when a new month has been published (about once a month), then cross-checks it
REM against funda.aurasrp.com.np. Output is appended to logs\nrb_monthly_sync.log.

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
echo exit code: %RC% >> "%LOG%"
endlocal & exit /b %RC%
