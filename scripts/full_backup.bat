@echo off
REM One-click full backup: both databases + project code -> D:\nepse_backup\nepse_full_backup_<date>.zip
REM Optional: full_backup.bat E:\other_folder
setlocal
cd /d "%~dp0.."
set "PY=venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
if "%~1"=="" (
  "%PY%" scripts\full_backup.py
) else (
  "%PY%" scripts\full_backup.py --out "%~1"
)
echo.
pause
