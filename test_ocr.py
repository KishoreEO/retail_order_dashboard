import pytesseract
from pathlib import Path

possible = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
if possible.exists():
    pytesseract.pytesseract.tesseract_cmd = str(possible)

print("Testing Tesseract OCR...")
print("Tesseract command:", pytesseract.pytesseract.tesseract_cmd)
print("Tesseract version:")
print(pytesseract.get_tesseract_version())
print("OCR is installed and reachable.")
