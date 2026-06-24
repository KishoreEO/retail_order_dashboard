Walmart PDF Import Dashboard

New workflow:

1. In Walmart WebEDI, select the POs.
2. Click Queue PDF.
3. Download Selected.
4. Drag the downloaded PDF onto the dashboard.
5. The dashboard uses OCR to extract each PO page.

It extracts:
- PO Number
- Purchase Order Date
- Ship Not Before
- Ship No Later Than
- Must Arrive By
- Destination name
- Destination address
- Total Units Ordered

Setup:

1. Extract this ZIP.
2. Double click install_pdf_import.bat.
3. Install Tesseract OCR if needed:
   https://github.com/UB-Mannheim/tesseract/wiki
4. Double click run_website.bat.
5. Open:
   http://127.0.0.1:5000

Notes:
- Keep the command window open.
- The PDF import may take 30 to 90 seconds depending on the number of PO pages.
- If an old orders.db is in the folder, the app will keep it and add the new columns automatically.
- To start fresh, close the website and delete orders.db.
