@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
 echo [ERROR] Missing bundled runtime. Extract the COMPLETE ZIP first.
 pause
 exit /b 1
)
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
".venv\Scripts\python.exe" verification\verify_release.py
set "RC=%ERRORLEVEL%"
pause
exit /b %RC%
