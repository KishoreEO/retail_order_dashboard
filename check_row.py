import sqlite3
con = sqlite3.connect("orders.db")
con.row_factory = sqlite3.Row
q = "SELECT po_number,total_units,item_description,last_updated FROM appointments WHERE upper(trim(source))=? AND upper(trim(retailer))=? ORDER BY datetime(last_updated) DESC, id DESC LIMIT 1"
row = con.execute(q, ("REDWAVE","SOBEYS")).fetchone()
print(dict(row) if row else "NO_ROW")
con.close()
