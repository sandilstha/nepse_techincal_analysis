@echo off
REM Upload the latest data to all Hugging Face datasets (safety net after the market-close sync).
REM Driven by Windows Task Scheduler (task "NEPSE HF Upload 1700", Mon-Fri 17:00).
REM   %* = extra args, e.g.  --only indices prices
REM Output is appended to logs\hf_upload.log.

setlocal
set "ROOT=%~dp0.."
cd /d "%ROOT%"
if not exist "logs" mkdir "logs"

echo. >> "logs\hf_upload.log"
"%ROOT%\venv\Scripts\python.exe" scripts\hf_upload_all.py %* >> "logs\hf_upload.log" 2>&1
endlocal
