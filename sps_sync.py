import os
import re
import sqlite3
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin

from flask import Blueprint, jsonify, request
from import_history import (
    get_po_import_status,
    initialize_po_history,
    record_po_history,
)
from po_documents import (
    copy_existing_file,
    mime_type_for_path,
    save_page_document,
)
from sps_scraper import (
    extract_html_fallbacks as extract_sps_html_fallbacks,
    get_full_page_text as get_sps_full_page_text,
    merge_fallback_data as merge_sps_fallback_data,
    parse_sps_order_text,
)
from playwright.sync_api import (
    sync_playwright,
    Frame,
    Page,
    Locator,
    TimeoutError as PlaywrightTimeoutError,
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

SPS_PROFILE_FOLDER = Path(
    os.getenv(
        "SPS_PROFILE_FOLDER",
        str(BASE_FOLDER / "sps_browser_profile"),
    )
)

SPS_DEBUG_FOLDER = BASE_FOLDER / "sps_debug"
SPS_DETAIL_TEXT_FOLDER = BASE_FOLDER / "debug_sps_text"

# Exact URL from your screenshot.
SPS_TRANSACTIONS_URL = os.getenv(
    "SPS_TRANSACTIONS_URL",
    "https://commerce.spscommerce.com/fulfillment/transactions/list/",
)

HEADLESS = (
    os.getenv("SPS_HEADLESS", "false").lower()
    == "true"
)

PAGE_TIMEOUT_MS = 60_000
TABLE_TIMEOUT_MS = 40_000
MAXIMUM_PAGES = int(
    os.getenv(
        "SPS_MAXIMUM_PAGES",
        "4",
    )
)

SPS_LOGIN_WAIT_SECONDS = int(
    os.getenv(
        "SPS_LOGIN_WAIT_SECONDS",
        "600",
    )
)

SPS_AUTO_LOGIN = (
    os.getenv("SPS_AUTO_LOGIN", "true").lower()
    == "true"
)

SPS_LOGIN_USERNAME = os.getenv(
    "SPS_LOGIN_USERNAME",
    "gfmproducts@gmail.com",
)

SPS_LOGIN_PASSWORD = os.getenv(
    "SPS_LOGIN_PASSWORD",
    "Goudas@241",
)

SPS_AUTO_LOGIN_MAX_ATTEMPTS = int(
    os.getenv(
        "SPS_AUTO_LOGIN_MAX_ATTEMPTS",
        "2",
    )
)

logger = logging.getLogger(__name__)

sps_blueprint = Blueprint(
    "sps",
    __name__,
)

PageContext = Page | Frame


# ============================================================
# GENERAL HELPERS
# ============================================================

def current_timestamp() -> str:
    return datetime.now().strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def clean_text(value: Any) -> str:
    if value is None:
        return ""

    text = str(value)
    text = text.replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text)

    return text.strip()


def normalize_header(value: Any) -> str:
    text = clean_text(value).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)

    return text.strip()


def normalize_identifier(value: Any) -> str:
    text = clean_text(value)
    text = re.sub(r"\s+", "", text)

    return text.upper()


def normalize_status(value: Any) -> str:
    return clean_text(value).lower()


def save_debug_files(
    page: Page,
    filename: str,
    html_context: Optional[PageContext] = None,
) -> None:
    SPS_DEBUG_FOLDER.mkdir(
        parents=True,
        exist_ok=True,
    )

    screenshot_path = (
        SPS_DEBUG_FOLDER
        / f"{filename}.png"
    )

    html_path = (
        SPS_DEBUG_FOLDER
        / f"{filename}.html"
    )

    try:
        page.screenshot(
            path=str(screenshot_path),
            full_page=True,
        )

        print(
            f"Saved debug screenshot: "
            f"{screenshot_path}",
            flush=True,
        )

    except Exception as error:
        print(
            f"Could not save screenshot: "
            f"{error}",
            flush=True,
        )

    try:
        html_path.write_text(
            page.content(),
            encoding="utf-8",
        )

        print(
            f"Saved debug HTML: "
            f"{html_path}",
            flush=True,
        )

    except Exception as error:
        print(
            f"Could not save debug HTML: "
            f"{error}",
            flush=True,
        )

    if html_context is None or html_context is page:
        return

    frame_html_path = (
        SPS_DEBUG_FOLDER
        / f"{filename}_frame.html"
    )

    try:
        frame_html_path.write_text(
            html_context.content(),
            encoding="utf-8",
        )

        print(
            f"Saved debug frame HTML: "
            f"{frame_html_path}",
            flush=True,
        )

    except Exception as error:
        print(
            f"Could not save debug frame HTML: "
            f"{error}",
            flush=True,
        )


# ============================================================
# DATABASE
# ============================================================

def get_database_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(
        DATABASE_PATH,
        timeout=30,
    )

    connection.row_factory = sqlite3.Row

    connection.execute(
        "PRAGMA journal_mode=WAL"
    )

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
    if not table_exists(
        connection,
        table_name,
    ):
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
    columns = get_table_columns(
        connection,
        table_name,
    )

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

        # Your dashboard reads from this table.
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

        required_columns = {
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

            # SPS tracking fields.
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

        for column_name, column_type in (
            required_columns.items()
        ):
            add_column_if_missing(
                connection,
                "appointments",
                column_name,
                column_type,
            )

        initialize_po_history(connection)

        # Permanent import history.
        # Deleting an order from the dashboard will not cause SPS
        # to import the same document again.
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS
            sps_imported_documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id TEXT NOT NULL UNIQUE,
                source_id TEXT,
                sender TEXT,
                receiver TEXT,
                document_date TEXT,
                imported_at TEXT NOT NULL
            )
            """
        )

        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS
            idx_sps_import_document_id
            ON sps_imported_documents(document_id)
            """
        )

        connection.commit()


# ============================================================
# SPS PAGE HELPERS
# ============================================================

def wait_for_page(page: Page) -> None:
    try:
        page.wait_for_load_state(
            "domcontentloaded",
            timeout=PAGE_TIMEOUT_MS,
        )
    except PlaywrightTimeoutError:
        pass

    try:
        page.wait_for_load_state(
            "networkidle",
            timeout=12_000,
        )
    except PlaywrightTimeoutError:
        pass


def get_body_text(page: PageContext) -> str:
    try:
        return clean_text(
            page.locator("body").inner_text()
        )
    except Exception:
        return ""


def is_login_page(page: Page) -> bool:
    url = page.url.lower()

    login_words = [
        "login",
        "signin",
        "sign-in",
        "authenticate",
        "authentication",
    ]

    if any(word in url for word in login_words):
        return True

    try:
        return (
            page.locator(
                'input[type="password"]'
            ).count()
            > 0
        )
    except Exception:
        return False


