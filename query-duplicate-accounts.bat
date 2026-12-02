@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if not exist "query_duplicate_accounts.py" goto package_not_extracted
if not exist ".venv\Scripts\python.exe" goto runtime_missing

if not "%~1"=="" goto use_argument
set "ACCOUNT_FILE="
set /p "ACCOUNT_FILE=Enter or drag the account TXT path, then press Enter: "
goto normalize_path

:use_argument
set "ACCOUNT_FILE=%~f1"

:normalize_path
set "ACCOUNT_FILE=%ACCOUNT_FILE:"=%"
if not defined ACCOUNT_FILE goto missing_path
if not exist "%ACCOUNT_FILE%" goto missing_file

call ".venv\Scripts\python.exe" query_duplicate_accounts.py "%ACCOUNT_FILE%"
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="10" echo Repeated account/password credentials were found. Open duplicate-account-output.
if "%RC%"=="0" echo Query complete. No repeated credentials were found.
if not "%RC%"=="0" if not "%RC%"=="10" echo Query failed. Exit code: %RC%
pause
exit /b %RC%

:package_not_extracted
echo [ERROR] query_duplicate_accounts.py is missing.
echo Extract the complete MODIFIED_FILE.zip before running this BAT.
pause
exit /b 2

:runtime_missing
echo [ERROR] Embedded Python runtime is missing.
echo Extract the complete MODIFIED_FILE.zip before running this BAT.
pause
exit /b 2

:missing_path
echo [ERROR] No account TXT path was entered.
pause
exit /b 2

:missing_file
echo [ERROR] Account TXT does not exist: "%ACCOUNT_FILE%"
pause
exit /b 2
