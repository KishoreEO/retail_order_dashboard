import logging
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from flask import Blueprint, jsonify, request
from playwright.sync_api import (
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from import_history import (
    get_po_import_status,
    initialize_po_history,
    record_po_history,
)
from po_documents import (
    mime_type_for_path,
    save_page_document,
)


# ============================================================
# SETTINGS
# ============================================================

BASE_FOLDER = Path(__file__).resolve().parent

DATABASE_PATH = Path(
    os.getenv(
        "DATABASE_PATH",
        str(BASE_FOLDER / "orders.db"),
    )
)

REDWAVE_PROFILE_FOLDER = Path(
    os.getenv(
        "REDWAVE_PROFILE_FOLDER",
        str(BASE_FOLDER / "redwave_browser_profile"),
    )
)

REDWAVE_DEBUG_FOLDER = BASE_FOLDER / "redwave_debug"

REDWAVE_LOGIN_URL = os.getenv(
    "REDWAVE_LOGIN_URL",
    "https://www.redwaveconnect.com/SiteLogin.aspx",
)

REDWAVE_HOME_URL = os.getenv(
    "REDWAVE_HOME_URL",
    "https://www.redwaveconnect.com/Validated/default.aspx",
)

REDWAVE_INBOX_URL = os.getenv(
    "REDWAVE_INBOX_URL",
    (
        "https://www.redwaveconnect.com/Validated/Documents/"
        "DocumentListing.aspx?DocumentType=PurchaseOrder&"
        "Folder=Inbox&MainMenu=PurchaseOrder"
    ),
)

REDWAVE_MAXIMUM_PAGES = int(
    os.getenv(
        "REDWAVE_MAXIMUM_PAGES",
        "4",
    )
)

REDWAVE_PAGE_TIMEOUT_MS = 60_000
REDWAVE_TABLE_TIMEOUT_MS = 40_000

REDWAVE_HEADLESS = (
    os.getenv("REDWAVE_HEADLESS", "false").lower()
    == "true"
)

REDWAVE_AUTO_LOGIN = (
    os.getenv("REDWAVE_AUTO_LOGIN", "true").lower()
    == "true"
)

REDWAVE_LOGIN_USERNAME = os.getenv(
    "REDWAVE_LOGIN_USERNAME",
    "gfmproducts",
)

REDWAVE_LOGIN_PASSWORD = os.getenv(
    "REDWAVE_LOGIN_PASSWORD",
    "Goudas@2232",
)

REDWAVE_LOGIN_WAIT_SECONDS = int(
    os.getenv(
        "REDWAVE_LOGIN_WAIT_SECONDS",
        "600",
    )
)

# Test override: treat specific Redwave document IDs as "New"
# even if their inbox status is not New (for targeted sync tests).
# Set REDWAVE_FORCE_NEW_DOCUMENT_IDS=4610448478 in .env only when testing.
_force_new_raw = os.getenv(
    "REDWAVE_FORCE_NEW_DOCUMENT_IDS",
    "",
)
REDWAVE_FORCE_NEW_DOCUMENT_IDS: set[str] = {
    value.strip().replace(" ", "").upper()
    for value in _force_new_raw.split(",")
    if value and value.strip()
}

logger = logging.getLogger(__name__)

redwave_blueprint = Blueprint(
    "redwave",
    __name__,
)


# ============================================================
# HELPERS
# ============================================================

def clean_text(value: Any) -> str:
    if value is None:
        return ""

    text = str(value)
    text = text.replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_identifier(value: Any) -> str:
    text = clean_text(value)
    text = re.sub(r"\s+", "", text)
    return text.upper()


def redwave_item_number_from_upc(value: Any) -> str:
    digits = re.sub(r"\D", "", clean_text(value))
    if len(digits) < 4:
        return ""
    return digits[-4:-1].lstrip("0")


def current_timestamp() -> str:
    return datetime.now().strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def parse_date(value: str) -> str:
    text = clean_text(value)
    if not text:
        return ""

    # Redwave occasionally returns date values with extra
    # trailing labels (for example: "07/01/2026 Department...").
    # Extract the first date-looking token before parsing.
    embedded_match = re.search(
        r"\b(\d{1,2}/\d{1,2}/\d{2,4})\b",
        text,
    )
    if embedded_match:
        text = embedded_match.group(1)

    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(text, fmt).strftime(
                "%Y-%m-%d"
            )
        except ValueError:
            continue

    # Keep date fields empty rather than storing malformed dumps.
    return ""


def get_database_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(
        DATABASE_PATH,
        timeout=30,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


def table_exists(
    connection: sqlite3.Connection,
    table_name: str,
) -> bool:
    result = connection.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type = 'table'
          AND name = ?
        """,
        (table_name,),
    ).fetchone()
    return result is not None


def get_table_columns(
    connection: sqlite3.Connection,
    table_name: str,
) -> set[str]:
    if not table_exists(connection, table_name):
        return set()

    rows = connection.execute(
        f"PRAGMA table_info({table_name})"
    ).fetchall()
    return {
        row["name"]
        for row in rows
    }


def add_column_if_missing(
    connection: sqlite3.Connection,
    table_name: str,
    column_name: str,
    column_type: str,
) -> None:
    columns = get_table_columns(connection, table_name)
    if column_name in columns:
        return

    connection.execute(
        f"""
        ALTER TABLE {table_name}
        ADD COLUMN {column_name} {column_type}
        """
    )


def initialize_database() -> None:
    with get_database_connection() as connection:
        connection.execute(
            """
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
            """
        )

        columns = {
            "po_date": "TEXT",
            "ship_not_before": "TEXT",
            "ship_no_later_than": "TEXT",
            "must_arrive_by": "TEXT",
            "destination_name": "TEXT",
            "destination_address": "TEXT",
            "total_units": "TEXT",
            "source_file": "TEXT",
            "partner": "TEXT",
            "requested_ship_date": "TEXT",
            "requested_delivery_date": "TEXT",
            "cancel_date": "TEXT",
            "item_description": "TEXT",
            "source": "TEXT",
            "source_document_id": "TEXT",
            "source_id": "TEXT",
            "source_status": "TEXT",
            "sender": "TEXT",
            "receiver": "TEXT",
            "document_type": "TEXT",
            "imported_at": "TEXT",
            "original_document_path": "TEXT",
            "original_document_type": "TEXT",
        }

        for column_name, column_type in columns.items():
            add_column_if_missing(
                connection,
                "appointments",
                column_name,
                column_type,
            )

        initialize_po_history(connection)
        connection.commit()


def wait_for_page(page: Page) -> None:
    try:
        page.wait_for_load_state(
            "domcontentloaded",
            timeout=REDWAVE_PAGE_TIMEOUT_MS,
        )
    except PlaywrightTimeoutError:
        pass


def normalize_redwave_url(url: str) -> str:
    normalized = clean_text(url)
    if "://redwaveconnect.com" in normalized:
        normalized = normalized.replace(
            "://redwaveconnect.com",
            "://www.redwaveconnect.com",
        )
    return normalized


def goto_redwave_url(page: Page, url: str) -> None:
    target_url = normalize_redwave_url(url)

    try:
        page.goto(
            target_url,
            wait_until="domcontentloaded",
            timeout=REDWAVE_PAGE_TIMEOUT_MS,
        )
        return
    except Exception as error:
        error_text = clean_text(error).lower()
        if (
            "err_name_not_resolved" not in error_text
            or "redwaveconnect.com" not in target_url.lower()
        ):
            raise

    fallback_url = target_url.replace(
        "://redwaveconnect.com",
        "://www.redwaveconnect.com",
    )
    page.goto(
        fallback_url,
        wait_until="domcontentloaded",
        timeout=REDWAVE_PAGE_TIMEOUT_MS,
    )


def recover_redwave_host_if_needed(page: Page) -> None:
    current_url = clean_text(page.url)
    lower_url = current_url.lower()

    if "://redwaveconnect.com" in lower_url:
        goto_redwave_url(page, current_url)
        wait_for_page(page)
        return

    page_text = get_body_text(page).lower()
    if (
        "404 - file or directory not found" in page_text
        and "redwaveconnect.com" in lower_url
    ):
        goto_redwave_url(page, REDWAVE_INBOX_URL)
        wait_for_page(page)

    try:
        page.wait_for_load_state(
            "networkidle",
            timeout=10_000,
        )
    except PlaywrightTimeoutError:
        pass


def save_debug_files(page: Page, filename: str) -> None:
    REDWAVE_DEBUG_FOLDER.mkdir(
        parents=True,
        exist_ok=True,
    )

    screenshot_path = REDWAVE_DEBUG_FOLDER / f"{filename}.png"
    html_path = REDWAVE_DEBUG_FOLDER / f"{filename}.html"

    try:
        page.screenshot(
            path=str(screenshot_path),
            full_page=True,
        )
        print(
            f"Saved debug screenshot: {screenshot_path}",
            flush=True,
        )
    except Exception as error:
        print(
            f"Could not save screenshot: {error}",
            flush=True,
        )

    try:
        html_path.write_text(
            page.content(),
            encoding="utf-8",
        )
        print(
            f"Saved debug HTML: {html_path}",
            flush=True,
        )
    except Exception as error:
        print(
            f"Could not save debug HTML: {error}",
            flush=True,
        )


def get_body_text(page: Page) -> str:
    try:
        return clean_text(
            page.locator("body").inner_text()
        )
    except Exception:
        return ""


def get_body_text_raw(page: Page) -> str:
    try:
        return page.locator("body").inner_text()
    except Exception:
        return ""


def is_login_page(page: Page) -> bool:
    url = clean_text(page.url).lower()
    if "logon.aspx" in url or "login" in url:
        return True

    text = get_body_text(page).lower()
    return (
        "user login" in text
        and "user name" in text
        and "password" in text
    )


def click_first_visible(page: Page, selectors: list[str]) -> bool:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count() < 1:
                continue
            if not locator.is_visible():
                continue
            locator.click()
            return True
        except Exception:
            continue
    return False


def fill_first_visible(
    page: Page,
    selectors: list[str],
    value: str,
) -> bool:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count() < 1:
                continue
            if not locator.is_visible():
                continue
            locator.fill(value)
            return True
        except Exception:
            continue
    return False


def try_auto_login(page: Page) -> bool:
    if not REDWAVE_AUTO_LOGIN:
        return False

    if not REDWAVE_LOGIN_USERNAME or not REDWAVE_LOGIN_PASSWORD:
        return False

    if not is_login_page(page):
        return False

    print(
        "Redwave login page detected. Trying auto-login...",
        flush=True,
    )

    username_ok = fill_first_visible(
        page,
        [
            'input[name="txtUserName"]',
            'input[id*="txtUserName"]',
            'input[name="username"]',
            'input[type="text"]',
        ],
        REDWAVE_LOGIN_USERNAME,
    )

    password_ok = fill_first_visible(
        page,
        [
            'input[name="txtPassword"]',
            'input[id*="txtPassword"]',
            'input[name="password"]',
            'input[type="password"]',
        ],
        REDWAVE_LOGIN_PASSWORD,
    )

    submitted = click_first_visible(
        page,
        [
            'input[type="submit"][value*="Log"]',
            'button[type="submit"]',
            'button:has-text("Log in")',
            'input[value="Log in"]',
        ],
    )

    if not submitted:
        try:
            page.keyboard.press("Enter")
            submitted = True
        except Exception:
            submitted = False

    if username_ok and password_ok and submitted:
        print(
            "Redwave auto-login credentials submitted.",
            flush=True,
        )
        return True

    return False


def wait_for_login(page: Page) -> None:
    if REDWAVE_HEADLESS and not REDWAVE_AUTO_LOGIN:
        raise RuntimeError(
            "Redwave login is required, but REDWAVE_HEADLESS=true "
            "and REDWAVE_AUTO_LOGIN=false."
        )

    print(
        "Redwave login page detected. Waiting for sign-in...",
        flush=True,
    )
    deadline = time.monotonic() + REDWAVE_LOGIN_WAIT_SECONDS
    attempted_auto_login = False

    while time.monotonic() < deadline:
        if page.is_closed():
            raise RuntimeError(
                "The Redwave window was closed before login completed."
            )

        wait_for_page(page)

        if not is_login_page(page):
            print(
                "Redwave login appears complete.",
                flush=True,
            )
            return

        if not attempted_auto_login:
            attempted_auto_login = try_auto_login(page)

        page.wait_for_timeout(1_000)

    raise RuntimeError(
        "Redwave login did not finish before timeout."
    )


def open_po_inbox(page: Page) -> None:
    print(
        "Opening Redwave Purchase Order Inbox...",
        flush=True,
    )

    # Always start from the explicit Redwave login page.
    goto_redwave_url(page, REDWAVE_LOGIN_URL)
    wait_for_page(page)
    recover_redwave_host_if_needed(page)

    if is_login_page(page):
        save_debug_files(page, "redwave_login_required")
        wait_for_login(page)
        recover_redwave_host_if_needed(page)

    # After login, move to validated home once.
    goto_redwave_url(page, REDWAVE_HOME_URL)
    wait_for_page(page)
    recover_redwave_host_if_needed(page)

    # Open the exact PO-Inbox URL directly.
    goto_redwave_url(page, REDWAVE_INBOX_URL)
    wait_for_page(page)
    recover_redwave_host_if_needed(page)

    current_url = clean_text(page.url).lower()
    if "documentlisting.aspx" not in current_url:
        save_debug_files(page, "redwave_wrong_page")
        raise RuntimeError(
            "Redwave did not open Purchase Order Inbox."
        )


def navigate_to_inbox(page: Page) -> None:
    # Lighter navigation used between detail lookups. Goes straight
    # to the inbox and only logs in if the session has expired.
    goto_redwave_url(page, REDWAVE_INBOX_URL)
    wait_for_page(page)
    recover_redwave_host_if_needed(page)

    if is_login_page(page):
        wait_for_login(page)
        recover_redwave_host_if_needed(page)
        goto_redwave_url(page, REDWAVE_INBOX_URL)
        wait_for_page(page)
        recover_redwave_host_if_needed(page)

    current_url = clean_text(page.url).lower()
    if "documentlisting.aspx" not in current_url:
        save_debug_files(page, "redwave_wrong_page")
        raise RuntimeError(
            "Redwave did not open Purchase Order Inbox."
        )


def trigger_postback(page: Page, target: str) -> bool:
    target = clean_text(target)
    if not target:
        return False

    # Redwave's __doPostBack wrapper reads arguments.callee, which
    # fails when called from Playwright's strict-mode eval. Setting
    # the ASP.NET event fields and submitting the form performs the
    # same full-page navigation without invoking that wrapper.
    try:
        page.evaluate(
            """
            (t) => {
                const form =
                    document.forms['aspnetForm']
                    || document.aspnetForm;
                if (!form) {
                    throw new Error('aspnetForm not found');
                }
                if (form.__EVENTTARGET) {
                    form.__EVENTTARGET.value = t;
                }
                if (form.__EVENTARGUMENT) {
                    form.__EVENTARGUMENT.value = '';
                }
                form.submit();
            }
            """,
            target,
        )
        return True
    except Exception as error:
        print(
            f"Could not trigger Redwave postback {target}: {error}",
            flush=True,
        )
        return False


def wait_for_inbox_table(page: Page) -> Locator:
    deadline = time.monotonic() + (
        REDWAVE_TABLE_TIMEOUT_MS / 1000
    )

    while time.monotonic() < deadline:
        grid = page.locator(
            "#ctl00_MainContent_grvDocumentListing"
        )
        if grid.count() > 0:
            try:
                row_count = grid.locator("tr").count()
                if row_count > 1:
                    return grid.first
            except Exception:
                pass

        tables = page.locator("table")
        table_count = tables.count()

        for index in range(table_count):
            table = tables.nth(index)
            try:
                text = clean_text(table.inner_text()).lower()
            except Exception:
                continue

            if (
                "document number" in text
                and "trading partner" in text
                and "status" in text
            ):
                return table

        page.wait_for_timeout(400)

    save_debug_files(page, "redwave_table_not_found")
    raise RuntimeError(
        "Redwave PO-Inbox table was not found."
    )


def table_signature(table: Locator) -> str:
    try:
        rows = table.locator("tr")
        row_count = rows.count()
        signature_rows: list[str] = []

        for index in range(min(row_count, 6)):
            row_text = clean_text(
                rows.nth(index).inner_text()
            )
            if row_text:
                signature_rows.append(row_text)

        return "|".join(signature_rows)
    except Exception:
        return ""


def normalize_header(value: str) -> str:
    text = clean_text(value).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return text.strip()


def build_header_index_map(table: Locator) -> dict[str, int]:
    header_map: dict[str, int] = {}

    rows = table.locator("tr")
    row_count = rows.count()

    for row_index in range(min(row_count, 4)):
        headers = rows.nth(row_index).locator("th, td")
        cell_count = headers.count()
        if cell_count < 3:
            continue

        candidate_map: dict[str, int] = {}
        for cell_index in range(cell_count):
            value = normalize_header(
                headers.nth(cell_index).inner_text()
            )
            if not value:
                continue
            candidate_map[value] = cell_index

        if (
            any("document number" in key for key in candidate_map)
            and any("status" in key for key in candidate_map)
        ):
            return candidate_map

        if len(candidate_map) > len(header_map):
            header_map = candidate_map

    return header_map


def find_column_index(
    header_map: dict[str, int],
    alternatives: list[str],
    default_index: int,
) -> int:
    for key, index in header_map.items():
        for alt in alternatives:
            if alt in key:
                return index
    return default_index


def extract_rows_from_table(table: Locator) -> list[dict[str, str]]:
    rows = table.locator("tbody tr.Row, tbody tr.Hover, tr.Row, tr.Hover")
    row_count = rows.count()
    extracted_rows: list[dict[str, str]] = []

    for row_index in range(row_count):
        row = rows.nth(row_index)
        cells = row.locator("td")
        cell_count = cells.count()

        if cell_count < 9:
            continue

        document_id = normalize_identifier(
            cells.nth(1).inner_text()
        )

        if not document_id or len(document_id) < 4:
            continue

        po_type = clean_text(cells.nth(2).inner_text())
        partner = clean_text(cells.nth(3).inner_text())
        date_posted = clean_text(cells.nth(4).inner_text())
        deliver_by = clean_text(cells.nth(5).inner_text())
        po_date = clean_text(cells.nth(6).inner_text())
        ship_to_city = clean_text(cells.nth(7).inner_text())
        status = clean_text(cells.nth(8).inner_text())

        postback_target = ""
        try:
            onclick_value = clean_text(
                row.get_attribute("onclick")
            )
            target_match = re.search(
                r"__doPostBack\('([^']+)'",
                onclick_value,
            )
            if target_match:
                postback_target = clean_text(
                    target_match.group(1)
                )
        except Exception:
            postback_target = ""

        extracted_rows.append(
            {
                "document_id": document_id,
                "source_id": document_id,
                "po_number": document_id,
                "status": status,
                "partner": partner,
                "requested_delivery_date": deliver_by,
                "requested_ship_date": po_date,
                "po_date": po_date,
                "destination_name": ship_to_city,
                "document_type": po_type,
                "date_posted": date_posted,
                "detail_postback_target": postback_target,
                "retailer": "Sobeys",
                "sender": "Redwave",
                "receiver": partner,
            }
        )

    return extracted_rows


def go_to_next_page(
    page: Page,
    current_page: int,
    old_signature: str,
) -> bool:
    clicked = False
    next_page_label = str(current_page + 1)

    pager_by_postback = page.locator(
        f'a[href*="Page${next_page_label}"]'
    ).first
    if pager_by_postback.count() > 0:
        try:
            pager_by_postback.click()
            clicked = True
        except Exception:
            clicked = False

    if not clicked:
        candidates = [
            f'a:has-text("{next_page_label}")',
            f'button:has-text("{next_page_label}")',
            'a:has-text(">")',
            'a:has-text("Next")',
            'button:has-text("Next")',
        ]
        clicked = click_first_visible(page, candidates)

    if not clicked:
        return False

    for _ in range(30):
        wait_for_page(page)
        table = wait_for_inbox_table(page)
        new_signature = table_signature(table)
        if new_signature and new_signature != old_signature:
            return True
        page.wait_for_timeout(400)

    return False


def scan_new_redwave_orders(
    page: Page,
) -> tuple[list[dict[str, str]], dict[str, int]]:
    open_po_inbox(page)
    table = wait_for_inbox_table(page)

    seen_docs: set[str] = set()
    new_orders: list[dict[str, str]] = []

    pages_scanned = 0
    rows_scanned = 0
    new_rows_found = 0
    non_new_rows_ignored = 0

    current_page = 1
    while True:
        table = wait_for_inbox_table(page)
        signature_before = table_signature(table)

        rows = extract_rows_from_table(table)
        if not rows and current_page == 1:
            save_debug_files(page, "redwave_no_rows")
            raise RuntimeError(
                "Redwave PO-Inbox opened, but no rows were read."
            )

        pages_scanned += 1
        rows_scanned += len(rows)

        for row in rows:
            document_id = normalize_identifier(
                row.get("document_id", "")
            )
            status = clean_text(row.get("status")).lower()
            force_as_new = (
                document_id in REDWAVE_FORCE_NEW_DOCUMENT_IDS
            )
            if status != "new" and not force_as_new:
                non_new_rows_ignored += 1
                continue

            if force_as_new and status != "new":
                row["status"] = "New"

            if not document_id:
                continue
            if document_id in seen_docs:
                continue

            seen_docs.add(document_id)
            new_rows_found += 1
            new_orders.append(row)

        if pages_scanned >= REDWAVE_MAXIMUM_PAGES:
            break

        moved = go_to_next_page(
            page,
            current_page=current_page,
            old_signature=signature_before,
        )
        if not moved:
            break

        current_page += 1

    return new_orders, {
        "pages_scanned": pages_scanned,
        "rows_scanned": rows_scanned,
        "new_rows_found": new_rows_found,
        "non_new_rows_ignored": non_new_rows_ignored,
    }


def absolute_detail_url(href: str) -> str:
    href = clean_text(href)
    if not href:
        return ""
    return urljoin(REDWAVE_HOME_URL, href)


def open_detail_for_po_number(
    page: Page,
    po_number: str,
) -> bool:
    target_po = normalize_identifier(po_number)
    if not target_po:
        return False

    navigate_to_inbox(page)
    current_page = 1

    while current_page <= REDWAVE_MAXIMUM_PAGES:
        table = wait_for_inbox_table(page)
        signature_before = table_signature(table)

        row = table.locator(
            f'tr:has(span[id*="lblNumber"]:text-is("{target_po}"))'
        ).first

        if row.count() > 0:
            postback_target = ""

            anchor = row.locator(
                'a[id*="btnNumber"]'
            ).first
            if anchor.count() > 0:
                anchor_id = clean_text(
                    anchor.get_attribute("id")
                )
                if anchor_id:
                    postback_target = anchor_id.replace(
                        "_",
                        "$",
                    )

            if not postback_target:
                onclick_value = clean_text(
                    row.get_attribute("onclick")
                )
                target_match = re.search(
                    r"__doPostBack\('([^']+)'",
                    onclick_value,
                )
                if target_match:
                    postback_target = clean_text(
                        target_match.group(1)
                    )

            triggered = trigger_postback(
                page,
                postback_target,
            )
            if not triggered:
                return False

            wait_for_page(page)
            recover_redwave_host_if_needed(page)
            page.wait_for_timeout(1_500)
            return True

        moved = go_to_next_page(
            page,
            current_page=current_page,
            old_signature=signature_before,
        )
        if not moved:
            return False

        current_page += 1

    return False


def parse_header_field(
    text: str,
    label: str,
) -> str:
    # Stop at either a newline or the next "Label:" token.
    pattern = (
        re.escape(label)
        + r"\s*:\s*(.*?)\s*(?=(?:\r?\n|[A-Za-z][A-Za-z0-9 ./#()&-]{1,40}\s*:)|$)"
    )
    match = re.search(
        pattern,
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    return clean_text(match.group(1)) if match else ""


def parse_redwave_detail_text(
    text: str,
) -> dict[str, str]:
    content = text.replace("\r", "\n")

    po_number = ""
    # Only match a numeric PO number (7-15 digits) so the regex
    # never captures words like "Items" or "INVOICE" that follow
    # "Purchase Order" elsewhere on the page.
    po_match = re.search(
        r"Purchase\s+Order\s+([0-9]{7,15})",
        content,
    )
    if po_match:
        po_number = normalize_identifier(po_match.group(1))

    requested_ship_date = parse_header_field(
        content,
        "Req. Ship Date",
    )
    requested_delivery_date = parse_header_field(
        content,
        "Delivery Date",
    )
    po_date = parse_header_field(content, "PO Date")
    source_status = parse_header_field(content, "Folder")

    ship_to_match = re.search(
        r"Ship To:\s*(.*?)\s*Supplier:",
        content,
        flags=re.IGNORECASE | re.DOTALL,
    )
    destination_name = ""
    destination_address = ""
    if ship_to_match:
        lines = [
            clean_text(line)
            for line in ship_to_match.group(1).splitlines()
            if clean_text(line)
        ]
        if lines:
            destination_name = lines[0]
            destination_address = " ".join(lines[1:])

    item_lines: list[str] = []
    qty_total = 0.0

    line_block_pattern = re.compile(
        r"Line\s+\d+\s+(.*?)(?=Line\s+\d+\s+|Total:|$)",
        flags=re.IGNORECASE | re.DOTALL,
    )

    line_blocks = list(
        line_block_pattern.finditer(content)
    )

    def extract_qty_uom(block_text: str) -> tuple[str, str]:
        normalized_block = re.sub(
            r"\s+",
            " ",
            block_text,
        ).strip()

        candidates = [
            # Common "Qty: 144 CS" / "Quantity 144 CS" format.
            re.search(
                r"\b(?:Qty|Quantity)\s*[:#-]?\s*"
                r"(?P<qty>[0-9][0-9,]*(?:\.[0-9]+)?)"
                r"(?:\s+(?P<uom>[A-Za-z]{1,8}))?\b",
                normalized_block,
                flags=re.IGNORECASE,
            ),
            # Prior observed "144 0 CS" format.
            re.search(
                r"\b(?P<qty>[0-9,]+(?:\.[0-9]+)?)\s+0\s+"
                r"(?P<uom>[A-Za-z]{1,8})\b",
                normalized_block,
                flags=re.IGNORECASE,
            ),
            # Collapsed table text that contains PO/INV columns.
            re.search(
                r"\bQuantity\s+PO\s+INV\s+"
                r"(?P<qty>[0-9,]+(?:\.[0-9]+)?)"
                r"(?:\s+[0-9,]+(?:\.[0-9]+)?)?"
                r"(?:\s+(?P<uom>[A-Za-z]{1,8}))?\b",
                normalized_block,
                flags=re.IGNORECASE,
            ),
        ]

        qty_value = ""
        uom_value = ""

        for match in candidates:
            if not match:
                continue
            qty_raw = clean_text(match.group("qty") or "")
            uom_raw = clean_text(match.group("uom") or "")
            if qty_raw:
                qty_value = qty_raw.replace(",", "")
                uom_value = uom_raw
                break

        if not uom_value:
            uom_match = re.search(
                r"\bUOM\s*[:#-]?\s*([A-Za-z]{1,8})\b",
                normalized_block,
                flags=re.IGNORECASE,
            )
            if uom_match:
                uom_value = clean_text(uom_match.group(1))

        return qty_value, uom_value

    for line_index, block_match in enumerate(
        line_blocks,
        start=1,
    ):
        block = block_match.group(1)

        desc_match = re.search(
            r"Description:\s*(.*?)\s*(?:Buyer\s+Number:|UPC\s+Ship\s+Code:|Pack\b|$)",
            block,
            flags=re.IGNORECASE | re.DOTALL,
        )
        description = (
            clean_text(desc_match.group(1))
            if desc_match
            else ""
        )

        qty_value, uom_value = extract_qty_uom(block)

        if qty_value:
            try:
                qty_total += float(qty_value)
            except ValueError:
                pass

        upc_match = re.search(
            r"UPC\s+Ship\.?\s+Code\s*:\s*([0-9]{8,20})",
            block,
            flags=re.IGNORECASE,
        )
        item_number = ""
        if upc_match:
            item_number = redwave_item_number_from_upc(
                upc_match.group(1)
            )
        if not item_number:
            item_number = f"Line{line_index}"

        if description:
            qty_fragment = ""
            if qty_value:
                qty_fragment = f"Qty {qty_value}"
                if uom_value:
                    qty_fragment += f" {uom_value}"
            else:
                qty_fragment = "Qty"
                print(
                    "Warning: Redwave detail item missing quantity/UOM "
                    f"(line block #{line_index}).",
                    flush=True,
                )

            # Keep this structured format so parse_item_description()
            # can render quantity/UOM into table columns.
            item_lines.append(
                f"{item_number} | {qty_fragment} | {description}"
            )

    # Secondary fallback for collapsed page text where line blocks do not
    # follow "Line <number>" boundaries but still include Description fields.
    # Fallback for unexpected formatting variants.
    if not item_lines:
        description_matches = list(
            re.finditer(
                r"Description:\s*(.*?)\s*"
                r"(?=(?:Buyer\s+Number:|UPC\s+Ship\s+Code:|Pack\b|"
                r"Delivery\s+Schedule\b|Description:|Total:|$))",
                content,
                flags=re.IGNORECASE | re.DOTALL,
            )
        )
        for index, match in enumerate(description_matches):
            description = clean_text(match.group(1))
            if not description:
                continue

            section_end = (
                description_matches[index + 1].start()
                if index + 1 < len(description_matches)
                else min(len(content), match.end() + 420)
            )
            section = content[match.start():section_end]
            qty_context = content[
                max(0, match.start() - 180) : section_end
            ]

            qty_value = ""
            uom_value = ""
            qty_context_normalized = re.sub(
                r"\s+",
                " ",
                qty_context,
            ).strip()
            qty_line_matches = list(
                re.finditer(
                    r"(?P<qty>[0-9,]+(?:\.[0-9]+)?)\s+0\s+"
                    r"(?P<uom>[A-Za-z]{1,8})\b",
                    qty_context_normalized,
                    flags=re.IGNORECASE,
                )
            )
            if qty_line_matches:
                nearest = qty_line_matches[-1]
                qty_value = clean_text(
                    nearest.group("qty") or ""
                ).replace(",", "")
                uom_value = clean_text(nearest.group("uom") or "")
            else:
                qty_value, uom_value = extract_qty_uom(qty_context)
            if qty_value:
                try:
                    qty_total += float(qty_value)
                except ValueError:
                    pass

            upc_match = re.search(
                r"UPC\s+Ship\.?\s+Code\s*:\s*([0-9]{8,20})",
                section,
                flags=re.IGNORECASE,
            )
            item_number = ""
            if upc_match:
                item_number = redwave_item_number_from_upc(
                    upc_match.group(1)
                )
            if not item_number:
                item_number = f"Line{index + 1}"

            qty_fragment = ""
            if qty_value:
                qty_fragment = f"Qty {qty_value}"
                if uom_value:
                    qty_fragment += f" {uom_value}"
            else:
                qty_fragment = "Qty"
                print(
                    "Warning: Redwave detail item missing quantity/UOM "
                    f"(description fallback #{index + 1}).",
                    flush=True,
                )

            item_lines.append(
                f"{item_number} | {qty_fragment} | {description}"
            )

    if not item_lines:
        item_matches = re.finditer(
            r"Description:\s*(.*?)\s*(?:Buyer Number:|UPC)",
            content,
            flags=re.IGNORECASE | re.DOTALL,
        )
        for match in item_matches:
            item_line = clean_text(match.group(1))
            if item_line:
                item_lines.append(item_line)

    if qty_total <= 0:
        qty_matches = re.findall(
            r"Quantity\s*[:\s]\s*([0-9]+(?:\.[0-9]+)?)",
            content,
            flags=re.IGNORECASE,
        )
        for qty in qty_matches:
            try:
                qty_total += float(qty)
            except ValueError:
                continue

    total_units = ""
    if qty_total > 0:
        total_units = (
            str(int(qty_total))
            if qty_total.is_integer()
            else f"{qty_total:.2f}"
        )

    return {
        "po_number": po_number,
        "po_date": parse_date(po_date),
        "requested_ship_date": parse_date(requested_ship_date),
        "requested_delivery_date": parse_date(
            requested_delivery_date
        ),
        "must_arrive_by": parse_date(
            requested_delivery_date
        ),
        "ship_not_before": parse_date(
            requested_ship_date
        ),
        "source_status": source_status or "Inbox",
        "destination_name": destination_name,
        "destination_address": destination_address,
        "total_units": total_units,
        "item_description": "\n".join(item_lines),
    }


def parse_redwave_items_from_dom(page: Page) -> dict[str, str]:
    item_cells = page.locator(
        "#ctl00_MainContent_PurchaseOrder1_dlPurchaseOrderItems > "
        "tbody > tr > td"
    )

    try:
        item_cells.first.wait_for(
            state="attached",
            timeout=REDWAVE_TABLE_TIMEOUT_MS,
        )
    except Exception:
        return {
            "total_units": "",
            "item_description": "",
        }

    item_count = item_cells.count()
    item_lines: list[str] = []
    qty_total = 0.0

    for index in range(item_count):
        cell = item_cells.nth(index)
        cell_text = clean_text(cell.inner_text())
        if not cell_text:
            continue

        description_match = re.search(
            r"Description:\s*(.*?)\s*(?:Buyer\s+Number:|UPC\s+Ship\.?\s+Code:|Pack\b|Delivery\s+Schedule\b|$)",
            cell_text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        description = (
            clean_text(description_match.group(1))
            if description_match
            else ""
        )

        qty_value = ""
        qty_locator = cell.locator(
            'span[id$="lblLinePOQuantity"]'
        ).first
        if qty_locator.count() > 0:
            qty_value = clean_text(qty_locator.inner_text())
            qty_value = qty_value.replace(",", "")

        uom_value = ""
        uom_locator = cell.locator('span[id$="lblUom"]').first
        if uom_locator.count() > 0:
            uom_value = clean_text(uom_locator.inner_text())

        if qty_value:
            try:
                qty_total += float(qty_value)
            except ValueError:
                pass

        item_number = ""
        upc_match = re.search(
            r"UPC\s+Ship\.?\s+Code\s*:\s*([0-9]{8,20})",
            cell_text,
            flags=re.IGNORECASE,
        )
        if upc_match:
            item_number = redwave_item_number_from_upc(
                upc_match.group(1)
            )

        if not item_number:
            line_locator = cell.locator(
                '#txtLineIdentifier, span[id$="txtLineIdentifier"]'
            ).first
            if line_locator.count() > 0:
                line_value = clean_text(line_locator.inner_text())
                if line_value:
                    item_number = f"Line{line_value}"

        if not item_number:
            item_number = f"Line{index + 1}"

        if not description:
            continue

        qty_fragment = ""
        if qty_value:
            qty_fragment = f"Qty {qty_value}"
            if uom_value:
                qty_fragment += f" {uom_value}"
        else:
            qty_fragment = "Qty"
            print(
                "Warning: Redwave DOM item missing quantity/UOM "
                f"(row #{index + 1}).",
                flush=True,
            )

        item_lines.append(
            f"{item_number} | {qty_fragment} | {description}"
        )

    total_units = ""
    if qty_total > 0:
        total_units = (
            str(int(qty_total))
            if qty_total.is_integer()
            else f"{qty_total:.2f}"
        )

    return {
        "total_units": total_units,
        "item_description": "\n".join(item_lines),
    }


def enrich_order_details(page: Page, order: dict[str, str]) -> bool:
    po_number = normalize_identifier(
        order.get("po_number", "")
    )
    if not po_number:
        return False

    try:
        opened = open_detail_for_po_number(
            page,
            po_number,
        )
        if not opened:
            print(
                f"Could not reopen Redwave detail for PO {po_number}.",
                flush=True,
            )
            return False

        text = get_body_text_raw(page)
        if not clean_text(text):
            text = get_body_text(page)

        saved_document = save_page_document(
            page,
            "Sobeys",
            po_number,
        )
        if saved_document:
            order["original_document_path"] = saved_document
            order["original_document_type"] = (
                mime_type_for_path(saved_document)
            )

        parsed = parse_redwave_detail_text(text)
        parsed_dom_items = parse_redwave_items_from_dom(page)
        if parsed_dom_items.get("item_description"):
            parsed["item_description"] = parsed_dom_items[
                "item_description"
            ]
        if parsed_dom_items.get("total_units"):
            parsed["total_units"] = parsed_dom_items["total_units"]

        for key, value in parsed.items():
            if value:
                order[key] = value

        if parsed.get("po_number"):
            order["source_id"] = parsed["po_number"]
            order["po_number"] = parsed["po_number"]

        return True
    except Exception as error:
        print(
            f"Could not capture Redwave detail for "
            f"{order.get('document_id', '')}: {error}",
            flush=True,
        )
        return False


def enrich_new_orders(
    page: Page,
    orders: list[dict[str, str]],
) -> int:
    details_captured = 0
    for order in orders:
        if enrich_order_details(page, order):
            details_captured += 1
    return details_captured


def update_existing_appointment_details(
    connection: sqlite3.Connection,
    retailer: str,
    po_number: str,
    order: dict[str, str],
    imported_at: str,
) -> bool:
    row = connection.execute(
        """
        SELECT *
        FROM appointments
        WHERE upper(trim(retailer)) = upper(trim(?))
          AND upper(replace(po_number, ' ', '')) = upper(replace(?, ' ', ''))
        LIMIT 1
        """,
        (retailer, po_number),
    ).fetchone()
    if row is None:
        return False

    detail_updates = {
        "partner": clean_text(order.get("partner", "Sobeys")),
        "po_date": clean_text(order.get("po_date", "")),
        "requested_ship_date": clean_text(
            order.get("requested_ship_date", "")
        ),
        "requested_delivery_date": clean_text(
            order.get("requested_delivery_date", "")
        ),
        "must_arrive_by": clean_text(
            order.get("must_arrive_by", "")
        ),
        "ship_not_before": clean_text(
            order.get("ship_not_before", "")
        ),
        "destination_name": clean_text(
            order.get("destination_name", "")
        ),
        "destination_address": clean_text(
            order.get("destination_address", "")
        ),
        "total_units": clean_text(order.get("total_units", "")),
        "item_description": clean_text(
            order.get("item_description", "")
        ),
    }

    source_updates = {
        "source": "Redwave",
        "source_document_id": clean_text(
            order.get("document_id", "")
        ),
        "source_id": clean_text(order.get("source_id", "")),
        "source_status": clean_text(order.get("status", "New")),
        "sender": "Redwave",
        "receiver": clean_text(order.get("receiver", "")),
        "document_type": "Purchase Order",
        "imported_at": imported_at,
    }

    document_path = clean_text(
        order.get("original_document_path", "")
    )
    if document_path:
        source_updates["original_document_path"] = (
            document_path
        )
        source_updates["original_document_type"] = (
            clean_text(
                order.get("original_document_type", "")
            )
            or mime_type_for_path(document_path)
        )

    updates: dict[str, str] = {}

    for column, value in detail_updates.items():
        if value and not clean_text(row[column]):
            updates[column] = value

    for column, value in source_updates.items():
        if value and not clean_text(row[column]):
            updates[column] = value

    if not updates:
        return False

    updates["notes"] = "Updated from Redwave sync."
    updates["last_updated"] = imported_at

    assignments = ", ".join(
        f"{column} = ?"
        for column in updates
    )

    connection.execute(
        f"""
        UPDATE appointments
        SET {assignments}
        WHERE id = ?
        """,
        [
            *updates.values(),
            row["id"],
        ],
    )
    return True


def insert_appointment(
    connection: sqlite3.Connection,
    order: dict[str, str],
    imported_at: str,
) -> None:
    connection.execute(
        """
        INSERT INTO appointments (
            retailer,
            po_number,
            appointment_date,
            appointment_time,
            dc_store,
            pallets,
            status,
            notes,
            last_updated,
            po_date,
            ship_not_before,
            ship_no_later_than,
            must_arrive_by,
            destination_name,
            destination_address,
            total_units,
            source_file,
            partner,
            requested_ship_date,
            requested_delivery_date,
            cancel_date,
            item_description,
            source,
            source_document_id,
            source_id,
            source_status,
            sender,
            receiver,
            document_type,
            imported_at,
            original_document_path,
            original_document_type
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "Sobeys",
            clean_text(order.get("po_number", "")),
            "",
            "",
            clean_text(order.get("destination_name", "")),
            None,
            "Waiting for Appointment",
            "Imported from Redwave PO-Inbox",
            imported_at,
            clean_text(order.get("po_date", "")),
            clean_text(order.get("ship_not_before", "")),
            clean_text(order.get("ship_no_later_than", "")),
            clean_text(order.get("must_arrive_by", "")),
            clean_text(order.get("destination_name", "")),
            clean_text(order.get("destination_address", "")),
            clean_text(order.get("total_units", "")),
            "",
            clean_text(order.get("partner", "Sobeys")),
            clean_text(order.get("requested_ship_date", "")),
            clean_text(order.get("requested_delivery_date", "")),
            clean_text(order.get("cancel_date", "")),
            clean_text(order.get("item_description", "")),
            "Redwave",
            clean_text(order.get("document_id", "")),
            clean_text(order.get("source_id", "")),
            clean_text(order.get("status", "New")),
            "Redwave",
            clean_text(order.get("receiver", "")),
            "Purchase Order",
            imported_at,
            clean_text(order.get("original_document_path", "")),
            clean_text(order.get("original_document_type", ""))
            or mime_type_for_path(
                clean_text(
                    order.get("original_document_path", "")
                )
            ),
        ),
    )


def save_new_orders(
    orders: list[dict[str, str]],
    *,
    restore_deleted: bool,
) -> dict[str, Any]:
    imported = 0
    already_imported = 0
    details_updated = 0
    deleted_conflicts: list[dict[str, str]] = []
    imported_at = current_timestamp()

    with get_database_connection() as connection:
        for order in orders:
            po_number = normalize_identifier(
                order.get("po_number", "")
            )
            if not po_number:
                continue

            retailer = "Sobeys"
            po_status = get_po_import_status(
                connection,
                retailer,
                po_number,
            )

            if po_status == "active":
                if update_existing_appointment_details(
                    connection,
                    retailer,
                    po_number,
                    order,
                    imported_at,
                ):
                    details_updated += 1
                already_imported += 1
                continue

            if (
                po_status == "deleted"
                and not restore_deleted
            ):
                deleted_conflicts.append(
                    {
                        "retailer": retailer,
                        "po_number": po_number,
                        "document_id": clean_text(
                            order.get("document_id", "")
                        ),
                    }
                )
                continue

            if po_status == "seen":
                already_imported += 1
                continue

            try:
                insert_appointment(
                    connection,
                    order,
                    imported_at,
                )
                record_po_history(
                    connection,
                    retailer,
                    po_number,
                    source="Redwave",
                    source_document_id=clean_text(
                        order.get("document_id", "")
                    ),
                    action="imported",
                    notes="Imported from Redwave PO-Inbox.",
                    recorded_at=imported_at,
                )
                imported += 1
            except sqlite3.IntegrityError:
                already_imported += 1

        connection.commit()

    return {
        "imported": imported,
        "already_imported": already_imported,
        "details_updated": details_updated,
        "deleted_conflicts": deleted_conflicts,
        "deleted_conflicts_count": len(deleted_conflicts),
    }


# ============================================================
# MAIN SYNC
# ============================================================

def sync_redwave_new_orders(
    restore_deleted: bool = False,
) -> dict[str, Any]:
    initialize_database()

    print("", flush=True)
    print("=" * 70, flush=True)
    print("STARTING REDWAVE SOBEYS SYNC", flush=True)
    print("=" * 70, flush=True)

    with sync_playwright() as playwright:
        context = (
            playwright.chromium
            .launch_persistent_context(
                user_data_dir=str(REDWAVE_PROFILE_FOLDER),
                headless=REDWAVE_HEADLESS,
                viewport={"width": 1600, "height": 1000},
                accept_downloads=True,
                args=[
                    "--start-maximized",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
        )

        page = (
            context.pages[0]
            if context.pages
            else context.new_page()
        )
        page.set_default_timeout(REDWAVE_PAGE_TIMEOUT_MS)

        try:
            new_orders, scan_stats = scan_new_redwave_orders(page)
            details_captured = enrich_new_orders(
                page,
                new_orders,
            )
            save_stats = save_new_orders(
                new_orders,
                restore_deleted=restore_deleted,
            )

            return {
                "success": True,
                "message": "Redwave Sobeys sync completed.",
                "pages_scanned": scan_stats["pages_scanned"],
                "rows_scanned": scan_stats["rows_scanned"],
                "new_rows_found": scan_stats["new_rows_found"],
                "new_orders_imported": save_stats["imported"],
                "already_imported": save_stats["already_imported"],
                "details_captured": details_captured,
                "details_updated": save_stats["details_updated"],
                "deleted_conflicts": save_stats["deleted_conflicts"],
                "deleted_conflicts_count": save_stats["deleted_conflicts_count"],
                "requires_confirmation": (
                    save_stats["deleted_conflicts_count"] > 0
                    and not restore_deleted
                ),
                "non_new_rows_ignored": scan_stats["non_new_rows_ignored"],
            }
        except Exception as error:
            print("", flush=True)
            print(
                f"Redwave sync failed: {error}",
                flush=True,
            )
            logger.exception("Redwave sync failed")
            save_debug_files(page, "sync_failed")
            return {
                "success": False,
                "message": str(error),
                "pages_scanned": 0,
                "rows_scanned": 0,
                "new_rows_found": 0,
                "new_orders_imported": 0,
                "already_imported": 0,
                "details_captured": 0,
                "details_updated": 0,
                "deleted_conflicts": [],
                "deleted_conflicts_count": 0,
                "requires_confirmation": False,
                "non_new_rows_ignored": 0,
            }
        finally:
            context.close()


# ============================================================
# FLASK API ROUTE
# ============================================================

@redwave_blueprint.route(
    "/api/sync-redwave",
    methods=["POST"],
)
def sync_redwave_route():
    payload = request.get_json(silent=True) or {}
    restore_deleted = bool(
        payload.get("restore_deleted", False)
    )

    result = sync_redwave_new_orders(
        restore_deleted=restore_deleted
    )
    status_code = 200 if result["success"] else 500
    return jsonify(result), status_code


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format=(
            "%(asctime)s | %(levelname)s | %(message)s"
        ),
    )
    print(sync_redwave_new_orders())
