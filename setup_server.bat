@echo off
cd /d "%~dp0"
echo Installing Python packages...
py -m pip install -r requirements.txt
if errorlevel 1 (
    echo pip install failed. Make sure Python is installed from python.org
    pause
    exit /b 1
)

echo.
echo Installing Playwright Chromium browser...
py -m playwright install chromium
if errorlevel 1 (
    echo Playwright install failed.
    pause
    exit /b 1
)

echo.
echo Checking Tesseract OCR...
py -c "import pytesseract; print('Tesseract:', pytesseract.get_tesseract_version())" 2>nul
if errorlevel 1 (
    echo.
    echo WARNING: Tesseract OCR not found.
    echo Install from: https://github.com/UB-Mannheim/tesseract/wiki
    echo Default path: C:\Program Files\Tesseract-OCR\tesseract.exe
    echo.
)

echo.
echo Setup complete. Run run_website.bat to start the dashboard.
pause
