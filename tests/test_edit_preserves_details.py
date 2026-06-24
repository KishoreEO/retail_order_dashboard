import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

os.environ.setdefault(
    "FLASK_SECRET_KEY",
    "test-secret-key-for-unit-tests-only",
)
os.environ.setdefault("DASHBOARD_USERNAME", "admin")
os.environ.setdefault(
    "DASHBOARD_PASSWORD_HASH",
    generate_password_hash("testpass"),
)

import app as dashboard_app
import redwave_sync

from tests.db_helpers import (
    fetch_appointment,
    init_test_db,
    insert_appointment,
)


class EditPreservesDetailsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True,
        )
        self.db_path = Path(self.temp_dir.name) / "test.db"
        init_test_db(self.db_path)
        dashboard_app.DB_PATH = self.db_path
        dashboard_app.app.config["TESTING"] = True
        dashboard_app.app.config["WTF_CSRF_ENABLED"] = False
        self.client = dashboard_app.app.test_client()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _login(self) -> None:
        response = self.client.post(
            "/login",
            data={
                "username": "admin",
                "password": "testpass",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)

    def test_edit_scheduling_preserves_item_details(self) -> None:
        item_id = insert_appointment(
            self.db_path,
            retailer="Sobeys",
            po_number="4610448478",
            partner="SOBEYS ONTARIO",
            requested_ship_date="6/23/2026",
            requested_delivery_date="2026-07-01",
            item_description=(
                "Item 200 | Qty 1980 Case | "
                "MrGoudas Table Salt 12X1KG"
            ),
            notes="Imported from Redwave PO-Inbox",
        )
        self._login()

        response = self.client.post(
            f"/edit/{item_id}",
            data={
                "retailer": "Sobeys",
                "po_number": "4610448478",
                "destination_name": "Rocky View Whse 0040 -Manual",
                "destination_address": (
                    "260199 High Plains Blvd Rocky View #44, "
                    "AB T4A 0P9 CA"
                ),
                "po_date": "2026-06-17",
                "ship_not_before": "",
                "ship_no_later_than": "",
                "must_arrive_by": "2026-07-01",
                "total_units": "2940",
                "appointment_date": "2026-06-27",
                "appointment_time": "",
                "dc_store": "",
                "pallets": "",
                "status": "Scheduled",
                "notes": "Imported from Redwave PO-Inbox",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)

        row = fetch_appointment(self.db_path, item_id)
        self.assertEqual(row["status"], "Scheduled")
        self.assertEqual(row["appointment_date"], "2026-06-27")
        self.assertEqual(row["partner"], "SOBEYS ONTARIO")
        self.assertEqual(row["requested_ship_date"], "6/23/2026")
        self.assertEqual(
            row["requested_delivery_date"],
            "2026-07-01",
        )
        self.assertIn(
            "MrGoudas Table Salt 12X1KG",
            row["item_description"],
        )


class RedwaveUpdatePreservesDetailsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True,
        )
        self.db_path = Path(self.temp_dir.name) / "test.db"
        init_test_db(self.db_path)
        redwave_sync.DATABASE_PATH = self.db_path

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_redwave_resync_does_not_wipe_existing_items(self) -> None:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        connection.execute(
            """
            INSERT INTO appointments (
                retailer,
                po_number,
                status,
                partner,
                item_description,
                notes,
                last_updated,
                source,
                source_document_id,
                source_id,
                source_status,
                sender,
                receiver,
                document_type,
                imported_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "Sobeys",
                "4610448478",
                "Scheduled",
                "SOBEYS ONTARIO",
                "Item 200 | Qty 1980 Case | MrGoudas Table Salt 12X1KG",
                "Imported from Redwave PO-Inbox",
                "2026-06-23 10:00:00",
                "Redwave",
                "DOC-123",
                "4610448478",
                "New",
                "Redwave",
                "",
                "Purchase Order",
                "2026-06-23 10:00:00",
            ),
        )
        connection.commit()
        connection.close()

        with sqlite3.connect(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            updated = redwave_sync.update_existing_appointment_details(
                connection,
                "Sobeys",
                "4610448478",
                {
                    "po_number": "4610448478",
                    "partner": "",
                    "item_description": "",
                },
                "2026-06-24 10:00:00",
            )
            connection.commit()

        self.assertFalse(updated)

        row = fetch_appointment(self.db_path, 1)
        self.assertEqual(row["partner"], "SOBEYS ONTARIO")
        self.assertIn(
            "MrGoudas Table Salt 12X1KG",
            row["item_description"],
        )
        self.assertEqual(
            row["notes"],
            "Imported from Redwave PO-Inbox",
        )


if __name__ == "__main__":
    unittest.main()
