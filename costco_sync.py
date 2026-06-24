import logging
import os
import re
import sqlite3
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Blueprint, jsonify
from playwright.sync_api import (
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from import_history import record_po_history


BASE_FOLDER = Path(__file__).resolve().parent

DATABASE_PATH = Path(
    os.getenv(
        "DATABASE_PATH",
        str(BASE_FOLDER / "orders.db"),
    )
)

COSTCO_PROFILE_FOLDER = Path(
    os.getenv(
        "COSTCO_PROFILE_FOLDER",
        str(BASE_FOLDER / "costco_browser_profile"),
    )
)

COSTCO_DEBUG_FOLDER = BASE_FOLDER / "costco_debug"

COSTCO_LOGIN_URL = os.getenv(
    "COSTCO_LOGIN_URL",
    "https://appointments.cwtraffic.com/apex/f?p=201:1001::::::",
)
COSTCO_MY_APPOINTMENTS_URL = os.getenv(
    "COSTCO_MY_APPOINTMENTS_URL",
    "https://appointments.cwtraffic.com/apex/f?p=201:457::::::",
)

COSTCO_RETAILER = os.getenv(
    "COSTCO_RETAILER",
    "Costco Canada",
)
COSTCO_WAITING_STATUS = os.getenv(
    "COSTCO_WAITING_STATUS",
    "Waiting for Appointment",
)
COSTCO_SCHEDULED_STATUS = os.getenv(
    "COSTCO_SCHEDULED_STATUS",
    "Scheduled",
)

COSTCO_PAGE_TIMEOUT_MS = int(
    os.getenv("COSTCO_PAGE_TIMEOUT_MS", "60000")
)
COSTCO_HEADLESS = (
    os.getenv("COSTCO_HEADLESS", "false").lower() == "true"
)
COSTCO_DATA_WAIT_MS = int(
    os.getenv("COSTCO_DATA_WAIT_MS", "12000")
)
COSTCO_AUTO_LOGIN = (
    os.getenv("COSTCO_AUTO_LOGIN", "true").lower() == "true"
)
COSTCO_LOGIN_WAIT_SECONDS = int(
    os.getenv("COSTCO_LOGIN_WAIT_SECONDS", "600")
)
COSTCO_LOGIN_MAX_ATTEMPTS = int(
    os.getenv("COSTCO_LOGIN_MAX_ATTEMPTS", "4")
)
COSTCO_SECRETS_PATH = Path(
    os.getenv(
        "COSTCO_SECRETS_PATH",
        str(BASE_FOLDER / "costco_secrets.json"),
    )
)

COSTCO_LOGIN_USERNAME = os.getenv(
    "COSTCO_LOGIN_USERNAME",
    "",
)
COSTCO_LOGIN_PASSWORD = os.getenv(
    "COSTCO_LOGIN_PASSWORD",
    "",
)

logger = logging.getLogger(__name__)
costco_blueprint = Blueprint("costco", __name__)


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    text = text.replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_po_number(value: Any) -> str:
    return re.sub(r"\s+", "", clean_text(value)).upper()


def current_timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_costco_credentials() -> tuple[str, str]:
    username = clean_text(COSTCO_LOGIN_USERNAME)
    password = clean_text(COSTCO_LOGIN_PASSWORD)
    if username and password:
        return username, password

    if not COSTCO_SECRETS_PATH.exists():
        return username, password

    try:
        payload = json.loads(
            COSTCO_SECRETS_PATH.read_text(encoding="utf-8")
        )
    except Exception:
        return username, password

    if not isinstance(payload, dict):
        return username, password

    file_username = clean_text(payload.get("username", ""))
    file_password = clean_text(payload.get("password", ""))

    return (
        username or file_username,
        password or file_password,
    )


def get_database_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


def save_debug_files(page: Page, filename: str) -> None:
    COSTCO_DEBUG_FOLDER.mkdir(parents=True, exist_ok=True)
    screenshot_path = COSTCO_DEBUG_FOLDER / f"{filename}.png"
    html_path = COSTCO_DEBUG_FOLDER / f"{filename}.html"

    try:
        page.screenshot(path=str(screenshot_path), full_page=True)
        print(f"Saved debug screenshot: {screenshot_path}", flush=True)
    except Exception as error:
        print(f"Could not save screenshot: {error}", flush=True)

    try:
        html_path.write_text(page.content(), encoding="utf-8")
        print(f"Saved debug HTML: {html_path}", flush=True)
    except Exception as error:
        print(f"Could not save debug HTML: {error}", flush=True)


def is_login_page(page: Page) -> bool:
    url = clean_text(page.url).lower()
    if "f?p=201:1001" in url:
        return True

    try:
        return (
            page.locator("#P1001_USERNAME").count() > 0
            and page.locator("#P1001_PASSWORD").count() > 0
        )
    except Exception:
        return False


def has_costco_session_nav(page: Page) -> bool:
    try:
        return (
            page.locator('a[href*="T_MYAPPOINTMENTS"]').count() > 0
            or page.locator('a[href*="logOutCostco"]').count() > 0
        )
    except Exception:
        return False


def costco_session_page_url(
    page: Page,
    page_id: str,
) -> str:
    current = clean_text(page.url)
    match = re.search(
        r"f\?p=(?P<app>\d+):(?P<page>\d+):(?P<session>\d+)",
        current,
        flags=re.IGNORECASE,
    )
    if not match:
        return COSTCO_MY_APPOINTMENTS_URL
    app_id = match.group("app")
    session_id = match.group("session")
    return (
        "https://appointments.cwtraffic.com/apex/f?"
        f"p={app_id}:{page_id}:{session_id}:::::"
    )


def parse_costco_datetime(value: str) -> tuple[str, str]:
    text = clean_text(value)
    if not text:
        return "", ""

    for fmt in ("%m/%d/%y %H:%M", "%m/%d/%Y %H:%M"):
        try:
            parsed = datetime.strptime(text, fmt)
            return (
                parsed.strftime("%Y-%m-%d"),
                parsed.strftime("%H:%M"),
            )
        except ValueError:
            continue
    return "", ""


def split_po_tokens(value: str) -> list[str]:
    text = clean_text(value)
    if not text:
        return []
    tokens = re.split(r"[,\s/;]+", text)
    out: list[str] = []
    for token in tokens:
        token = token.strip()
        if token.isdigit():
            out.append(token)
    return out


def is_waiting_status(value: Any) -> bool:
    # Accept common variants users may type manually in the dashboard,
    # e.g. "Waiting Appointment" or "waiting-for-appointment".
    normalized = re.sub(
        r"[^a-z0-9]+",
        " ",
        clean_text(value).lower(),
    ).strip()
    if not normalized:
        return False
    return "waiting" in normalized and "appointment" in normalized


def load_waiting_costco_pos() -> list[dict[str, Any]]:
    with get_database_connection() as connection:
        rows = connection.execute(
            """
            SELECT id, po_number, status
            FROM appointments
            WHERE upper(trim(COALESCE(retailer, ''))) LIKE 'COSTCO%'
            """,
        ).fetchall()

    waiting: list[dict[str, Any]] = []
    for row in rows:
        if not is_waiting_status(row["status"]):
            continue

        po_number = clean_text(row["po_number"])
        if not po_number:
            continue
        waiting.append(
            {
                "id": row["id"],
                "po_number": po_number,
                "normalized": normalize_po_number(po_number),
            }
        )
    return waiting


def login_costco(page: Page) -> None:
    page.goto(
        COSTCO_LOGIN_URL,
        wait_until="domcontentloaded",
        timeout=COSTCO_PAGE_TIMEOUT_MS,
    )

    if not is_login_page(page):
        return

    deadline = datetime.now().timestamp() + COSTCO_LOGIN_WAIT_SECONDS
    attempted_auto_login = False
    auto_login_attempts = 0
    login_username, login_password = load_costco_credentials()

    while datetime.now().timestamp() < deadline:
        if has_costco_session_nav(page):
            try:
                page.wait_for_selector(
                    'a[href*="T_MYAPPOINTMENTS"]',
                    timeout=15_000,
                )
            except PlaywrightTimeoutError as error:
                save_debug_files(page, "costco_login_failed")
                raise RuntimeError(
                    "Costco login did not reach the dashboard."
                ) from error
            return

        if not is_login_page(page):
            # Unknown/intermediate page (e.g., blank/new-tab). Return to
            # canonical login URL and continue auth checks.
            page.goto(
                COSTCO_LOGIN_URL,
                wait_until="domcontentloaded",
                timeout=COSTCO_PAGE_TIMEOUT_MS,
            )
            page.wait_for_timeout(1_000)
            continue

        if (
            COSTCO_AUTO_LOGIN
            and auto_login_attempts < COSTCO_LOGIN_MAX_ATTEMPTS
            and login_username
            and login_password
        ):
            page.locator("#P1001_USERNAME").first.fill(login_username)
            page.locator("#P1001_PASSWORD").first.fill(login_password)
            submitted = False
            try:
                submitted = bool(
                    page.evaluate(
                        "() => {"
                        " if (typeof chk_password === 'function') {"
                        "   chk_password();"
                        "   return true;"
                        " }"
                        " return false;"
                        "}"
                    )
                )
            except Exception:
                submitted = False

            if not submitted:
                page.locator("#P1001_LOGIN_BUTTON").first.click()
            attempted_auto_login = True
            auto_login_attempts += 1
            # Let APEX run chk_password() and navigation.
            page.wait_for_timeout(2_000)

        if (
            attempted_auto_login
            and auto_login_attempts >= COSTCO_LOGIN_MAX_ATTEMPTS
            and is_login_page(page)
        ):
            save_debug_files(page, "costco_login_failed")
            raise RuntimeError(
                "Costco auto-login failed after retry attempts."
            )

        page.wait_for_timeout(1_000)

    save_debug_files(page, "costco_login_timeout")
    raise RuntimeError(
        "Costco login did not finish before timeout."
    )


def open_my_appointments(page: Page) -> None:
    # Always start from the login endpoint so a blank/unknown initial
    # page cannot skip authentication checks.
    login_costco(page)

    # Prefer the in-session nav tab. Using page URLs without session ids
    # can redirect back to login even with valid credentials.
    tab = page.locator('a[href*="T_MYAPPOINTMENTS"]').first
    if tab.count() > 0:
        try:
            tab.click()
        except Exception:
            pass
    else:
        page.goto(
            costco_session_page_url(page, "457"),
            wait_until="domcontentloaded",
            timeout=COSTCO_PAGE_TIMEOUT_MS,
        )

    if is_login_page(page):
        login_costco(page)
        tab = page.locator('a[href*="T_MYAPPOINTMENTS"]').first
        if tab.count() > 0:
            tab.click()
        else:
            page.goto(
                costco_session_page_url(page, "457"),
                wait_until="domcontentloaded",
                timeout=COSTCO_PAGE_TIMEOUT_MS,
            )

    table = page.locator(
        "table:has(th:has-text('Scheduled PO(s)'))"
    ).first
    try:
        table.wait_for(state="visible", timeout=COSTCO_PAGE_TIMEOUT_MS)
    except PlaywrightTimeoutError as error:
        save_debug_files(page, "costco_my_appointments_tab_missing")
        save_debug_files(page, "costco_my_appointments_table_missing")
        raise RuntimeError(
            "Costco My Appointments table did not load."
        ) from error

    # APEX report refresh can be delayed after the table shell appears.
    page.wait_for_timeout(COSTCO_DATA_WAIT_MS)


def scrape_costco_appointments(page: Page) -> dict[str, dict[str, str]]:
    table = page.locator(
        "table:has(th:has-text('Scheduled PO(s)'))"
    ).first
    rows = table.locator("tbody tr")
    row_count = rows.count()

    po_to_appointment: dict[str, dict[str, str]] = {}
    for index in range(row_count):
        row = rows.nth(index)
        cells = row.locator("td")
        if cells.count() < 16:
            continue

        scheduled_pos_text = clean_text(cells.nth(3).inner_text())
        status_text = clean_text(cells.nth(4).inner_text())
        appt_text = clean_text(cells.nth(7).inner_text())
        confirmation = clean_text(cells.nth(8).inner_text())
        depot = clean_text(cells.nth(15).inner_text())

        if not scheduled_pos_text or not appt_text:
            continue

        appointment_date, appointment_time = parse_costco_datetime(appt_text)
        if not appointment_date or not appointment_time:
            continue

        for token in split_po_tokens(scheduled_pos_text):
            normalized = normalize_po_number(token)
            if not normalized:
                continue
            po_to_appointment[normalized] = {
                "appointment_date": appointment_date,
                "appointment_time": appointment_time,
                "status": status_text,
                "dc_store": depot,
                "confirmation": confirmation,
            }

    return po_to_appointment


def apply_scheduled_updates(
    matches: list[dict[str, Any]],
) -> int:
    updated = 0
    updated_at = current_timestamp()

    with get_database_connection() as connection:
        for match in matches:
            appointment = match["appointment"]
            status_text = clean_text(appointment.get("status", ""))
            note = "Matched to Costco My Appointments."
            if status_text:
                note = f"Costco appointment status: {status_text}."

            dc_store = clean_text(appointment.get("dc_store", ""))
            connection.execute(
                """
                UPDATE appointments
                SET status = ?,
                    appointment_date = ?,
                    appointment_time = ?,
                    dc_store = CASE WHEN ? != '' THEN ? ELSE dc_store END,
                    notes = ?,
                    last_updated = ?
                WHERE id = ?
                """,
                (
                    COSTCO_SCHEDULED_STATUS,
                    clean_text(appointment.get("appointment_date", "")),
                    clean_text(appointment.get("appointment_time", "")),
                    dc_store,
                    dc_store,
                    note,
                    updated_at,
                    match["id"],
                ),
            )

            record_po_history(
                connection,
                COSTCO_RETAILER,
                match["po_number"],
                source="Costco Portal",
                source_document_id=clean_text(
                    appointment.get("confirmation", "")
                ),
                action="scheduled",
                notes=note,
                recorded_at=updated_at,
            )
            updated += 1

        connection.commit()

    return updated


def sync_costco_appointments() -> dict[str, Any]:
    waiting = load_waiting_costco_pos()
    if not waiting:
        return {
            "success": True,
            "message": "No Costco POs are waiting for an appointment.",
            "pos_checked": 0,
            "appointments_found": 0,
            "scheduled_updated": 0,
            "still_waiting": 0,
        }

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(COSTCO_PROFILE_FOLDER),
            headless=COSTCO_HEADLESS,
            viewport={"width": 1600, "height": 1000},
            args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
        )

        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(COSTCO_PAGE_TIMEOUT_MS)

        try:
            open_my_appointments(page)
            po_to_appointment = scrape_costco_appointments(page)
        except Exception as error:
            logger.exception("Costco appointment sync failed")
            try:
                save_debug_files(page, "costco_sync_failed")
            except Exception:
                pass
            context.close()
            return {
                "success": False,
                "message": f"Costco appointment sync failed: {error}",
                "pos_checked": len(waiting),
                "appointments_found": 0,
                "scheduled_updated": 0,
                "still_waiting": len(waiting),
            }
        finally:
            context.close()

    matches: list[dict[str, Any]] = []
    for po in waiting:
        appointment = po_to_appointment.get(po["normalized"])
        if appointment is None:
            continue
        matches.append(
            {
                "id": po["id"],
                "po_number": po["po_number"],
                "appointment": appointment,
            }
        )

    scheduled_updated = apply_scheduled_updates(matches)
    still_waiting = len(waiting) - scheduled_updated

    return {
        "success": True,
        "message": "Costco appointment check completed.",
        "pos_checked": len(waiting),
        "appointments_found": len(po_to_appointment),
        "scheduled_updated": scheduled_updated,
        "still_waiting": still_waiting,
    }


@costco_blueprint.route("/api/sync-costco-appointments", methods=["POST"])
def sync_costco_route():
    result = sync_costco_appointments()
    status_code = 200 if result["success"] else 500
    return jsonify(result), status_code


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )
    print(sync_costco_appointments())
