@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
 echo [ERROR] Missing bundled runtime. Extract the COMPLETE ZIP into a new folder.
 pause
 exit /b 1
)
".venv\Scripts\python.exe" verification\verify_release.py
if errorlevel 1 (
 echo [ERROR] Self-test failed. Re-extract the complete package.
 pause
 exit /b 1
)
echo Offline setup complete. Run start-windows.bat.
pause
exit /b 0
