from pathlib import Path
from datetime import datetime, timedelta
import sqlite3
import time
import shutil
import pandas as pd

APP_DIR = Path(__file__).parent
DB_PATH = APP_DIR / "orders.db"

IMPORT_ROOT = APP_DIR / "Imports"
WALMART_FOLDER = IMPORT_ROOT / "Walmart"
ARCHIVE_FOLDER = WALMART_FOLDER / "Archive"

CHECK_EVERY_SECONDS = 10
RECENT_DAYS = 14

def init_folders():
    WALMART_FOLDER.mkdir(parents=True, exist_ok=True)
    ARCHIVE_FOLDER.mkdir(parents=True, exist_ok=True)

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            retailer TEXT NOT NULL,
            po_number TEXT NOT NULL,
            appointment_date TEXT,
            appointment_time TEXT,
            dc_store TEXT,
            pallets INTEGER,
            status TEXT DEFAULT 'Waiting for Appointment',
            notes TEXT,
            last_updated TEXT
        )
    """)
    conn.commit()
    conn.close()

def read_export_file(path: Path):
    suffix = path.suffix.lower()

    if suffix == ".csv":
        return pd.read_csv(path, dtype=str).fillna("")

    if suffix in [".xlsx", ".xls"]:
        return pd.read_excel(path, dtype=str).fillna("")

    return None

def get_col(row, names):
    for name in names:
        if name in row and str(row[name]).strip():
            return str(row[name]).strip()
    return ""

def import_walmart_file(path: Path) -> int:
    df = read_export_file(path)
    if df is None:
        return 0

    df.columns = [str(c).strip() for c in df.columns]

    conn = sqlite3.connect(DB_PATH)
    count = 0
    cutoff = datetime.now() - timedelta(days=RECENT_DAYS)

    for _, row in df.iterrows():
        row = row.to_dict()

        po = get_col(row, [
            "Document Number",
            "Document",
            "PO Number",
            "PO",
            "Purchase Order",
            "Purchase Order Number"
        ])

        dc = get_col(row, [
            "Location",
            "DC/Store",
            "Store",
            "Store/DC",
            "DC",
            "Ship To"
        ])

        original_date = get_col(row, [
            "Received Date",
            "Date",
            "Order Date",
            "Document Date"
        ])

        received_dt = pd.to_datetime(original_date, errors="coerce")

        if pd.isna(received_dt):
            continue

        # Only take Walmart POs from the last 14 days
        if received_dt < cutoff:
            continue

        if not po:
            continue

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        notes = f"Imported from Walmart file: {path.name}. Original date: {original_date}"

        exists = conn.execute(
            "SELECT id FROM appointments WHERE retailer='Walmart' AND po_number=?",
            (po,)
        ).fetchone()

        if exists:
            conn.execute("""
                UPDATE appointments
                SET dc_store=?, notes=?, last_updated=?
                WHERE retailer='Walmart' AND po_number=?
            """, (dc, notes, now, po))
        else:
            conn.execute("""
                INSERT INTO appointments
                (retailer, po_number, appointment_date, appointment_time, dc_store, pallets, status, notes, last_updated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                "Walmart", po, "", "", dc, None,
                "Waiting for Appointment", notes, now
            ))

        count += 1

    conn.commit()
    conn.close()
    return count

def archive_file(path: Path):
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    new_name = f"{path.stem}_{timestamp}{path.suffix}"
    target = ARCHIVE_FOLDER / new_name
    shutil.move(str(path), str(target))

def run():
    init_folders()
    init_db()

    print("Folder watcher started.")
    print("Save Walmart Export Grid files here:")
    print(WALMART_FOLDER)
    print("Accepted file types: .csv, .xlsx, .xls")
    print(f"Only importing Walmart POs from the last {RECENT_DAYS} days.")
    print("Keep this window open.")

    while True:
        files = []
        for ext in ["*.csv", "*.xlsx", "*.xls"]:
            files.extend(WALMART_FOLDER.glob(ext))

        files = [f for f in files if f.is_file() and f.parent != ARCHIVE_FOLDER]

        for file in files:
            try:
                print(f"\nFound file: {file.name}")
                count = import_walmart_file(file)
                print(f"Imported or updated {count} rows.")
                archive_file(file)
                print("Moved file to Archive.")
            except Exception as e:
                print(f"Error importing {file.name}: {e}")

        time.sleep(CHECK_EVERY_SECONDS)

if __name__ == "__main__":
    run()
