@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo Bundled Python was not found: %PY%
  pause
  exit /b 2
)
set "SOURCE=%~1"
if not defined SOURCE (
  set /p "SOURCE=Drag or enter the original account TXT path: "
)
set "DATABASE=%~2"
if not defined DATABASE (
  set /p "DATABASE=Drag or enter the V7 SQLite file or data folder: "
)
for %%I in ("%SOURCE%") do set "SOURCE=%%~fI"
for %%I in ("%DATABASE%") do set "DATABASE=%%~fI"
echo.
echo [1/3] Reading V7 completed count...
"%PY%" "tools\prepare_v7_remaining.py" "%SOURCE%" "%DATABASE%" --allow-source-mismatch --prefer-live-count --prefer-source-index
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo Failed with exit code %RC%.
pause
exit /b %RC%
