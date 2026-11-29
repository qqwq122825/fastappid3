@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] Embedded runtime is missing. Re-extract the complete ZIP.
  pause
  exit /b 1
)

set "INPUT=%~1"
if not defined INPUT set /p "INPUT=Drag a small account TXT here, or enter its full path: "
set "INPUT=%INPUT:"=%"
if not exist "%INPUT%" (
  echo [ERROR] Input file not found: %INPUT%
  pause
  exit /b 1
)

echo Generating a real 10 GiB account file. Keep this window open.
call ".venv\Scripts\python.exe" tools\generate_large_accounts.py "%INPUT%" --size-gib 10
if errorlevel 1 (
  echo Generation failed. If the destination already exists, delete or rename it first.
  pause
  exit /b 1
)
echo Generation complete.
pause
