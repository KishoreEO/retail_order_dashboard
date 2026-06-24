@echo off
title Retail Order Dashboard - Firewall Setup

:: Network shares opened as Administrator may start in C:\Windows.
:: pushd maps the share to a temporary drive letter so the script can run.
pushd "%~dp0"

net session >nul 2>&1
if errorlevel 1 (
    echo Requesting Administrator permission...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    popd
    exit /b
)

echo Adding Windows Firewall rule for port 5000...
echo.

netsh advfirewall firewall delete rule name="Retail Order Dashboard" >nul 2>&1
netsh advfirewall firewall add rule name="Retail Order Dashboard" dir=in action=allow protocol=TCP localport=5000

if errorlevel 1 (
    echo FAILED - could not add firewall rule.
    echo Make sure you clicked Yes on the Administrator popup.
) else (
    echo SUCCESS - port 5000 is allowed.
    echo.
    echo Other laptops can use this URL after run_website.bat is running:
    echo   http://GOUDAS-SERVER:5000
)

echo.
pause
popd
