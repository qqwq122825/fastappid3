@echo off
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
  call ".venv\Scripts\python.exe" -c "import aiohttp,gmpy2,psutil,requests,websockets; print('Embedded Windows runtime ready:', gmpy2.version())"
  if errorlevel 1 (
    echo [ERROR] The embedded runtime is incomplete. Re-extract the full Release ZIP.
    pause
    exit /b 1
  )
  echo Setup complete. Run start-windows.bat.
  exit /b 0
)

where py >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Runtime not found. Download the complete Release ZIP, or install Python 3.15 x64.
  exit /b 1
)

py -3.15 -c "import struct,sys; assert struct.calcsize('P')*8==64, 'Python must be x64'; print(sys.version)"
if errorlevel 1 exit /b 1

if not exist ".venv\Scripts\python.exe" py -3.15 -m venv .venv
if errorlevel 1 exit /b 1

call ".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 exit /b 1
call ".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 exit /b 1

call ".venv\Scripts\python.exe" -c "import aiohttp,gmpy2,psutil,requests,websockets; print('Windows runtime ready:', gmpy2.version())"
if errorlevel 1 exit /b 1

echo.
echo Setup complete. Run start-windows.bat.
exit /b 0
