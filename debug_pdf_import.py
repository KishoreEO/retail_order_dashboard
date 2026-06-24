from pathlib import Path
import sys
import fitz
import pytesseract
from PIL import Image
from io import BytesIO

possible = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
if possible.exists():
    pytesseract.pytesseract.tesseract_cmd = str(possible)

if len(sys.argv) < 2:
    print("Drag a Walmart PDF onto this .bat file, or run: py debug_pdf_import.py yourfile.pdf")
    raise SystemExit

pdf = Path(sys.argv[1])
print("Reading:", pdf)

doc = fitz.open(str(pdf))
page = doc[0]
pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
img = Image.open(BytesIO(pix.tobytes("png")))
text = pytesseract.image_to_string(img)

print("\n--- FIRST PAGE OCR TEXT START ---")
print(text[:2000])
print("--- FIRST PAGE OCR TEXT END ---")
