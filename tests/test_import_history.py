import sqlite3
import tempfile
import unittest
from pathlib import Path

from import_history import (
    get_po_import_status,
    initialize_po_history,
    po_number_already_seen,
    record_deleted_appointments,
    record_po_history,
)
from pdf_parser import save_or_update_order

from tests.db_helpers import init_test_db, insert_appointment


class ImportHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True,
        )
        self.db_path = Path(self.temp_dir.name) / "test.db"
        init_test_db(self.db_path)
        self.connection = sqlite3.connect(self.db_path)
        self.connection.row_factory = sqlite3.Row

    def tearDown(self) -> None:
        self.connection.close()
        self.temp_dir.cleanup()

    def test_new_po_is_new(self) -> None:
        status = get_po_import_status(
            self.connection,
            "Walmart",
            "1234567890",
        )
        self.assertEqual(status, "new")

    def test_active_po_is_not_reimported(self) -> None:
        insert_appointment(
            self.db_path,
            retailer="Walmart",
            po_number="1234567890",
        )
        status = get_po_import_status(
            self.connection,
            "Walmart",
            "1234567890",
        )
        self.assertEqual(status, "active")
        self.assertTrue(
            po_number_already_seen(
                self.connection,
                "Walmart",
                "1234567890",
            )
        )

    def test_deleted_po_is_blocked(self) -> None:
        item_id = insert_appointment(
            self.db_path,
            retailer="Walmart",
            po_number="9998887776",
        )
        record_deleted_appointments(
            self.connection,
            [item_id],
        )
        self.connection.execute(
            "DELETE FROM appointments WHERE id = ?",
            (item_id,),
        )
        self.connection.commit()

        self.assertEqual(
            get_po_import_status(
                self.connection,
                "Walmart",
                "9998887776",
            ),
            "deleted",
        )

    def test_pdf_import_skips_active_and_deleted(self) -> None:
        active_id = insert_appointment(
            self.db_path,
            retailer="Walmart",
            po_number="1112223334",
        )
        deleted_id = insert_appointment(
            self.db_path,
            retailer="Walmart",
            po_number="5556667778",
        )
        record_deleted_appointments(
            self.connection,
            [deleted_id],
        )
        self.connection.execute(
            "DELETE FROM appointments WHERE id = ?",
            (deleted_id,),
        )
        self.connection.commit()

        sample_data = {
            "po_number": "1112223334",
            "po_date": "",
            "ship_not_before": "",
            "ship_no_later_than": "",
            "must_arrive_by": "",
            "destination_name": "",
            "destination_address": "",
            "total_units": "",
            "item_description": "",
        }

        self.assertEqual(
            save_or_update_order(
                self.connection,
                sample_data,
                "test.pdf",
            ),
            "skipped",
        )

        sample_data["po_number"] = "5556667778"
        self.assertEqual(
            save_or_update_order(
                self.connection,
                sample_data,
                "test.pdf",
            ),
            "deleted",
        )

        count = self.connection.execute(
            "SELECT COUNT(*) FROM appointments"
        ).fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(active_id, 1)

    def test_seen_history_blocks_reimport(self) -> None:
        record_po_history(
            self.connection,
            "Sobeys",
            "4610448478",
            source="Redwave",
            action="imported",
        )
        self.connection.commit()

        self.assertEqual(
            get_po_import_status(
                self.connection,
                "Sobeys",
                "4610448478",
            ),
            "seen",
        )


if __name__ == "__main__":
    unittest.main()
