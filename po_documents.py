"""Store and resolve original PO documents attached to dashboard orders."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from playwright.sync_api import Page

APP_DIR = Path(__file__).resolve().parent
PO_DOCUMENTS_DIR = APP_DIR / "po_documents"
UPLOADS_DIR = APP_DIR / "Uploads"

MIME_TYPES = {
    ".pdf": "application/pdf",
    ".html": "text/html",
    ".htm": "text/html",
}


def normalize_po_number(po_number: str) -> str:
    cleaned = re.sub(r"[^\w.-]+", "_", clean_text(po_number))
    return cleaned or "unknown_po"


def clean_text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def retailer_folder_name(retailer: str) -> str:
    safe = re.sub(r"[^\w\s-]+", "", clean_text(retailer))
    safe = re.sub(r"\s+", "_", safe)
    return safe or "Unknown"


def build_document_filename(
    po_number: str,
    extension: str,
) -> str:
    ext = extension if extension.startswith(".") else f".{extension}"
    return f"{normalize_po_number(po_number)}{ext.lower()}"


def relative_document_path(
    retailer: str,
    po_number: str,
    extension: str,
) -> str:
    folder = retailer_folder_name(retailer)
    filename = build_document_filename(po_number, extension)
    return f"po_documents/{folder}/{filename}"


def absolute_document_path(relative_path: str) -> Path:
    relative = clean_text(relative_path).replace("\\", "/")
    if not relative:
        raise ValueError("Missing document path.")

    full_path = (APP_DIR / relative).resolve()
    allowed_roots = {
        PO_DOCUMENTS_DIR.resolve(),
        UPLOADS_DIR.resolve(),
    }

    if not any(
        full_path == root or root in full_path.parents
        for root in allowed_roots
    ):
        raise ValueError("Document path is outside allowed storage.")

    return full_path


def mime_type_for_path(relative_path: str) -> str:
    suffix = Path(relative_path).suffix.lower()
    return MIME_TYPES.get(suffix, "application/octet-stream")


def save_bytes(
    content: bytes,
    retailer: str,
    po_number: str,
    extension: str,
) -> str:
    relative_path = relative_document_path(
        retailer,
        po_number,
        extension,
    )
    full_path = absolute_document_path(relative_path)
    full_path.parent.mkdir(parents=True, exist_ok=True)
    full_path.write_bytes(content)
    return relative_path


def save_text(
    content: str,
    retailer: str,
    po_number: str,
    extension: str,
) -> str:
    return save_bytes(
        content.encode("utf-8"),
        retailer,
        po_number,
        extension,
    )


def copy_existing_file(
    source_path: Path,
    retailer: str,
    po_number: str,
) -> str:
    source_path = source_path.resolve()
    if not source_path.exists() or not source_path.is_file():
        raise FileNotFoundError(f"Source file not found: {source_path}")

    relative_path = relative_document_path(
        retailer,
        po_number,
        source_path.suffix or ".pdf",
    )
    destination = absolute_document_path(relative_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_path, destination)
    return relative_path


def save_page_pdf(
    page: Page,
    retailer: str,
    po_number: str,
) -> Optional[str]:
    relative_path = relative_document_path(
        retailer,
        po_number,
        ".pdf",
    )
    full_path = absolute_document_path(relative_path)
    full_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        page.pdf(
            path=str(full_path),
            print_background=True,
            format="Letter",
        )
    except Exception:
        return None

    if full_path.exists() and full_path.stat().st_size > 0:
        return relative_path

    if full_path.exists():
        full_path.unlink(missing_ok=True)
    return None


def save_page_html(
    page: Page,
    retailer: str,
    po_number: str,
) -> Optional[str]:
    try:
        html = page.content()
    except Exception:
        return None

    if not clean_text(html):
        return None

    return save_text(html, retailer, po_number, ".html")


def save_page_document(
    page: Page,
    retailer: str,
    po_number: str,
) -> Optional[str]:
    if not clean_text(po_number):
        return None

    pdf_path = save_page_pdf(page, retailer, po_number)
    if pdf_path:
        return pdf_path

    return save_page_html(page, retailer, po_number)


def resolve_appointment_document(
    row: dict[str, object] | object,
) -> Optional[dict[str, str]]:
    def get_field(name: str) -> str:
        if isinstance(row, dict):
            return clean_text(row.get(name, ""))
        try:
            return clean_text(row[name])
        except Exception:
            return ""

    original_path = get_field("original_document_path")
    if original_path:
        try:
            full_path = absolute_document_path(original_path)
        except ValueError:
            full_path = None

        if full_path and full_path.exists():
            document_type = get_field("original_document_type")
            if not document_type:
                document_type = mime_type_for_path(original_path)
            return {
                "relative_path": original_path,
                "mime_type": document_type,
                "label": Path(original_path).name,
            }

    source_file = get_field("source_file")
    if source_file and source_file.lower() not in {"sps", "redwave"}:
        candidates = [
            UPLOADS_DIR / Path(source_file).name,
            APP_DIR / source_file,
        ]
        for candidate in candidates:
            if candidate.exists() and candidate.is_file():
                relative = str(
                    candidate.relative_to(APP_DIR)
                ).replace("\\", "/")
                return {
                    "relative_path": relative,
                    "mime_type": mime_type_for_path(relative),
                    "label": candidate.name,
                }

    return None
