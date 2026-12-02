@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if not exist "split_account_file.py" goto package_not_extracted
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
set "SLICE_MIB=512"
set "SLICE_INPUT="
set /p "SLICE_INPUT=Slice size in MiB (press Enter for 512): "
if defined SLICE_INPUT set "SLICE_MIB=%SLICE_INPUT%"
call ".venv\Scripts\python.exe" split_account_file.py "%ACCOUNT_FILE%" --size-mib "%SLICE_MIB%"
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" echo Split complete. Open the output folder shown above.
if not "%RC%"=="0" echo Split failed. Exit code: %RC%
pause
exit /b %RC%
:package_not_extracted
echo [ERROR] split_account_file.py is missing. Extract the complete ZIP first.
pause
exit /b 2
:runtime_missing
echo [ERROR] Embedded Python runtime is missing. Extract the complete ZIP first.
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
