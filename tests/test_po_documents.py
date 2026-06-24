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
import po_documents

from tests.db_helpers import (
    fetch_appointment,
    init_test_db,
    insert_appointment,
)


class PoDocumentStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True,
        )
        self.root = Path(self.temp_dir.name)
        po_documents.APP_DIR = self.root
        po_documents.PO_DOCUMENTS_DIR = self.root / "po_documents"
        po_documents.UPLOADS_DIR = self.root / "Uploads"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_save_text_document(self) -> None:
        relative_path = po_documents.save_text(
            "<html><body>PO</body></html>",
            "Sobeys",
            "4630452386",
            ".html",
        )

        full_path = po_documents.absolute_document_path(
            relative_path
        )
        self.assertTrue(full_path.exists())
        self.assertEqual(
            relative_path,
            "po_documents/Sobeys/4630452386.html",
        )


class PoDocumentRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True,
        )
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "test.db"
        po_documents.APP_DIR = self.root
        po_documents.PO_DOCUMENTS_DIR = self.root / "po_documents"
        po_documents.UPLOADS_DIR = self.root / "Uploads"
        dashboard_app.APP_DIR = self.root
        dashboard_app.DB_PATH = self.db_path
        dashboard_app.app.config["TESTING"] = True
        dashboard_app.app.config["WTF_CSRF_ENABLED"] = False
        self.client = dashboard_app.app.test_client()
        init_test_db(self.db_path)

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

    def test_details_page_shows_original_po_link(self) -> None:
        relative_path = po_documents.save_text(
            "<html><body>Original PO</body></html>",
            "Sobeys",
            "4630452386",
            ".html",
        )

        connection = sqlite3.connect(self.db_path)
        connection.execute(
            """
            INSERT INTO appointments (
                retailer,
                po_number,
                status,
                last_updated,
                original_document_path,
                original_document_type
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "Sobeys",
                "4630452386",
                "Waiting for Appointment",
                "2026-01-01 00:00:00",
                relative_path,
                "text/html",
            ),
        )
        item_id = connection.execute(
            "SELECT id FROM appointments"
        ).fetchone()[0]
        connection.commit()
        connection.close()

        self._login()
        response = self.client.get(f"/details/{item_id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"View Original PO", response.data)

        document_response = self.client.get(
            f"/details/{item_id}/document"
        )
        self.assertEqual(document_response.status_code, 200)
        self.assertIn(b"Original PO", document_response.data)


if __name__ == "__main__":
    unittest.main()
