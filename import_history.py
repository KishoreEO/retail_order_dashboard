import re
import sqlite3
from datetime import datetime
from typing import Any


def clean_text(value: Any) -> str:
    if value is None:
        return ""

    text = str(value)
    text = text.replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text)

    return text.strip()


def normalize_retailer(value: Any) -> str:
    return clean_text(value).upper()


def normalize_po_number(value: Any) -> str:
    text = clean_text(value)
    text = re.sub(r"\s+", "", text)

    return text.upper()


def current_timestamp() -> str:
    return datetime.now().strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def initialize_po_history(
    connection: sqlite3.Connection,
) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS
        po_import_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            retailer TEXT NOT NULL,
            po_number TEXT NOT NULL,
            normalized_retailer TEXT NOT NULL,
            normalized_po_number TEXT NOT NULL,
            source TEXT,
            source_document_id TEXT,
            action TEXT NOT NULL,
            notes TEXT,
            recorded_at TEXT NOT NULL,
            UNIQUE (
                normalized_retailer,
                normalized_po_number
            )
        )
        """
    )

    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS
        idx_po_import_history_po
        ON po_import_history (
            normalized_po_number
        )
        """
    )

    backfill_po_history(connection)


def backfill_po_history(
    connection: sqlite3.Connection,
) -> None:
    columns = {
        row["name"]
        for row in connection.execute(
            "PRAGMA table_info(appointments)"
        ).fetchall()
    }

    source_expression = (
        "source"
        if "source" in columns
        else "'' AS source"
    )

    source_document_expression = (
        "source_document_id"
        if "source_document_id" in columns
        else "'' AS source_document_id"
    )

    rows = connection.execute(
        f"""
        SELECT
            retailer,
            po_number,
            {source_expression},
            {source_document_expression}
        FROM appointments
        WHERE po_number IS NOT NULL
          AND trim(po_number) != ''
        """
    ).fetchall()

    recorded_at = current_timestamp()

    for row in rows:
        retailer = clean_text(row["retailer"])
        po_number = clean_text(row["po_number"])

        if not po_number:
            continue

        record_po_history(
            connection,
            retailer,
            po_number,
            source=clean_text(row["source"]),
            source_document_id=clean_text(
                row["source_document_id"]
            ),
            action="existing",
            notes=(
                "Backfilled from active dashboard row."
            ),
            recorded_at=recorded_at,
        )


def po_number_already_seen(
    connection: sqlite3.Connection,
    retailer: str,
    po_number: str,
) -> bool:
    return (
        get_po_import_status(
            connection,
            retailer,
            po_number,
        )
        != "new"
    )


def get_po_import_status(
    connection: sqlite3.Connection,
    retailer: str,
    po_number: str,
) -> str:
    normalized_retailer = normalize_retailer(
        retailer
    )

    normalized_po = normalize_po_number(
        po_number
    )

    if not normalized_po:
        return "new"

    row = connection.execute(
        """
        SELECT id
        FROM appointments
        WHERE upper(trim(retailer)) = ?
          AND upper(replace(po_number, ' ', '')) = ?
        LIMIT 1
        """,
        (
            normalized_retailer,
            normalized_po,
        ),
    ).fetchone()

    if row is not None:
        return "active"

    row = connection.execute(
        """
        SELECT action
        FROM po_import_history
        WHERE normalized_retailer = ?
          AND normalized_po_number = ?
        LIMIT 1
        """,
        (
            normalized_retailer,
            normalized_po,
        ),
    ).fetchone()

    if row is None:
        return "new"

    if clean_text(row["action"]).lower() == "deleted":
        return "deleted"

    return "seen"


def record_po_history(
    connection: sqlite3.Connection,
    retailer: str,
    po_number: str,
    *,
    source: str = "",
    source_document_id: str = "",
    action: str = "imported",
    notes: str = "",
    recorded_at: str | None = None,
) -> None:
    normalized_retailer = normalize_retailer(
        retailer
    )

    normalized_po = normalize_po_number(
        po_number
    )

    if not normalized_po:
        return

    if recorded_at is None:
        recorded_at = current_timestamp()

    connection.execute(
        """
        INSERT INTO po_import_history (
            retailer,
            po_number,
            normalized_retailer,
            normalized_po_number,
            source,
            source_document_id,
            action,
            notes,
            recorded_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (
            normalized_retailer,
            normalized_po_number
        )
        DO UPDATE SET
            retailer = excluded.retailer,
            po_number = excluded.po_number,
            source = excluded.source,
            source_document_id = excluded.source_document_id,
            action = excluded.action,
            notes = excluded.notes,
            recorded_at = excluded.recorded_at
        """,
        (
            clean_text(retailer),
            clean_text(po_number),
            normalized_retailer,
            normalized_po,
            clean_text(source),
            clean_text(source_document_id),
            clean_text(action),
            clean_text(notes),
            recorded_at,
        ),
    )


def record_deleted_appointments(
    connection: sqlite3.Connection,
    item_ids: list[int],
) -> None:
    if not item_ids:
        return

    placeholders = ",".join(
        ["?"] * len(item_ids)
    )

    rows = connection.execute(
        f"""
        SELECT
            id,
            retailer,
            po_number,
            source,
            source_document_id
        FROM appointments
        WHERE id IN ({placeholders})
        """,
        item_ids,
    ).fetchall()

    deleted_at = current_timestamp()

    for row in rows:
        record_po_history(
            connection,
            clean_text(row["retailer"]),
            clean_text(row["po_number"]),
            source=clean_text(row["source"]),
            source_document_id=clean_text(
                row["source_document_id"]
            ),
            action="deleted",
            notes=(
                "Deleted from dashboard; "
                "future scans should skip this PO."
            ),
            recorded_at=deleted_at,
        )