def fill_first_visible_input(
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


def click_first_visible(
    page: Page,
    selectors: list[str],
) -> bool:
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


def try_auto_login(page: Page) -> bool:
    if not SPS_AUTO_LOGIN:
        return False

    if not SPS_LOGIN_USERNAME or not SPS_LOGIN_PASSWORD:
        return False

    if not is_login_page(page):
        return False

    print(
        "SPS login page detected. Trying auto-login...",
        flush=True,
    )

    identifier_filled = fill_first_visible_input(
        page,
        [
            'input[name="username"]',
            'input[name="email"]',
            'input[type="email"]',
            'input#username',
        ],
        SPS_LOGIN_USERNAME,
    )

    if identifier_filled:
        click_first_visible(
            page,
            [
                'button[name="action"]',
                'button[type="submit"]',
                'button:has-text("Continue")',
                'button:has-text("Next")',
                'button:has-text("Sign in")',
                'button:has-text("Log in")',
            ],
        )
        page.wait_for_timeout(1_200)

    password_filled = fill_first_visible_input(
        page,
        [
            'input[type="password"]',
            'input[name="password"]',
            'input#password',
        ],
        SPS_LOGIN_PASSWORD,
    )

    if password_filled:
        submitted = click_first_visible(
            page,
            [
                'button[name="action"]',
                'button[type="submit"]',
                'button:has-text("Sign in")',
                'button:has-text("Log in")',
                'button:has-text("Continue")',
            ],
        )

        if not submitted:
            try:
                page.keyboard.press("Enter")
            except Exception:
                pass

        print(
            "Auto-login credentials submitted.",
            flush=True,
        )
        return True

    return identifier_filled


def open_fulfillment_if_needed(page: Page) -> None:
    current_url = clean_text(page.url).lower()

    if "/home/apps" not in current_url:
        return

    print(
        "SPS Apps page detected. Opening Fulfillment...",
        flush=True,
    )

    selectors = [
        'a[href*="/fulfillment"]',
        '[data-testid*="fulfillment"]',
        'a:has-text("Fulfillment")',
        'button:has-text("Fulfillment")',
        '[role="link"]:has-text("Fulfillment")',
        'div:has-text("Fulfillment")',
    ]

    clicked = False
    for _attempt in range(20):
        clicked = click_first_visible(
            page,
            selectors,
        )

        if clicked:
            break

        page.wait_for_timeout(500)

    if not clicked:
        print(
            "Fulfillment tile not found on Apps page. "
            "Continuing with direct Transactions URL.",
            flush=True,
        )
        return

    wait_for_page(page)
    page.wait_for_timeout(2_000)


def wait_for_sps_login(page: Page) -> None:
    if HEADLESS and not SPS_AUTO_LOGIN:
        raise RuntimeError(
            "SPS login is required, but SPS_HEADLESS=true. "
            "Enable SPS_AUTO_LOGIN or set SPS_HEADLESS=false, "
            "restart the website, sign in, then run Auto "
            "Sync SPS again."
        )

    print(
        "SPS login page detected. Keeping Chromium open "
        f"for up to {SPS_LOGIN_WAIT_SECONDS} seconds.",
        flush=True,
    )
    print(
        "Sign in to SPS in the Chromium window. Sync will "
        "continue automatically after login completes.",
        flush=True,
    )

    deadline = time.monotonic() + SPS_LOGIN_WAIT_SECONDS
    auto_login_attempts = 0

    while time.monotonic() < deadline:
        if page.is_closed():
            raise RuntimeError(
                "The SPS login window was closed before login "
                "completed. Press Auto Sync SPS again and finish "
                "the login in the Chromium window."
            )

        wait_for_page(page)

        if not is_login_page(page):
            print(
                "SPS login appears complete.",
                flush=True,
            )
            return

        if (
            SPS_AUTO_LOGIN
            and auto_login_attempts
            < SPS_AUTO_LOGIN_MAX_ATTEMPTS
        ):
            attempted = try_auto_login(page)
            if attempted:
                auto_login_attempts += 1
                page.wait_for_timeout(2_000)
                continue

        page.wait_for_timeout(1_000)

    raise RuntimeError(
        "SPS login did not finish before the timeout. "
        "Auto-login may have failed or SPS may require MFA. "
        "Press Auto Sync SPS again and complete the login "
        "in the Chromium window."
    )


def context_label(
    page: PageContext,
) -> str:
    if isinstance(page, Frame):
        return "SPS iframe"

    return "main page"


def resolve_transactions_context(
    page: Page,
) -> PageContext:
    print(
        "Looking for the SPS Fulfillment frame...",
        flush=True,
    )

    for _attempt in range(80):
        for frame in page.frames:
            if frame == page.main_frame:
                continue

            frame_url = clean_text(
                frame.url
            ).lower()

            frame_name = clean_text(
                frame.name
            ).lower()

            if (
                "transactions/list" in frame_url
                or frame_name.startswith(
                    "app-fulfillment"
                )
                or (
                    "web-assets.sps-cdn.com"
                    in frame_url
                )
            ):
                print(
                    "Found SPS Fulfillment iframe.",
                    flush=True,
                )

                return frame

        try:
            if (
                page.locator(
                    "table, [role='grid'], "
                    "[role='table']"
                ).count()
                > 0
            ):
                print(
                    "Using SPS Transactions "
                    "main page content.",
                    flush=True,
                )

                return page

        except Exception:
            pass

        page.wait_for_timeout(500)

    print(
        "SPS Fulfillment iframe was not found; "
        "checking the main page.",
        flush=True,
    )

    return page


def open_transactions_page(
    page: Page,
) -> PageContext:
    print(
        "Opening SPS Transactions List directly...",
        flush=True,
    )

    page.goto(
        SPS_TRANSACTIONS_URL,
        wait_until="domcontentloaded",
        timeout=PAGE_TIMEOUT_MS,
    )

    wait_for_page(page)

    page.wait_for_timeout(5_000)

    print(
        f"Current SPS URL: {page.url}",
        flush=True,
    )

    if is_login_page(page):
        save_debug_files(
            page,
            "sps_login_required",
        )

        wait_for_sps_login(page)
        open_fulfillment_if_needed(page)

        page.goto(
            SPS_TRANSACTIONS_URL,
            wait_until="domcontentloaded",
            timeout=PAGE_TIMEOUT_MS,
        )

        wait_for_page(page)

        page.wait_for_timeout(5_000)

        print(
            f"Current SPS URL after login: {page.url}",
            flush=True,
        )

    if (
        "/fulfillment/transactions/list"
        not in page.url.lower()
    ):
        save_debug_files(
            page,
            "wrong_sps_page",
        )

        raise RuntimeError(
            "SPS did not open the Transactions List page."
        )

    transactions_context = (
        resolve_transactions_context(page)
    )

    print(
        "Checking for the SPS orders table in "
        f"{context_label(transactions_context)}...",
        flush=True,
    )

    wait_for_transaction_table(
        transactions_context,
        page,
    )

    print(
        "SPS Transactions List opened successfully.",
        flush=True,
    )

    return transactions_context


def wait_for_transaction_table(
    page: PageContext,
    debug_page: Page,
) -> None:
    selectors = [
        'table:has-text("Document ID")',
        '[role="grid"]:has-text("Document ID")',
        '[role="table"]:has-text("Document ID")',
        "table",
        '[role="grid"]',
        '[role="table"]',
        ".ag-root",
        ".ag-center-cols-container",
    ]

    attempts = max(
        1,
        TABLE_TIMEOUT_MS // 500,
    )

    for _attempt in range(attempts):
        for selector in selectors:
            try:
                locators = page.locator(
                    selector
                )

                count = locators.count()

                for index in range(
                    min(count, 5)
                ):
                    if locators.nth(index).is_visible():
                        return

            except Exception:
                continue

        debug_page.wait_for_timeout(500)

    save_debug_files(
        debug_page,
        "transaction_table_not_found",
        page,
    )

    raise RuntimeError(
        "The SPS Transactions List opened, but the "
        "orders table could not be found."
    )


# ============================================================
# COLUMN MAPPING
# ============================================================

HEADER_ALIASES = {
    "document_type": {
        "document type",
        "type",
    },
    "document_id": {
        "document id",
        "document number",
        "document",
    },
    "status": {
        "status",
        "document status",
        "order status",
    },
    "sender": {
        "sender",
        "partner",
        "trading partner",
        "customer",
        "retailer",
    },
    "receiver": {
        "receiver",
    },
    "source_id": {
        "source id",
        "source number",
    },
    "date": {
        "date",
        "document date",
        "received date",
        "order date",
    },
    "alerts": {
        "alerts",
        "alert",
    },
    "actions": {
        "actions",
        "action",
    },
}


def identify_field(
    header: str,
) -> Optional[str]:
    normalized = normalize_header(header)

    if not normalized:
        return None

    for field_name, aliases in (
        HEADER_ALIASES.items()
    ):
        normalized_aliases = {
            normalize_header(alias)
            for alias in aliases
        }

        if normalized in normalized_aliases:
            return field_name

    return None


def extract_detail_href(
    locator: Locator,
    allow_any: bool = False,
) -> str:
    try:
        links = locator.locator("a[href]")

        fallback_href = ""

        for index in range(links.count()):
            href = clean_text(
                links.nth(index).get_attribute(
                    "href"
                )
            )

            if (
                not href
                or href.lower().startswith(
                    "javascript:"
                )
            ):
                continue

            marker = href.lower()

            if (
                "transactions/document" in marker
                or "/document/" in marker
            ):
                return href

            if allow_any and not fallback_href:
                fallback_href = href

        return fallback_href

    except Exception:
        return ""


# ============================================================
# HTML TABLE READER
# ============================================================

def read_html_tables(
    page: PageContext,
) -> list[dict[str, str]]:
    tables = page.locator("table")

    best_rows: list[dict[str, str]] = []

    print(
        f"HTML tables detected: {tables.count()}",
        flush=True,
    )

    for table_index in range(
        tables.count()
    ):
        table = tables.nth(table_index)

        headers = [
            clean_text(text)
            for text in table.locator(
                "thead th"
            ).all_inner_texts()
        ]

        if not headers:
            all_rows = table.locator("tr")

            if all_rows.count() > 0:
                headers = [
                    clean_text(text)
                    for text in (
                        all_rows.first
                        .locator("th")
                        .all_inner_texts()
                    )
                ]

        if not headers:
            continue

        normalized_headers = {
            normalize_header(header)
            for header in headers
        }

        # Ignore unrelated tables.
        if (
            "document id"
            not in normalized_headers
            or "status"
            not in normalized_headers
        ):
            continue

        print(
            f"Order table headers: {headers}",
            flush=True,
        )

        body_rows = table.locator(
            "tbody tr"
        )

        current_rows: list[
            dict[str, str]
        ] = []

        for row_index in range(
            body_rows.count()
        ):
            row = body_rows.nth(row_index)
            cell_locators = row.locator("td")

            cells: list[str] = []

            for cell_index in range(
                cell_locators.count()
            ):
                try:
                    cells.append(
                        clean_text(
                            cell_locators
                            .nth(cell_index)
                            .inner_text()
                        )
                    )
                except Exception:
                    cells.append("")

            if not any(cells):
                continue

            row_data: dict[str, str] = {}

            for cell_index, value in enumerate(
                cells
            ):
                if cell_index < len(headers):
                    header = headers[cell_index]
                else:
                    header = (
                        f"column_{cell_index + 1}"
                    )

                row_data[header] = value

                if (
                    identify_field(header)
                    == "document_id"
                    and "__detail_href"
                    not in row_data
                ):
                    detail_href = extract_detail_href(
                        cell_locators.nth(
                            cell_index
                        ),
                        allow_any=True,
                    )

                    if detail_href:
                        row_data["__detail_href"] = (
                            detail_href
                        )

            if "__detail_href" not in row_data:
                detail_href = extract_detail_href(
                    row
                )

                if detail_href:
                    row_data["__detail_href"] = (
                        detail_href
                    )

            current_rows.append(row_data)

        if len(current_rows) > len(
            best_rows
        ):
            best_rows = current_rows

    return best_rows


# ============================================================
# ARIA GRID READER
# ============================================================

def read_aria_grids(
    page: PageContext,
) -> list[dict[str, str]]:
    grids = page.locator(
        '[role="grid"]'
    )

    best_rows: list[
        dict[str, str]
    ] = []

    print(
        f"ARIA grids detected: {grids.count()}",
        flush=True,
    )

    for grid_index in range(
        grids.count()
    ):
        grid = grids.nth(grid_index)

        headers = [
            clean_text(text)
            for text in grid.locator(
                '[role="columnheader"]'
            ).all_inner_texts()
        ]

        if not headers:
            continue

        normalized_headers = {
            normalize_header(header)
            for header in headers
        }

        if (
            "document id"
            not in normalized_headers
            or "status"
            not in normalized_headers
        ):
            continue

        row_locators = grid.locator(
            '[role="row"]'
        )

        current_rows: list[
            dict[str, str]
        ] = []

        for row_index in range(
            row_locators.count()
        ):
            row = row_locators.nth(row_index)

            if (
                row.locator(
                    '[role="columnheader"]'
                ).count()
                > 0
            ):
                continue

            cell_locators = row.locator(
                '[role="gridcell"]'
            )

            cells: list[str] = []

            for cell_index in range(
                cell_locators.count()
            ):
                try:
                    cells.append(
                        clean_text(
                            cell_locators
                            .nth(cell_index)
                            .inner_text()
                        )
                    )
                except Exception:
                    cells.append("")

            if not any(cells):
                continue

            row_data: dict[str, str] = {}

            for cell_index, value in enumerate(
                cells
            ):
                if cell_index < len(headers):
                    header = headers[cell_index]
                else:
                    header = (
                        f"column_{cell_index + 1}"
                    )

                row_data[header] = value

                if (
                    identify_field(header)
                    == "document_id"
                    and "__detail_href"
                    not in row_data
                ):
                    detail_href = extract_detail_href(
                        cell_locators.nth(
                            cell_index
                        ),
                        allow_any=True,
                    )

                    if detail_href:
                        row_data["__detail_href"] = (
                            detail_href
                        )

            if "__detail_href" not in row_data:
                detail_href = extract_detail_href(
                    row
                )

                if detail_href:
                    row_data["__detail_href"] = (
                        detail_href
                    )

            current_rows.append(row_data)

        if len(current_rows) > len(
            best_rows
        ):
            best_rows = current_rows

    return best_rows


def read_visible_rows(
    page: PageContext,
) -> list[dict[str, str]]:
    print(
        "Trying to read SPS order rows...",
        flush=True,
    )

    try:
        rows = read_html_tables(page)

        if rows:
            print(
                f"Rows read from HTML table: "
                f"{len(rows)}",
                flush=True,
            )

            return rows

    except Exception as error:
        print(
            f"HTML table reader error: {error}",
            flush=True,
        )

    try:
        rows = read_aria_grids(page)

        if rows:
            print(
                f"Rows read from ARIA grid: "
                f"{len(rows)}",
                flush=True,
            )

            return rows

    except Exception as error:
        print(
            f"ARIA grid reader error: {error}",
            flush=True,
        )

    return []


# ============================================================
# ROW CONVERSION
# ============================================================

def convert_raw_row(
    raw_row: dict[str, str],
) -> Optional[dict[str, str]]:
    converted = {
        "document_type": "",
        "document_id": "",
        "detail_href": "",
        "po_number": "",
        "status": "",
        "sender": "",
        "receiver": "",
        "source_id": "",
        "date": "",
        "alerts": "",
    }

    for header, value in raw_row.items():
        field_name = identify_field(header)

        if field_name in converted:
            converted[field_name] = (
                clean_text(value)
            )

    converted["detail_href"] = clean_text(
        raw_row.get("__detail_href", "")
    )

    converted["document_id"] = (
        normalize_identifier(
            converted["document_id"]
        )
    )

    converted["source_id"] = (
        normalize_identifier(
            converted["source_id"]
        )
    )

    converted["po_number"] = (
        normalize_identifier(
            converted["po_number"]
        )
    )

    converted["status"] = normalize_status(
        converted["status"]
    )

    converted["document_type"] = (
        clean_text(
            converted["document_type"]
        ).lower()
    )

    converted["sender"] = clean_text(
        converted["sender"]
    )

    converted["receiver"] = clean_text(
        converted["receiver"]
    )

    if not converted["document_id"]:
        combined_text = " | ".join(
            clean_text(value)
            for value in raw_row.values()
        )

        document_match = re.search(
            r"\b[A-Z0-9]{7,20}\b",
            combined_text,
            flags=re.IGNORECASE,
        )

        if document_match:
            converted["document_id"] = (
                normalize_identifier(
                    document_match.group()
                )
            )

    if not converted["document_id"]:
        return None

    return converted


# ============================================================
# PAGINATION INFORMATION
# ============================================================

def get_current_page_number(
    page: PageContext,
) -> int:
    body_text = get_body_text(page)

    viewing_match = re.search(
        r"\bviewing\s+(\d+)\s*-\s*"
        r"(\d+)\s+of\s+(\d+)\b",
        body_text,
        flags=re.IGNORECASE,
    )

    if viewing_match:
        start = int(
            viewing_match.group(1)
        )

        end = int(
            viewing_match.group(2)
        )

        page_size = max(
            1,
            end - start + 1,
        )

        return (
            (start - 1)
            // page_size
        ) + 1

    page_inputs = page.locator(
        'input[type="number"], '
        'input[aria-label*="page" i], '
        'input[title*="page" i]'
    )

    for index in range(
        page_inputs.count()
    ):
        candidate = page_inputs.nth(index)

        try:
            if not candidate.is_visible():
                continue

            value = candidate.input_value()

            if value.isdigit():
                return int(value)

        except Exception:
            continue

    page_matches = re.findall(
        r"\bpage\s+(\d+)\s+of\s+\d+\b",
        body_text,
        flags=re.IGNORECASE,
    )

    if page_matches:
        try:
            return int(page_matches[-1])
        except ValueError:
            pass

    return 1


def get_total_pages(
    page: PageContext,
) -> Optional[int]:
    body_text = get_body_text(page)

    matches = re.findall(
        r"\b\d+\s+of\s+(\d+)\b",
        body_text,
        flags=re.IGNORECASE,
    )

    if matches:
        try:
            return int(matches[-1])
        except ValueError:
            pass

    viewing_match = re.search(
        r"\bviewing\s+(\d+)\s*-\s*"
        r"(\d+)\s+of\s+(\d+)\b",
        body_text,
        flags=re.IGNORECASE,
    )

    if viewing_match:
        start = int(
            viewing_match.group(1)
        )

        end = int(
            viewing_match.group(2)
        )

        total_items = int(
            viewing_match.group(3)
        )

        page_size = max(
            1,
            end - start + 1,
        )

        return (
            total_items
            + page_size
            - 1
        ) // page_size

    return None


def get_page_signature(
    rows: list[dict[str, str]],
) -> str:
    if not rows:
        return "EMPTY"

    document_ids: list[str] = []

    for row in rows:
        converted = convert_raw_row(row)

        if converted:
            document_ids.append(
                converted["document_id"]
            )

    if document_ids:
        return (
            f"{len(rows)}::"
            f"{document_ids[0]}::"
            f"{document_ids[-1]}"
        )

    return str(rows)


# ============================================================
# NEXT PAGE BUTTON
# ============================================================

def locator_is_disabled(
    locator: Locator,
) -> bool:
    try:
        if locator.is_disabled():
            return True
    except Exception:
        pass

    disabled = locator.get_attribute(
        "disabled"
    )

    aria_disabled = locator.get_attribute(
        "aria-disabled"
    )

    class_name = clean_text(
        locator.get_attribute("class")
    ).lower()

    return (
        disabled is not None
        or aria_disabled == "true"
        or "disabled" in class_name
    )


def score_next_button(
    candidate: Locator,
) -> Optional[tuple[int, float, float, Locator]]:
    try:
        if not candidate.is_visible():
            return None

        box = candidate.bounding_box()

        if not box:
            return None

        text = clean_text(
            candidate.inner_text()
        )

        attributes: list[str] = []

        for attribute in [
            "aria-label",
            "title",
            "class",
            "data-testid",
            "id",
            "name",
        ]:
            attributes.append(
                clean_text(
                    candidate.get_attribute(
                        attribute
                    )
                )
            )

        html = clean_text(
            candidate.inner_html()
        )

        marker = " ".join(
            [text, html, *attributes]
        ).lower()

        if any(
            blocked in marker
            for blocked in [
                "calendar",
                "datepicker",
                "date-picker",
                "date picker",
                "next month",
                "previous month",
                "customdate",
            ]
        ):
            return None

        looks_like_next = (
            text in {
                ">",
                "\u203a",
                "\xbb",
                "\u00e2\u20ac\u00ba",
                "\u00c2\u00bb",
            }
            or "next" in marker
            or "chevron-right" in marker
            or "arrow-right" in marker
            or "angle-right" in marker
        )

        if not looks_like_next:
            return None

        score = 0

        if text in {
            ">",
            "\u203a",
            "\xbb",
            "\u00e2\u20ac\u00ba",
            "\u00c2\u00bb",
        }:
            score += 40

        if "pagination" in marker:
            score += 30

        if "page" in marker:
            score += 20

        if (
            "chevron-right" in marker
            or "arrow-right" in marker
            or "angle-right" in marker
        ):
            score += 20

        if "next" in marker:
            score += 10

        return (
            score,
            float(box["x"]),
            float(box["y"]),
            candidate,
        )

    except Exception:
        return None


def find_next_button(
    page: PageContext,
) -> Optional[Locator]:
    selectors = [
        'button[aria-label*="next" i]',
        'a[aria-label*="next" i]',
        '[role="button"][aria-label*="next" i]',
        'button[title*="next" i]',
        'a[title*="next" i]',
        '[class*="next" i]',
        'button:has-text("›")',
        'a:has-text("›")',
        'button:has-text(">")',
        'a:has-text(">")',
    ]

    visible_candidates: list[
        tuple[int, float, float, Locator]
    ] = []

    for selector in selectors:
        try:
            locator = page.locator(selector)

            for index in range(
                locator.count() - 1,
                -1,
                -1,
            ):
                candidate = locator.nth(index)

                scored_candidate = score_next_button(
                    candidate
                )

                if scored_candidate:
                    visible_candidates.append(
                        scored_candidate
                    )

        except Exception:
            continue

    # SPS bottom-right pagination fallback.
    candidates = page.locator(
        "button, a, [role='button']"
    )

    for index in range(
        candidates.count()
    ):
        candidate = candidates.nth(index)

        try:
            scored_candidate = score_next_button(
                candidate
            )

            if scored_candidate:
                visible_candidates.append(
                    scored_candidate
                )

            continue

            if not candidate.is_visible():
                continue

            box = candidate.bounding_box()

            if not box:
                continue

            text = clean_text(
                candidate.inner_text()
            )

            aria_label = clean_text(
                candidate.get_attribute(
                    "aria-label"
                )
            ).lower()

            title = clean_text(
                candidate.get_attribute(
                    "title"
                )
            ).lower()

            class_name = clean_text(
                candidate.get_attribute(
                    "class"
                )
            ).lower()

            html = clean_text(
                candidate.inner_html()
            ).lower()

            looks_like_next = (
                text in {">", "›", "»"}
                or "next" in aria_label
                or "next" in title
                or "next" in class_name
                or "chevron-right" in html
                or "arrow-right" in html
                or "angle-right" in html
            )

            if looks_like_next:
                visible_candidates.append(
                    (
                        box["x"],
                        candidate,
                    )
                )

        except Exception:
            continue

    if not visible_candidates:
        return None

    visible_candidates.sort(
        key=lambda item: (
            item[0],
            item[1],
            item[2],
        ),
        reverse=True,
    )

    return visible_candidates[0][3]


def move_to_next_page(
    page: PageContext,
    debug_page: Page,
    old_signature: str,
    old_page_number: int,
) -> bool:
    total_pages = get_total_pages(page)

    if (
        total_pages is not None
        and old_page_number >= total_pages
    ):
        print(
            "Reached the final SPS page.",
            flush=True,
        )

        return False

    print(
        "Looking for the Next page arrow...",
        flush=True,
    )

    next_button = find_next_button(page)

    if next_button is None:
        save_debug_files(
            debug_page,
            "next_button_not_found",
            page,
        )

        raise RuntimeError(
            "The SPS Next page arrow could not be found."
        )

    if locator_is_disabled(next_button):
        print(
            "The SPS Next page arrow is disabled.",
            flush=True,
        )

        return False

    try:
        next_button.scroll_into_view_if_needed(
            timeout=5_000
        )
    except Exception:
        pass

    print(
        "Clicking the Next page arrow...",
        flush=True,
    )

    try:
        next_button.click(
            timeout=15_000
        )
    except Exception:
        save_debug_files(
            debug_page,
            "next_button_click_failed",
            page,
        )

        raise

    debug_page.wait_for_timeout(2_000)

    for attempt in range(30):
        new_rows = read_visible_rows(page)

        new_signature = get_page_signature(
            new_rows
        )

        new_page_number = (
            get_current_page_number(page)
        )

        if (
            new_page_number > old_page_number
            or new_signature != old_signature
        ):
            print(
                f"Moved to SPS page "
                f"{new_page_number}.",
                flush=True,
            )

            return True

        print(
            f"Waiting for next page "
            f"({attempt + 1}/30)...",
            flush=True,
        )

        debug_page.wait_for_timeout(500)

    save_debug_files(
        debug_page,
        "next_page_did_not_change",
        page,
    )

    raise RuntimeError(
        "The SPS Next arrow was clicked, but "
        "the order table did not change."
    )


# ============================================================
# SCAN ALL PAGES
# ============================================================

def scan_all_new_sps_orders(
    page: Page,
) -> tuple[
    list[dict[str, str]],
    dict[str, int],
]:
    transactions_context = open_transactions_page(
        page
    )

    new_orders: dict[
        str,
        dict[str, str]
    ] = {}

    seen_signatures: set[str] = set()

    pages_scanned = 0
    rows_scanned = 0
    open_rows_ignored = 0
    other_rows_ignored = 0
    non_order_rows_ignored = 0

    while pages_scanned < MAXIMUM_PAGES:
        current_page = (
            get_current_page_number(
                transactions_context
            )
        )

        total_pages = get_total_pages(
            transactions_context
        )

        print(
            "",
            flush=True,
        )

        print(
            f"Scanning SPS page {current_page} "
            f"of {total_pages or '?'}...",
            flush=True,
        )

        raw_rows = read_visible_rows(
            transactions_context
        )

        print(
            f"Rows found on current page: "
            f"{len(raw_rows)}",
            flush=True,
        )

        if not raw_rows:
            save_debug_files(
                page,
                "no_rows_found",
                transactions_context,
            )

            raise RuntimeError(
                "The SPS Transactions List opened, "
                "but no order rows could be read."
            )

        signature = get_page_signature(
            raw_rows
        )

        if signature in seen_signatures:
            save_debug_files(
                page,
                "repeated_page",
                transactions_context,
            )

            raise RuntimeError(
                "SPS repeated a previously scanned page."
            )

        seen_signatures.add(signature)

        pages_scanned += 1

        new_on_page = 0

        for raw_row in raw_rows:
            rows_scanned += 1

            order = convert_raw_row(
                raw_row
            )

            if order is None:
                other_rows_ignored += 1
                continue

            document_type = (
                order["document_type"]
            )

            sps_status = order["status"]

            if (
                document_type
                and document_type != "order"
            ):
                non_order_rows_ignored += 1
                continue

            # Only import SPS rows marked New.
            if sps_status != "new":
                if sps_status == "open":
                    open_rows_ignored += 1
                    continue
                else:
                    other_rows_ignored += 1
                    continue

            document_id = order[
                "document_id"
            ]

            new_orders[
                document_id
            ] = order

            new_on_page += 1

        print(
            f"New orders found on this page: "
            f"{new_on_page}",
            flush=True,
        )

        print(
            f"Total New orders found so far: "
            f"{len(new_orders)}",
            flush=True,
        )

        if pages_scanned >= MAXIMUM_PAGES:
            print(
                f"Reached the configured SPS scan "
                f"limit of {MAXIMUM_PAGES} pages.",
                flush=True,
            )

            break

        moved = move_to_next_page(
            transactions_context,
            page,
            signature,
            current_page,
        )

        if not moved:
            break

    print(
        "",
        flush=True,
    )

    print(
        "Finished scanning SPS.",
        flush=True,
    )

    print(
        f"Pages scanned: {pages_scanned}",
        flush=True,
    )

    print(
        f"Rows scanned: {rows_scanned}",
        flush=True,
    )

    print(
        f"New orders found: {len(new_orders)}",
        flush=True,
    )

    return (
        list(new_orders.values()),
        {
            "pages_scanned": pages_scanned,
            "rows_scanned": rows_scanned,
            "new_rows_found": len(new_orders),
            "open_rows_ignored": open_rows_ignored,
            "other_rows_ignored": other_rows_ignored,
            "non_order_rows_ignored": (
                non_order_rows_ignored
            ),
        },
    )


# ============================================================
# SPS DETAIL ENRICHMENT
# ============================================================

DETAIL_FIELDS = (
    "po_date",
    "requested_ship_date",
    "requested_delivery_date",
    "cancel_date",
    "destination_name",
    "destination_address",
    "total_units",
    "item_description",
)

SPS_DETAIL_READY_TOKENS = (
    "ship to",
    "po date",
    "order date",
    "requested delivery date",
    "requested ship date",
    "cancel date",
    "item detail",
    "total qty",
    "total quantity",
    "line",
)


def safe_debug_name(value: str) -> str:
    safe_value = re.sub(
        r"[^0-9A-Za-z_-]+",
        "_",
        clean_text(value),
    ).strip("_")

    return safe_value or "sps_order"


def detail_text_has_content(text: str) -> bool:
    normalized = clean_text(text).lower()

    if len(normalized) < 200:
        return False

    return any(
        token in normalized
        for token in SPS_DETAIL_READY_TOKENS
    )


def wait_for_sps_detail_ready(detail: Page) -> None:
    try:
        detail.wait_for_load_state(
            "networkidle",
            timeout=15_000,
        )
    except PlaywrightTimeoutError:
        pass

    try:
        detail.wait_for_function(
            """
            (tokens) => {
                const body =
                    (document.body?.innerText || '')
                        .toLowerCase();
                if (body.length < 200) {
                    return false;
                }
                return tokens.some(
                    (token) => body.includes(token)
                );
            }
            """,
            SPS_DETAIL_READY_TOKENS,
            timeout=25_000,
        )
    except Exception:
        # Some orders render more slowly or in variant layouts.
        # Callers still validate parsed content and retry safely.
        pass


def capture_sps_detail_data_with_retries(
    detail: Page,
    order: dict[str, str],
    label: str,
) -> tuple[dict[str, Any], str]:
    last_text = ""
    merged_data: dict[str, Any] = {}

    for attempt in range(1, 4):
        if attempt > 1:
            print(
                f"Retrying SPS detail capture for {label} "
                f"({attempt}/3)...",
                flush=True,
            )
            detail.reload(
                wait_until="domcontentloaded",
                timeout=PAGE_TIMEOUT_MS,
            )

        wait_for_page(detail)
        wait_for_sps_detail_ready(detail)
        detail.wait_for_timeout(1_500)

        retailer = get_order_retailer(order)
        po_number = (
            get_order_po_number(order)
            or clean_text(order.get("source_id", ""))
        )
        saved_document = save_page_document(
            detail,
            retailer,
            po_number,
        )
        if saved_document:
            order["original_document_path"] = saved_document
            order["original_document_type"] = (
                mime_type_for_path(saved_document)
            )

        text = get_sps_full_page_text(detail)
        last_text = text
        save_detail_text(label, text)

        parsed = parse_sps_order_text(text)
        fallback_data = extract_sps_html_fallbacks(
            detail
        )
        merged_data = merge_sps_fallback_data(
            parsed,
            fallback_data,
        )

        if not merged_data.get("po_number"):
            merged_data["po_number"] = (
                get_order_po_number(order)
            )

        if not merged_data.get("partner"):
            merged_data["partner"] = order.get(
                "sender",
                "",
            )

        if (
            detail_text_has_content(text)
            and any(
                clean_text(merged_data.get(field, ""))
                for field in DETAIL_FIELDS
            )
        ):
            return merged_data, text

    return merged_data, last_text


def normalize_detail_url(href: str) -> str:
    href = clean_text(href)

    if not href:
        return ""

    if href.startswith("http://") or href.startswith(
        "https://"
    ):
        return href

    if href.startswith("//"):
        return "https:" + href

    if href.startswith("#"):
        return (
            SPS_TRANSACTIONS_URL.rstrip("/")
            + "/"
            + href
        )

    return urljoin(
        "https://commerce.spscommerce.com",
        href,
    )


def get_order_detail_url(
    order: dict[str, str],
) -> str:
    detail_url = normalize_detail_url(
        order.get("detail_href", "")
    )

    if detail_url:
        return detail_url

    document_id = order.get("document_id", "")

    if not document_id:
        return ""

    return (
        "https://commerce.spscommerce.com"
        "/fulfillment/transactions/document/"
        + document_id
    )


def order_has_detail_data(
    order: dict[str, str],
) -> bool:
    return any(
        clean_text(order.get(field, ""))
        for field in DETAIL_FIELDS
    )


def apply_detail_data_to_order(
    order: dict[str, str],
    data: dict[str, Any],
) -> None:
    for field in DETAIL_FIELDS:
        value = clean_text(data.get(field, ""))

        if value:
            order[field] = value

    partner = clean_text(
        data.get("partner", "")
    )

    if partner:
        order["partner"] = partner

        if not clean_text(order.get("sender", "")):
            order["sender"] = partner

    retailer = clean_text(
        data.get("retailer", "")
    )

    if retailer and retailer.upper() != "SPS":
        order["retailer"] = retailer

    parsed_po_number = normalize_identifier(
        data.get("po_number", "")
    )

    if parsed_po_number:
        order["po_number"] = parsed_po_number

        if (
            not clean_text(order.get("source_id", ""))
            or order.get("source_id")
            == order.get("document_id")
        ):
            order["source_id"] = parsed_po_number

    if clean_text(
        order.get("requested_ship_date", "")
    ):
        order["ship_not_before"] = order[
            "requested_ship_date"
        ]

    if clean_text(order.get("cancel_date", "")):
        order["ship_no_later_than"] = order[
            "cancel_date"
        ]

    if clean_text(
        order.get("requested_delivery_date", "")
    ):
        order["must_arrive_by"] = order[
            "requested_delivery_date"
        ]


def save_detail_text(
    label: str,
    text: str,
) -> None:
    SPS_DETAIL_TEXT_FOLDER.mkdir(
        parents=True,
        exist_ok=True,
    )

    text_path = (
        SPS_DETAIL_TEXT_FOLDER
        / f"{safe_debug_name(label)}.txt"
    )

    text_path.write_text(
        text,
        encoding="utf-8",
        errors="ignore",
    )


def enrich_order_from_detail_page(
    page: Page,
    order: dict[str, str],
) -> bool:
    detail_url = get_order_detail_url(order)
    label = (
        order.get("source_id")
        or order.get("document_id")
        or "SPS order"
    )

    if not detail_url:
        print(
            f"No SPS detail URL found for {label}.",
            flush=True,
        )
        return False

    print(
        f"Opening SPS order detail for {label}...",
        flush=True,
    )

    detail = page.context.new_page()
    detail.set_default_timeout(
        PAGE_TIMEOUT_MS
    )

    try:
        detail.goto(
            detail_url,
            wait_until="domcontentloaded",
            timeout=PAGE_TIMEOUT_MS,
        )

        data, _ = capture_sps_detail_data_with_retries(
            detail,
            order,
            safe_debug_name(label),
        )

        before_has_details = order_has_detail_data(
            order
        )

        apply_detail_data_to_order(
            order,
            data,
        )

        after_has_details = order_has_detail_data(
            order
        )

        if after_has_details:
            status = (
                "updated"
                if before_has_details
                else "captured"
            )
            print(
                f"SPS detail fields {status} for "
                f"{get_order_po_number(order)}.",
                flush=True,
            )
            return True

        print(
            f"SPS detail page opened for {label}, "
            "but no detail fields were captured.",
            flush=True,
        )

        save_debug_files(
            detail,
            "detail_fields_not_found_"
            + safe_debug_name(label),
        )

        return False

    except Exception as error:
        print(
            f"Could not capture SPS details for "
            f"{label}: {error}",
            flush=True,
        )

        try:
            save_debug_files(
                detail,
                "detail_capture_failed_"
                + safe_debug_name(label),
            )
        except Exception:
            pass

        return False

    finally:
        detail.close()


def enrich_new_sps_orders(
    page: Page,
    orders: list[dict[str, str]],
) -> int:
    if not orders:
        return 0

    print(
        "",
        flush=True,
    )

    print(
        f"Capturing SPS detail pages for "
        f"{len(orders)} New order(s)...",
        flush=True,
    )

    details_captured = 0

    for order in orders:
        if enrich_order_from_detail_page(
            page,
            order,
        ):
            details_captured += 1

    print(
        f"SPS detail pages captured: "
        f"{details_captured}",
        flush=True,
    )

    return details_captured


# ============================================================
# RETAILER MAPPING
# ============================================================

def map_retailer(sender: str) -> str:
    normalized = clean_text(
        sender
    ).upper()

    mappings = {
        "LOBLAWS INC": "Loblaws",
        "LOBLAWS": "Loblaws",
        "COSTCO CANADA": "Costco Canada",
        "COSTCO WHOLESALE CANADA": (
            "Costco Canada"
        ),
        "WALMART CANADA": "Walmart",
        "WAL-MART CANADA": "Walmart",
        "DOLLAR TREE CANADA": (
            "Dollar Tree Canada"
        ),
    }

    return mappings.get(
        normalized,
        clean_text(sender) or "SPS",
    )


# ============================================================
# DUPLICATE PROTECTION
# ============================================================

def document_already_imported(
    connection: sqlite3.Connection,
    document_id: str,
) -> bool:
    row = connection.execute(
        """
        SELECT id
        FROM sps_imported_documents
        WHERE document_id = ?
        LIMIT 1
        """,
        (document_id,),
    ).fetchone()

    return row is not None


def record_imported_document(
    connection: sqlite3.Connection,
    order: dict[str, str],
    imported_at: str,
) -> None:
    connection.execute(
        """
        INSERT OR IGNORE INTO sps_imported_documents (
            document_id,
            source_id,
            sender,
            receiver,
            document_date,
            imported_at
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            order["document_id"],
            order["source_id"],
            order["sender"],
            order["receiver"],
            order["date"],
            imported_at,
        ),
    )


# ============================================================
# INSERT INTO YOUR APPOINTMENTS TABLE
# ============================================================

def get_order_po_number(
    order: dict[str, str],
) -> str:
    # SPS Source ID is normally the actual customer PO.
    # If empty, use SPS Document ID temporarily.
    return (
        order.get("source_id", "")
        or order.get("po_number", "")
        or order.get("document_id", "")
    )


def get_order_retailer(
    order: dict[str, str],
) -> str:
    return (
        clean_text(order.get("retailer", ""))
        or map_retailer(
            order.get("partner", "")
            or order.get("sender", "")
        )
    )


def build_detail_column_values(
    order: dict[str, str],
) -> dict[str, str]:
    requested_ship_date = clean_text(
        order.get("requested_ship_date", "")
    )
    requested_delivery_date = clean_text(
        order.get("requested_delivery_date", "")
    )
    cancel_date = clean_text(
        order.get("cancel_date", "")
    )

    return {
        "po_date": clean_text(
            order.get("po_date", "")
        ),
        "requested_ship_date": (
            requested_ship_date
        ),
        "requested_delivery_date": (
            requested_delivery_date
        ),
        "cancel_date": cancel_date,
        "destination_name": clean_text(
            order.get("destination_name", "")
        ),
        "destination_address": clean_text(
            order.get("destination_address", "")
        ),
        "total_units": clean_text(
            order.get("total_units", "")
        ),
        "item_description": clean_text(
            order.get("item_description", "")
        ),
        "must_arrive_by": clean_text(
            order.get("must_arrive_by", "")
        )
        or requested_delivery_date,
        "ship_not_before": clean_text(
            order.get("ship_not_before", "")
        )
        or requested_ship_date,
        "ship_no_later_than": clean_text(
            order.get("ship_no_later_than", "")
        )
        or cancel_date,
        "partner": clean_text(
            order.get("partner", "")
        )
        or clean_text(order.get("sender", "")),
    }


def update_existing_appointment_details(
    connection: sqlite3.Connection,
    retailer: str,
    po_number: str,
    order: dict[str, str],
    updated_at: str,
) -> bool:
    row = connection.execute(
        """
        SELECT *
        FROM appointments
        WHERE retailer = ?
          AND po_number = ?
          AND COALESCE(status, '') NOT IN ('Deleted')
        ORDER BY id DESC
        LIMIT 1
        """,
        (
            retailer,
            po_number,
        ),
    ).fetchone()

    if row is None:
        return False

    detail_values = build_detail_column_values(
        order
    )

    updates: dict[str, str] = {}

    for column, value in detail_values.items():
        if (
            value
            and not clean_text(row[column])
        ):
            updates[column] = value

    source_updates = {
        "source": "SPS",
        "source_document_id": clean_text(
            order.get("document_id", "")
        ),
        "source_id": clean_text(
            order.get("source_id", "")
        ),
        "source_status": "New",
        "sender": clean_text(
            order.get("sender", "")
        ),
        "receiver": clean_text(
            order.get("receiver", "")
        ),
        "document_type": clean_text(
            order.get("document_type", "")
        )
        or "Order",
        "imported_at": updated_at,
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

    for column, value in source_updates.items():
        if (
            value
            and not clean_text(row[column])
        ):
            updates[column] = value

    if not updates:
        return False

    updates["last_updated"] = updated_at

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
    retailer = get_order_retailer(order)

    po_number = get_order_po_number(order)
    detail_values = build_detail_column_values(
        order
    )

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
        VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        """,
        (
            retailer,
            po_number,
            "",
            "",
            "",
            None,
            "Waiting for Appointment",
            "Imported from SPS New Orders",
            imported_at,

            detail_values["po_date"]
            or order["date"],
            detail_values["ship_not_before"],
            detail_values["ship_no_later_than"],
            detail_values["must_arrive_by"],
            detail_values["destination_name"],
            detail_values["destination_address"],
            detail_values["total_units"],
            "SPS",
            detail_values["partner"],
            detail_values["requested_ship_date"],
            detail_values[
                "requested_delivery_date"
            ],
            detail_values["cancel_date"],
            detail_values["item_description"],

            "SPS",
            order["document_id"],
            order["source_id"],
            "New",
            order["sender"],
            order["receiver"],
            order["document_type"] or "Order",
            imported_at,
            clean_text(
                order.get("original_document_path", "")
            ),
            clean_text(
                order.get("original_document_type", "")
            )
            or mime_type_for_path(
                clean_text(
                    order.get("original_document_path", "")
                )
            ),
        ),
    )

    record_po_history(
        connection,
        retailer,
        po_number,
        source="SPS",
        source_document_id=order["document_id"],
        action="imported",
        notes="Imported from SPS New Orders.",
        recorded_at=imported_at,
    )


def save_new_orders(
    orders: list[dict[str, str]],
    restore_deleted: bool = False,
) -> dict[str, Any]:
    imported = 0
    already_imported = 0
    details_updated = 0
    deleted_conflicts = []

    imported_at = current_timestamp()

    with get_database_connection() as connection:
        connection.execute(
            "BEGIN IMMEDIATE"
        )

        for order in orders:
            document_id = order[
                "document_id"
            ]

            retailer = get_order_retailer(
                order
            )

            po_number = get_order_po_number(
                order
            )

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
                record_imported_document(
                    connection,
                    order,
                    imported_at,
                )
                continue

            if (
                po_status == "deleted"
                and not restore_deleted
            ):
                deleted_conflicts.append({
                    "retailer": retailer,
                    "po_number": po_number,
                    "document_id": document_id,
                })
                continue

            if (
                po_status != "deleted"
                and document_already_imported(
                    connection,
                    document_id,
                )
            ):
                already_imported += 1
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

                record_imported_document(
                    connection,
                    order,
                    imported_at,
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
        "deleted_conflicts_count": len(
            deleted_conflicts
        ),
    }


# ============================================================
# MAIN SYNC
# ============================================================

def sync_sps_new_orders(
    restore_deleted: bool = False,
) -> dict[str, Any]:
    initialize_database()

    print(
        "",
        flush=True,
    )

    print(
        "=" * 70,
        flush=True,
    )

    print(
        "STARTING SPS NEW ORDER SYNC",
        flush=True,
    )

    print(
        "=" * 70,
        flush=True,
    )

    with sync_playwright() as playwright:
        context = (
            playwright.chromium
            .launch_persistent_context(
                user_data_dir=str(
                    SPS_PROFILE_FOLDER
                ),
                headless=HEADLESS,
                viewport={
                    "width": 1600,
                    "height": 1000,
                },
                accept_downloads=True,
                args=[
                    "--start-maximized",
                    "--disable-blink-features="
                    "AutomationControlled",
                ],
            )
        )

        page = (
            context.pages[0]
            if context.pages
            else context.new_page()
        )

        page.set_default_timeout(
            PAGE_TIMEOUT_MS
        )

        try:
            new_orders, scan_stats = (
                scan_all_new_sps_orders(page)
            )

            details_captured = enrich_new_sps_orders(
                page,
                new_orders,
            )

            print(
                "Saving New SPS orders...",
                flush=True,
            )

            save_stats = save_new_orders(
                new_orders,
                restore_deleted=restore_deleted,
            )

            print(
                f"Orders imported: "
                f"{save_stats['imported']}",
                flush=True,
            )

            print(
                f"Orders already imported: "
                f"{save_stats['already_imported']}",
                flush=True,
            )

            print(
                f"Existing orders filled with details: "
                f"{save_stats['details_updated']}",
                flush=True,
            )

            return {
                "success": True,
                "message": (
                    "SPS New Orders sync completed."
                ),
                "pages_scanned": scan_stats[
                    "pages_scanned"
                ],
                "rows_scanned": scan_stats[
                    "rows_scanned"
                ],
                "new_rows_found": scan_stats[
                    "new_rows_found"
                ],
                "new_orders_imported": save_stats[
                    "imported"
                ],
                "already_imported": save_stats[
                    "already_imported"
                ],
                "details_captured": (
                    details_captured
                ),
                "details_updated": save_stats[
                    "details_updated"
                ],
                "deleted_conflicts": save_stats[
                    "deleted_conflicts"
                ],
                "deleted_conflicts_count": save_stats[
                    "deleted_conflicts_count"
                ],
                "requires_confirmation": (
                    save_stats[
                        "deleted_conflicts_count"
                    ]
                    > 0
                    and not restore_deleted
                ),
                "open_rows_ignored": scan_stats[
                    "open_rows_ignored"
                ],
                "other_rows_ignored": scan_stats[
                    "other_rows_ignored"
                ],
                "non_order_rows_ignored": (
                    scan_stats[
                        "non_order_rows_ignored"
                    ]
                ),
            }

        except Exception as error:
            login_required = False
            login_url = ""

            try:
                login_required = is_login_page(page)
                login_url = page.url if login_required else ""
            except Exception:
                login_required = False
                login_url = ""

            print(
                "",
                flush=True,
            )

            print(
                f"SPS sync failed: {error}",
                flush=True,
            )

            logger.exception(
                "SPS New Orders sync failed"
            )

            save_debug_files(
                page,
                "sync_failed",
            )

            return {
                "success": False,
                "message": str(error),
                "login_required": login_required,
                "login_url": login_url,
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
                "open_rows_ignored": 0,
                "other_rows_ignored": 0,
                "non_order_rows_ignored": 0,
            }

        finally:
            context.close()


# ============================================================
# FLASK API ROUTE
# ============================================================

@sps_blueprint.route(
    "/api/sync-sps",
    methods=["POST"],
)
def sync_sps_route():
    payload = request.get_json(
        silent=True
    ) or {}

    restore_deleted = bool(
        payload.get(
            "restore_deleted",
            False,
        )
    )

    result = sync_sps_new_orders(
        restore_deleted=restore_deleted,
    )

    status_code = (
        200
        if result["success"]
        else 500
    )

    return jsonify(result), status_code


# ============================================================
# DIRECT TEST
# ============================================================

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format=(
            "%(asctime)s | "
            "%(levelname)s | "
            "%(message)s"
        ),
    )

    result = sync_sps_new_orders()

    print(result)
