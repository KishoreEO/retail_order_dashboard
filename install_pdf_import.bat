@echo off
cd /d "%~dp0"
py -m pip install -r requirements.txt
echo.
echo IMPORTANT:
echo If PDF import fails with a Tesseract error, install Tesseract OCR:
echo https://github.com/UB-Mannheim/tesseract/wiki
echo.
pause
