Debug PDF Import Version

This version shows a popup after you upload a PDF.

If it says:
- "10 POs imported", it worked.
- "0 POs imported, 11 pages skipped", OCR ran but could not read the PO numbers.
- "Tesseract not found", install Tesseract OCR.

First run:
1. Double click install_pdf_import.bat
2. Double click test_ocr.bat
3. If test_ocr fails, install Tesseract OCR from:
   https://github.com/UB-Mannheim/tesseract/wiki
4. Double click run_website.bat
5. Drag the Walmart queued PDF onto the dashboard

Optional debug:
Drag the Walmart PDF onto debug_pdf_import.bat.
It will print the OCR text from the first page.
