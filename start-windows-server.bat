@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
set "LOG=%~dp0windows-server-startup.log"

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] Embedded runtime is missing. Re-extract the complete ZIP.
  pause
  exit /b 1
)

set /p "GSA_PASSWORD=Enter a strong console password: "
if not defined GSA_PASSWORD (
  echo [ERROR] Password cannot be empty.
  pause
  exit /b 1
)

set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set GSA_LOCAL_FILE_ACCESS=0
>"%LOG%" echo ==== ID Check server startup %date% %time% ====
call ".venv\Scripts\python.exe" -c "import aiohttp,gmpy2,psutil,requests,websockets; print('Python runtime OK',gmpy2.version())" >>"%LOG%" 2>&1
if errorlevel 1 goto failed

echo ID Check Server is listening on 0.0.0.0:8777
echo Local test: http://127.0.0.1:8777
echo Remote URL: http://SERVER_PUBLIC_IP:8777
echo Keep this window open. Startup details: windows-server-startup.log
call ".venv\Scripts\python.exe" web.py --host 0.0.0.0 --port 8777 >>"%LOG%" 2>&1
if errorlevel 1 goto failed
exit /b 0

:failed
echo.
echo [ERROR] Server startup failed. Details:
type "%LOG%"
echo.
echo Send windows-server-startup.log for diagnosis.
pause
exit /b 1
