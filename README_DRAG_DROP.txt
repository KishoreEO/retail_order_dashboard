Drag and Drop Version

This version lets workers upload Walmart PO exports directly on the website.

How to use:

1. Run install_folder_import.bat
2. Run run_website.bat
3. Open http://127.0.0.1:5000
4. Export Walmart WebEDI grid.
5. Drag the .xls, .xlsx, or .csv file onto the upload box on the dashboard.

The dashboard will:
- Import only Walmart POs from the last 14 days.
- Add or update matching PO rows.
- Let you select and delete POs with Delete Selected.

For other workers to access it:
- The website needs to run on one warehouse computer.
- Other workers must be on the same WiFi/network.
- Use the host computer IP address instead of 127.0.0.1.
