import tempfile
import unittest
from pathlib import Path

import c3_sync
import costco_sync

from tests.db_helpers import fetch_appointment, init_test_db, insert_appointment


class C3ScheduledUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True,
        )
        self.db_path = Path(self.temp_dir.name) / "test.db"
        init_test_db(self.db_path)
        self._original_db_path = c3_sync.DATABASE_PATH
        c3_sync.DATABASE_PATH = self.db_path

    def tearDown(self) -> None:
        c3_sync.DATABASE_PATH = self._original_db_path
        self.temp_dir.cleanup()

    def test_waiting_loblaw_po_moves_to_scheduled(self) -> None:
        item_id = insert_appointment(
            self.db_path,
            retailer="Loblaws",
            po_number="123456789",
            status="Waiting for Appointment",
        )

        updated = c3_sync.apply_scheduled_updates(
            [
                {
                    "id": item_id,
                    "po_number": "123456789",
                    "reservation": {
                        "appointment_date": "2026-06-30",
                        "appointment_time": "09:00",
                        "state": "Booked",
                        "reservation_id": "C3-999",
                    },
                    "site_name": "DC Brampton",
                }
            ]
        )

        self.assertEqual(updated, 1)
        row = fetch_appointment(self.db_path, item_id)
        self.assertEqual(row["status"], "Scheduled")
        self.assertEqual(row["appointment_date"], "2026-06-30")
        self.assertEqual(row["appointment_time"], "09:00")
        self.assertEqual(row["dc_store"], "DC Brampton")

    def test_non_waiting_po_is_not_loaded_for_check(self) -> None:
        insert_appointment(
            self.db_path,
            retailer="Loblaws",
            po_number="999999999",
            status="Scheduled",
        )

        waiting = c3_sync.load_waiting_loblaw_pos()
        po_numbers = [row["po_number"] for row in waiting]
        self.assertNotIn("999999999", po_numbers)


class CostcoScheduledUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True,
        )
        self.db_path = Path(self.temp_dir.name) / "test.db"
        init_test_db(self.db_path)
        self._original_db_path = costco_sync.DATABASE_PATH
        costco_sync.DATABASE_PATH = self.db_path

    def tearDown(self) -> None:
        costco_sync.DATABASE_PATH = self._original_db_path
        self.temp_dir.cleanup()

    def test_waiting_costco_po_moves_to_scheduled(self) -> None:
        item_id = insert_appointment(
            self.db_path,
            retailer="Costco Canada",
            po_number="8877665544",
            status="Waiting for Appointment",
        )

        updated = costco_sync.apply_scheduled_updates(
            [
                {
                    "id": item_id,
                    "po_number": "8877665544",
                    "appointment": {
                        "appointment_date": "2026-07-15",
                        "appointment_time": "14:30",
                        "status": "Confirmed",
                        "dc_store": "Depot 1234",
                        "confirmation": "CONF-001",
                    },
                }
            ]
        )

        self.assertEqual(updated, 1)
        row = fetch_appointment(self.db_path, item_id)
        self.assertEqual(row["status"], "Scheduled")
        self.assertEqual(row["appointment_date"], "2026-07-15")
        self.assertEqual(row["appointment_time"], "14:30")
        self.assertEqual(row["dc_store"], "Depot 1234")

    def test_is_waiting_status_accepts_common_variants(self) -> None:
        self.assertTrue(
            costco_sync.is_waiting_status("Waiting for Appointment")
        )
        self.assertTrue(
            costco_sync.is_waiting_status("waiting-for-appointment")
        )
        self.assertFalse(costco_sync.is_waiting_status("Scheduled"))


if __name__ == "__main__":
    unittest.main()
