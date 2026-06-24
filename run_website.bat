@echo off
title Retail Order Dashboard
cd /d "%~dp0"

echo ============================================================
echo  Retail Order Dashboard
echo  Folder: %CD%
echo  Computer: %COMPUTERNAME%
echo ============================================================
echo.

where py >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python not found.
    echo Install Python from https://www.python.org/downloads/
    echo Check "Add Python to PATH" during install.
    pause
    exit /b 1
)

py --version
echo.

echo Installing / updating packages...
py -m pip install -r requirements.txt --quiet
if errorlevel 1 (
    echo ERROR: pip install failed.
    pause
    exit /b 1
)
echo.

if not exist ".env" (
    echo WARNING: .env file not found.
    echo Copy .env.example to .env and fill in your credentials.
    echo.
    pause
    exit /b 1
)

echo Starting website on port 5000...
echo.
echo Open in Chrome on THIS computer:
echo   http://127.0.0.1:5000
echo.
echo Open from other computers on the network:
echo   http://%COMPUTERNAME%:5000
echo.
echo IMPORTANT: Run this file ON GOUDAS-SERVER via Remote Desktop
echo so others can use http://GOUDAS-SERVER:5000
echo.
echo Keep this window open. Press Ctrl+C to stop.
echo ============================================================
echo.

py app.py
pause
