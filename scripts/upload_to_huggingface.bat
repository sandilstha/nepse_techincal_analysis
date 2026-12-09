@echo off
REM ============================================================================
REM  Manual: sync ONE trading day from the API, then upload only that day to Hugging Face.
REM  Double-click this file once all of today's data is available in the API.
REM
REM    upload_to_huggingface.bat                     sync today, upload today (normal use)
REM    upload_to_huggingface.bat 2026-12-07          sync and upload that day
REM    upload_to_huggingface.bat upload              upload the latest day in the database, no sync
REM    upload_to_huggingface.bat upload 2026-12-07   upload that day only, no sync
REM
REM  Step 1 runs market_close_sync for the day; it fetches only what is missing
REM  (data already in the database, such as the floorsheet, is skipped).
REM  Step 2 shows the newest date in each table so you can check before uploading.
REM  Step 3 uploads only that day's floorsheet / prices / indices. A dataset with no
REM  rows for the day yet is skipped, not uploaded.
REM  Everything is also appended to logs\manual_hf_upload.log.
REM ============================================================================
setlocal
set "ROOT=%~dp0.."
cd /d "%ROOT%"
if not exist "logs" mkdir "logs"
set "PY=%ROOT%\venv\Scripts\python.exe"
set "LOG=logs\manual_hf_upload.log"
set "PYTHONIOENCODING=utf-8"

echo. >> "%LOG%"
echo ================ %DATE% %TIME% : manual upload %* ================ >> "%LOG%"

set "DATEARG="
if /i "%~1"=="upload" (
    if not "%~2"=="" set "DATEARG=--date %~2"
    goto status
)
if not "%~1"=="" set "DATEARG=--date %~1"
echo.
echo [1/3] Syncing data from the API into the database ...
echo       (already complete data is skipped; this can take a few minutes)
"%PY%" manage.py market_close_sync --no-hf-push %DATEARG% >> "%LOG%" 2>&1
if errorlevel 1 (
    echo       Sync reported a problem - see %LOG%. Continuing with what is in the database.
) else (
    echo       Done.
)

:status
echo.
echo [2/3] Newest data in the database:
"%PY%" scripts\hf_upload_all.py --status 2>> "%LOG%"

echo.
echo [3/3] Uploading this day's data to Hugging Face (Floorsheet, Price, Index) ...
"%PY%" scripts\hf_upload_date.py %DATEARG% > "%TEMP%\hf_upload_last.txt" 2>&1
set "RC=%ERRORLEVEL%"
type "%TEMP%\hf_upload_last.txt"
type "%TEMP%\hf_upload_last.txt" >> "%LOG%"

echo.
if "%RC%"=="0" (
    echo All uploads finished.
) else (
    echo Some uploads FAILED - see the lines marked FAIL above and %LOG%.
)
echo.
pause
endlocal
