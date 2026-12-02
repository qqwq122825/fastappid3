@echo off
setlocal
cd /d "%~dp0"
call "%~dp0query-duplicate-accounts.bat" %*
exit /b %ERRORLEVEL%
