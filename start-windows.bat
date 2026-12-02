@echo off
setlocal
cd /d "%~dp0"
set "LOG=%~dp0windows-startup.log"

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] Runtime missing. Re-extract the complete package or run setup-windows.bat.
  pause
  exit /b 1
)

set GSA_SPD_CLASSIFY=1
set GSA_SPD_DEBUG_VERIFY=0
set "GSA_SPD_CAPTURE_DIR="
set "GSA_SPD_SAVE_SENSITIVE="
set "GSA_FULL_CAPTURE_DIR="
set "GSA_WEB_CAPTURE_DIR="
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set GSA_LOCAL_FILE_ACCESS=1
>"%LOG%" echo ==== ID Check local startup %date% %time% ====
call ".venv\Scripts\python.exe" -c "import aiohttp,gmpy2,psutil,requests,websockets,cryptography,cffi; print('Python runtime OK',gmpy2.version())" >>"%LOG%" 2>&1
if errorlevel 1 goto failed

echo ID Check Console: http://127.0.0.1:8777
echo Keep this window open. Startup details: windows-startup.log
call ".venv\Scripts\python.exe" web.py --host 127.0.0.1 --port 8777 >>"%LOG%" 2>&1
if errorlevel 1 goto failed
exit /b 0

:failed
echo.
echo [ERROR] Startup failed. Details:
type "%LOG%"
echo.
echo Send windows-startup.log for diagnosis.
pause
exit /b 1
