@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
set "LOG=%~dp0windows-server-startup.log"
set "ACCOUNT_FILE="
set "ACCOUNT_INPUT="

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] Embedded runtime is missing. Re-extract the complete ZIP.
  pause
  exit /b 1
)

rem Optional compatibility: a .txt may still be dragged onto this BAT icon.
if "%~1"=="" goto password_prompt
if not exist "%~f1" goto invalid_dropped_file
if /I not "%~x1"==".txt" goto invalid_dropped_type
set "ACCOUNT_FILE=%~f1"

:password_prompt
set /p "GSA_PASSWORD=Enter a strong console password: "
if not defined GSA_PASSWORD (
  echo [ERROR] Password cannot be empty.
  pause
  exit /b 1
)

rem When opened normally, type a path or drag the .txt into this CMD window.
if defined ACCOUNT_FILE goto account_ready
set /p "ACCOUNT_INPUT=Account .txt path (drag here, then Enter; blank = choose in browser): "
if not defined ACCOUNT_INPUT goto account_ready
set "ACCOUNT_INPUT=%ACCOUNT_INPUT:"=%"
for %%I in ("%ACCOUNT_INPUT%") do set "ACCOUNT_FILE=%%~fI"
if not exist "%ACCOUNT_FILE%" goto invalid_entered_file
for %%I in ("%ACCOUNT_FILE%") do if /I not "%%~xI"==".txt" goto invalid_entered_type

:account_ready
set GSA_SPD_CLASSIFY=1
set GSA_SPD_DEBUG_VERIFY=0
set "GSA_SPD_CAPTURE_DIR="
set "GSA_SPD_SAVE_SENSITIVE="
set "GSA_FULL_CAPTURE_DIR="
set "GSA_WEB_CAPTURE_DIR="
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
rem Remote browsers still cannot submit arbitrary server paths.
set GSA_LOCAL_FILE_ACCESS=0
>"%LOG%" echo ==== ID Check public startup %date% %time% ====
call ".venv\Scripts\python.exe" -c "import aiohttp,gmpy2,psutil,requests,websockets,cryptography,cffi; print('Python runtime OK',gmpy2.version())" >>"%LOG%" 2>&1
if errorlevel 1 goto failed

echo ID Check Server is listening on 0.0.0.0:8777
echo Local test: http://127.0.0.1:8777
echo Remote URL: http://SERVER_PUBLIC_IP:8777
if defined ACCOUNT_FILE echo Direct local account file: "%ACCOUNT_FILE%"
if not defined ACCOUNT_FILE echo Account file: none selected; choose or upload in browser.
echo Keep this window open. Startup details: windows-server-startup.log
if defined ACCOUNT_FILE goto launch_with_file

call ".venv\Scripts\python.exe" web.py --host 0.0.0.0 --port 8777 --browser-select >>"%LOG%" 2>&1
if errorlevel 1 goto failed
exit /b 0

:launch_with_file
echo Selected account file will be read on demand after Start; no startup pre-count.
call ".venv\Scripts\python.exe" web.py --host 0.0.0.0 --port 8777 --accounts "%ACCOUNT_FILE%" >>"%LOG%" 2>&1
if errorlevel 1 goto failed
exit /b 0

:invalid_dropped_file
echo [ERROR] Dropped account file does not exist: "%~f1"
pause
exit /b 2

:invalid_dropped_type
echo [ERROR] Drag a .txt account file onto start-windows-server.bat.
pause
exit /b 2

:invalid_entered_file
echo [ERROR] Account file does not exist: "%ACCOUNT_FILE%"
pause
exit /b 2

:invalid_entered_type
echo [ERROR] Account path must end with .txt: "%ACCOUNT_FILE%"
pause
exit /b 2

:failed
echo.
echo [ERROR] Startup failed. Details:
type "%LOG%"
echo.
echo Send windows-server-startup.log for diagnosis.
pause
exit /b 1
