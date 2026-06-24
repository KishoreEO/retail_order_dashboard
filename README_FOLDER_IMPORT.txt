Folder Auto Import Version

This version does NOT try to log into Walmart.
It watches a folder and imports Walmart Export Grid files automatically.

Setup:

1. Extract this folder.

2. Double click:
   install_folder_import.bat

3. Double click:
   run_website.bat

4. Open:
   http://127.0.0.1:5000

5. Double click:
   start_folder_watcher.bat

6. In Walmart WebEDI:
   Go to Inbound Documents
   Click Export Grid
   Save the file into:

   retail_order_dashboard_folder_import\Imports\Walmart

7. The watcher will detect the file, import the POs into the website, and move the file into:
   Imports\Walmart\Archive

Keep these open:
- run_website.bat
- start_folder_watcher.bat

This supports:
- CSV
- Excel .xlsx
- Excel .xls

Important:
The first file import depends on Walmart's export column names.
This watcher already looks for common columns:
- Document, PO Number, PO, Purchase Order
- Location, DC/Store, Store, DC
- Date, Order Date, Document Date
