import sqlite3
from pathlib import Path

from import_history import initialize_po_history


def init_test_db(db_path: Path) -> None:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    connection.execute(
        """
        CREATE TABLE appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            retailer TEXT NOT NULL,
            po_number TEXT NOT NULL,
            appointment_date TEXT,
            appointment_time TEXT,
            dc_store TEXT,
            pallets INTEGER,
            status TEXT DEFAULT 'Waiting for Appointment',
            notes TEXT,
            last_updated TEXT,
            po_date TEXT,
            ship_not_before TEXT,
            ship_no_later_than TEXT,
            must_arrive_by TEXT,
            destination_name TEXT,
            destination_address TEXT,
            total_units TEXT,
            source_file TEXT,
            partner TEXT,
            requested_ship_date TEXT,
            requested_delivery_date TEXT,
            cancel_date TEXT,
            item_description TEXT,
            source TEXT,
            source_document_id TEXT,
            source_id TEXT,
            source_status TEXT,
            sender TEXT,
            receiver TEXT,
            document_type TEXT,
            imported_at TEXT,
            original_document_path TEXT,
            original_document_type TEXT
        )
        """
    )
    initialize_po_history(connection)
    connection.commit()
    connection.close()


def insert_appointment(
    db_path: Path,
    *,
    retailer: str,
    po_number: str,
    status: str = "Waiting for Appointment",
    partner: str = "",
    requested_ship_date: str = "",
    requested_delivery_date: str = "",
    cancel_date: str = "",
    item_description: str = "",
    notes: str = "",
) -> int:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    cursor = connection.execute(
        """
        INSERT INTO appointments (
            retailer,
            po_number,
            status,
            last_updated,
            partner,
            requested_ship_date,
            requested_delivery_date,
            cancel_date,
            item_description,
            notes
        )
        VALUES (?, ?, ?, '2026-01-01 00:00:00', ?, ?, ?, ?, ?, ?)
        """,
        (
            retailer,
            po_number,
            status,
            partner,
            requested_ship_date,
            requested_delivery_date,
            cancel_date,
            item_description,
            notes,
        ),
    )
    item_id = cursor.lastrowid
    connection.commit()
    connection.close()
    return int(item_id)


def fetch_appointment(db_path: Path, item_id: int) -> sqlite3.Row:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    row = connection.execute(
        "SELECT * FROM appointments WHERE id = ?",
        (item_id,),
    ).fetchone()
    connection.close()
    if row is None:
        raise AssertionError(f"appointment id {item_id} not found")
    return row
