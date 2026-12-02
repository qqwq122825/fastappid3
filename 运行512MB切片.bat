@echo off
setlocal
cd /d "%~dp0"
call "%~dp0split-account-file-512mb.bat" %*
exit /b %ERRORLEVEL%
