@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] Runtime missing. Run setup-windows.bat first.
  pause
  exit /b 1
)
if "%~1"=="" (
  echo Usage: drag a TXT file onto this BAT, or run:
  echo   run-t6-byte.bat D:\data\accounts.txt [output-directory]
  pause
  exit /b 2
)
set "SOURCE=%~f1"
if "%~2"=="" (
  set "OUTPUT=%~dp1%~n1-t6-results"
) else (
  set "OUTPUT=%~f2"
)
echo Source: %SOURCE%
echo Output: %OUTPUT%
call ".venv\Scripts\python.exe" tools\t6_byte_acceptance.py "%SOURCE%" --output "%OUTPUT%" --processes 8 --concurrency 2000
if errorlevel 1 goto failed
echo T6 offline acceptance passed. See %OUTPUT%\t6-report.json
pause
exit /b 0
:failed
echo [ERROR] T6 acceptance failed. Check shard reports in %OUTPUT%.
pause
exit /b 1
