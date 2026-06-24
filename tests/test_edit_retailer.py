import os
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

from tests.db_helpers import init_test_db, insert_appointment


class EditRetailerTests(unittest.TestCase):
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

    def test_retailer_for_form_maps_legacy_costco(self) -> None:
        self.assertEqual(
            dashboard_app.retailer_for_form("Costco"),
            "Costco Canada",
        )
        self.assertEqual(
            dashboard_app.retailer_for_form("Costco Canada"),
            "Costco Canada",
        )

    def test_edit_page_selects_costco_canada_for_legacy_row(self) -> None:
        item_id = insert_appointment(
            self.db_path,
            retailer="Costco",
            po_number="PO-12345",
        )
        self._login()

        response = self.client.get(f"/edit/{item_id}")
        self.assertEqual(response.status_code, 200)

        html = response.data.decode("utf-8")
        self.assertIn('value="Costco Canada"', html)
        self.assertRegex(
            html,
            r'<option value="Costco Canada"\s+selected>',
        )


if __name__ == "__main__":
    unittest.main()
