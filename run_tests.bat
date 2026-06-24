@echo off
title Retail Order Dashboard - Tests
cd /d "%~dp0"

where py >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python not found.
    pause
    exit /b 1
)

echo Running test suite...
echo.

py -m unittest discover -s tests -p "test_*.py" -v
set TEST_EXIT=%ERRORLEVEL%

echo.
if %TEST_EXIT% NEQ 0 (
    echo TESTS FAILED - do not deploy until these pass.
) else (
    echo All tests passed.
)

pause
exit /b %TEST_EXIT%
