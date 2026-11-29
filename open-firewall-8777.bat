@echo off
setlocal
net session >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Right-click this file and choose "Run as administrator".
  pause
  exit /b 1
)

netsh advfirewall firewall delete rule name="IDCheck TCP 8777" >nul 2>nul
netsh advfirewall firewall add rule name="IDCheck TCP 8777" dir=in action=allow protocol=TCP localport=8777 profile=any
if errorlevel 1 (
  echo [ERROR] Failed to add Windows Firewall rule.
  pause
  exit /b 1
)
echo Windows Firewall TCP 8777 is open.
echo Remember to open TCP 8777 in the cloud security group as well.
pause
