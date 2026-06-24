import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flask import Blueprint, jsonify, request
from playwright.sync_api import (
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from import_history import record_po_history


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

C3_PROFILE_FOLDER = Path(
    os.getenv(
        "C3_PROFILE_FOLDER",
        str(BASE_FOLDER / "c3_browser_profile"),
    )
)

C3_DEBUG_FOLDER = BASE_FOLDER / "c3_debug"

C3_BASE_URL = os.getenv(
    "C3_BASE_URL",
    "https://www.c3reservations.com/LoblawAppointing",
)

C3_LOGIN_URL = os.getenv(
    "C3_LOGIN_URL",
    f"{C3_BASE_URL}/app/login",
)

# The Reservations board. Loading it triggers the
# workflowChain data calls that contain every booked
# reservation (PO numbers, slot date/time and state).
C3_RESERVATIONS_URL = os.getenv(
    "C3_RESERVATIONS_URL",
    f"{C3_BASE_URL}/app/view/30/42",
)

C3_SITE_NAME_URL = os.getenv(
    "C3_SITE_NAME_URL",
    f"{C3_BASE_URL}/rest/fetcher/generic/siteName/all",
)

# Retailer label used for Loblaw rows in the dashboard.
C3_RETAILER = os.getenv("C3_RETAILER", "Loblaws")

# The dashboard status that marks a PO as still needing an
# appointment. Only these rows are checked against C3.
C3_WAITING_STATUS = os.getenv(
    "C3_WAITING_STATUS",
    "Waiting for Appointment",
)

C3_SCHEDULED_STATUS = os.getenv(
    "C3_SCHEDULED_STATUS",
    "Scheduled",
)

# C3 stores its workflow values in a generic, numbered field
# bag (per Loblaw deployment). These two field ids are the
# scheduled slot date/time (epoch millis, UTC) and the human
# readable workflow state. They are deployment specific and
# may need to change if Loblaw reconfigures C3 - see the
# fallback heuristics in parse_reservations().
C3_APPOINTMENT_FIELD = os.getenv("C3_APPOINTMENT_FIELD", "224")
C3_STATE_FIELD = os.getenv("C3_STATE_FIELD", "214")
_allowed_states_raw = os.getenv(
    "C3_ALLOWED_BOOKED_STATES",
    "APPROVED,PREBOOKING",
)
C3_ALLOWED_BOOKED_STATES: set[str] = {
    clean.strip().upper()
    for clean in _allowed_states_raw.split(",")
    if clean.strip()
}

# Dashboard Loblaw PO numbers are 10 digit values. Matching is
# restricted to this length range to avoid colliding with
# shorter reference numbers (e.g. 7 digit account refs).
C3_PO_MIN_DIGITS = int(os.getenv("C3_PO_MIN_DIGITS", "9"))
C3_PO_MAX_DIGITS = int(os.getenv("C3_PO_MAX_DIGITS", "12"))

C3_PAGE_TIMEOUT_MS = 60_000
C3_DATA_WAIT_SECONDS = int(os.getenv("C3_DATA_WAIT_SECONDS", "25"))

C3_HEADLESS = (
    os.getenv("C3_HEADLESS", "false").lower() == "true"
)

C3_AUTO_LOGIN = (
    os.getenv("C3_AUTO_LOGIN", "true").lower() == "true"
)

C3_LOGIN_USERNAME = os.getenv("C3_LOGIN_USERNAME", "goldenfood")
C3_LOGIN_PASSWORD = os.getenv("C3_LOGIN_PASSWORD", "Goudas@241")

C3_LOGIN_WAIT_SECONDS = int(
    os.getenv("C3_LOGIN_WAIT_SECONDS", "600")
)

logger = logging.getLogger(__name__)

c3_blueprint = Blueprint("c3", __name__)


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


def normalize_po_number(value: Any) -> str:
    text = clean_text(value)
    text = re.sub(r"\s+", "", text)
    return text.upper()


def current_timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_database_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


def eastern_offset_hours(moment_utc: datetime) -> int:
    # America/Toronto without relying on the IANA tz database
    # (which is often missing on Windows). Daylight time runs
    # from the second Sunday of March to the first Sunday of
    # November. Returns the UTC offset in hours (-4 or -5).
    year = moment_utc.year

    def nth_sunday(month: int, nth: int) -> datetime:
        day = datetime(year, month, 1, tzinfo=timezone.utc)
        # Weekday: Monday=0 ... Sunday=6.
        first_sunday = 1 + ((6 - day.weekday()) % 7)
        return datetime(
            year,
            month,
            first_sunday + (nth - 1) * 7,
            tzinfo=timezone.utc,
        )

    # DST switches at 2:00 AM local; using 07:00 UTC as the
    # boundary is accurate to the day for our purposes.
    dst_start = nth_sunday(3, 2).replace(hour=7)
    dst_end = nth_sunday(11, 1).replace(hour=6)

    if dst_start <= moment_utc < dst_end:
        return -4
    return -5


def epoch_millis_to_local(value: Any) -> datetime | None:
    try:
        millis = int(value)
    except (TypeError, ValueError):
        return None

    # Sanity bounds: between ~2001 and ~2286 in millis.
    if millis < 1_000_000_000_000 or millis > 10_000_000_000_000:
        return None

    moment_utc = datetime.fromtimestamp(
        millis / 1000.0,
        tz=timezone.utc,
    )
    offset = eastern_offset_hours(moment_utc)
    return moment_utc + timedelta(hours=offset)


def save_debug_files(page: Page, filename: str) -> None:
    C3_DEBUG_FOLDER.mkdir(parents=True, exist_ok=True)

    screenshot_path = C3_DEBUG_FOLDER / f"{filename}.png"
    html_path = C3_DEBUG_FOLDER / f"{filename}.html"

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


def wait_for_page(page: Page) -> None:
    try:
        page.wait_for_load_state(
            "domcontentloaded",
            timeout=C3_PAGE_TIMEOUT_MS,
        )
    except PlaywrightTimeoutError:
        pass


# ============================================================
# LOGIN
# ============================================================

def is_login_page(page: Page) -> bool:
    url = clean_text(page.url).lower()
    if "/login" in url:
        return True

    try:
        username = page.locator(
            'input[name="username"], '
            'input[formcontrolname="username"], '
            'input[placeholder*="Username" i]'
        )
        password = page.locator('input[type="password"]')
        return username.count() > 0 and password.count() > 0
    except Exception:
        return False


def fill_first_visible(
    page: Page,
    selectors: list[str],
    value: str,
) -> bool:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count() < 1 or not locator.is_visible():
                continue
            locator.fill(value)
            return True
        except Exception:
            continue
    return False


def click_first_visible(page: Page, selectors: list[str]) -> bool:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count() < 1 or not locator.is_visible():
                continue
            locator.click()
            return True
        except Exception:
            continue
    return False


# C3 is an Angular Material SPA. The username field uses
# formcontrolname="userName" (note the capital N) and the
# password field formcontrolname="password". The inputs carry
# no name/placeholder and render a moment after the page loads,
# so the form must be waited for before filling.
C3_USERNAME_SELECTORS = [
    'input[formcontrolname="userName"]',
    'input[formcontrolname="username"]',
    'input[type="text"]',
]

C3_PASSWORD_SELECTORS = [
    'input[formcontrolname="password"]',
    'input[type="password"]',
]

C3_LOGIN_BUTTON_SELECTORS = [
    'button[type="submit"]:has-text("Login")',
    'button:has-text("Login")',
    'button[type="submit"]',
]


def set_input_value(page: Page, selectors: list[str], value: str) -> bool:
    # Fills a Material input and confirms the value actually
    # landed (Angular reactive forms can silently ignore a fill
    # if the control is not ready yet).
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count() < 1 or not locator.is_visible():
                continue
            locator.click()
            locator.fill("")
            locator.fill(value)
            if (locator.input_value() or "").strip() == value.strip():
                return True
        except Exception:
            continue
    return False


def try_auto_login(page: Page) -> bool:
    if not C3_AUTO_LOGIN:
        return False
    if not C3_LOGIN_USERNAME or not C3_LOGIN_PASSWORD:
        return False
    if not is_login_page(page):
        return False

    # Wait for the Angular login form to actually render before
    # touching it; otherwise the fill silently no-ops.
    try:
        page.wait_for_selector(
            ", ".join(C3_PASSWORD_SELECTORS),
            state="visible",
            timeout=15_000,
        )
    except PlaywrightTimeoutError:
        return False

    print("C3 login page detected. Trying auto-login...", flush=True)

    username_ok = set_input_value(
        page,
        C3_USERNAME_SELECTORS,
        C3_LOGIN_USERNAME,
    )
    password_ok = set_input_value(
        page,
        C3_PASSWORD_SELECTORS,
        C3_LOGIN_PASSWORD,
    )

    if not username_ok or not password_ok:
        print(
            f"C3 auto-login could not fill the form "
            f"(username_ok={username_ok}, password_ok={password_ok}).",
            flush=True,
        )
        return False

    submitted = click_first_visible(page, C3_LOGIN_BUTTON_SELECTORS)
    if not submitted:
        try:
            page.keyboard.press("Enter")
            submitted = True
        except Exception:
            submitted = False

    if submitted:
        print("C3 auto-login credentials submitted.", flush=True)
        # Give the SPA a moment to navigate off the login page.
        page.wait_for_timeout(2_000)
        return True

    return False


def wait_for_login(page: Page) -> None:
    if C3_HEADLESS and not C3_AUTO_LOGIN:
        raise RuntimeError(
            "C3 login is required, but C3_HEADLESS=true "
            "and C3_AUTO_LOGIN=false."
        )

    deadline = time.monotonic() + C3_LOGIN_WAIT_SECONDS
    attempted_auto_login = False

    while time.monotonic() < deadline:
        if page.is_closed():
            raise RuntimeError(
                "The C3 window was closed before login completed."
            )

        wait_for_page(page)

        if not is_login_page(page):
            print("C3 login appears complete.", flush=True)
            return

        if not attempted_auto_login:
            attempted_auto_login = try_auto_login(page)

        page.wait_for_timeout(1_000)

    raise RuntimeError("C3 login did not finish before timeout.")


# ============================================================
# RESERVATION CAPTURE / PARSING
# ============================================================

def collect_po_tokens(node: Any, tokens: set[str]) -> None:
    # Recursively gathers every PO-number-like token from a
    # reservation object. PO numbers may appear comma or space
    # separated inside a single field (a reservation can cover
    # several POs).
    if isinstance(node, dict):
        for value in node.values():
            collect_po_tokens(value, tokens)
    elif isinstance(node, list):
        for value in node:
            collect_po_tokens(value, tokens)
    elif isinstance(node, str):
        for piece in re.split(r"[,\s/;]+", node):
            piece = piece.strip()
            if (
                piece.isdigit()
                and C3_PO_MIN_DIGITS <= len(piece) <= C3_PO_MAX_DIGITS
            ):
                tokens.add(piece)


def find_appointment_datetime(bag: dict[str, Any]) -> datetime | None:
    # Preferred: the configured slot field id.
    local = epoch_millis_to_local(bag.get(C3_APPOINTMENT_FIELD))
    if local is not None:
        return local

    # Fallback: scan for an epoch-millis field that carries a
    # real time of day (date-only fields such as EDD land on
    # local midnight) and is not obvious metadata.
    skip_keys = {
        "lastModifiedDateTime",
        "lastStateChangedDateTime",
        "createdDateTime",
    }
    best: datetime | None = None
    for key, value in bag.items():
        if key in skip_keys:
            continue
        candidate = epoch_millis_to_local(value)
        if candidate is None:
            continue
        if candidate.hour == 0 and candidate.minute == 0:
            continue
        if best is None or candidate < best:
            best = candidate
    return best


def iter_reservation_bags(obj: Any):
    # Each workflowChain element wraps its main entity in a
    # numbered key such as "1_1". Any dict that carries the
    # appointment or state field is treated as a reservation.
    if isinstance(obj, dict):
        looks_like_bag = (
            C3_APPOINTMENT_FIELD in obj
            or C3_STATE_FIELD in obj
            or "reservationStatusId" in obj
            or "slotId" in obj
        )
        if looks_like_bag:
            yield obj
        for value in obj.values():
            yield from iter_reservation_bags(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from iter_reservation_bags(value)


def parse_reservations(
    captured_bodies: list[str],
) -> dict[str, dict[str, Any]]:
    # Returns a map of normalized PO number -> reservation info
    # for every non-discarded reservation that has a slot.
    po_to_reservation: dict[str, dict[str, Any]] = {}

    for body in captured_bodies:
        try:
            payload = json.loads(body)
        except (ValueError, TypeError):
            continue

        elements = payload if isinstance(payload, list) else [payload]

        for element in elements:
            site_id = None
            if isinstance(element, dict):
                site_id = element.get("siteId")

            for bag in iter_reservation_bags(element):
                if not isinstance(bag, dict):
                    continue

                if bag.get("discarded") is True:
                    continue

                appointment = find_appointment_datetime(bag)
                if appointment is None:
                    continue

                tokens: set[str] = set()
                collect_po_tokens(bag, tokens)
                if not tokens:
                    continue

                state = clean_text(bag.get(C3_STATE_FIELD))
                state_upper = state.upper()
                # Ignore completed/exception outcomes. Keep only
                # active booked states (Incoming-style cards).
                if C3_ALLOWED_BOOKED_STATES and (
                    state_upper not in C3_ALLOWED_BOOKED_STATES
                ):
                    continue
                bag_site = bag.get("siteId", site_id)

                info = {
                    "appointment_date": appointment.strftime("%Y-%m-%d"),
                    "appointment_time": appointment.strftime("%H:%M"),
                    "appointment_dt": appointment,
                    "state": state,
                    "site_id": bag_site,
                    "reservation_id": bag.get("id"),
                }

                for token in tokens:
                    normalized = normalize_po_number(token)
                    existing = po_to_reservation.get(normalized)
                    # Keep the earliest scheduled slot if a PO
                    # somehow appears on more than one card.
                    if (
                        existing is None
                        or appointment < existing["appointment_dt"]
                    ):
                        po_to_reservation[normalized] = info

    return po_to_reservation


# ============================================================
# C3 NAVIGATION
# ============================================================

def open_reservations_board(
    page: Page,
    captured_bodies: list[str],
) -> None:
    print("Opening C3 Reservations board...", flush=True)

    page.goto(
        C3_LOGIN_URL,
        wait_until="domcontentloaded",
        timeout=C3_PAGE_TIMEOUT_MS,
    )
    wait_for_page(page)

    if is_login_page(page):
        save_debug_files(page, "c3_login_required")
        wait_for_login(page)

    captured_bodies.clear()

    page.goto(
        C3_RESERVATIONS_URL,
        wait_until="domcontentloaded",
        timeout=C3_PAGE_TIMEOUT_MS,
    )
    wait_for_page(page)

    if is_login_page(page):
        wait_for_login(page)
        page.goto(
            C3_RESERVATIONS_URL,
            wait_until="domcontentloaded",
            timeout=C3_PAGE_TIMEOUT_MS,
        )
        wait_for_page(page)

    # Give the SPA time to fire its workflowChain data calls.
    deadline = time.monotonic() + C3_DATA_WAIT_SECONDS
    stable_count = 0
    last_seen = -1

    while time.monotonic() < deadline:
        page.wait_for_timeout(1_000)
        current = len(captured_bodies)
        if current > 0 and current == last_seen:
            stable_count += 1
            if stable_count >= 4:
                break
        else:
            stable_count = 0
        last_seen = current

    if not captured_bodies:
        save_debug_files(page, "c3_no_reservation_data")
        raise RuntimeError(
            "C3 Reservations board did not return any data. "
            "The board layout or data endpoint may have changed."
        )


def fetch_site_names(context) -> dict[str, str]:
    # Best-effort siteId -> site name lookup for dc_store. Uses
    # the authenticated browser context, so failures here never
    # block the sync.
    site_names: dict[str, str] = {}
    try:
        response = context.request.get(C3_SITE_NAME_URL)
        if not response.ok:
            return site_names
        payload = response.json()
    except Exception:
        return site_names

    records = payload if isinstance(payload, list) else [payload]
    for record in records:
        if not isinstance(record, dict):
            continue
        site_id = record.get("id") or record.get("siteId")
        name = (
            record.get("name")
            or record.get("siteName")
            or record.get("label")
            or record.get("value")
        )
        if site_id is not None and name:
            site_names[str(site_id)] = clean_text(name)

    return site_names


# ============================================================
# DATABASE
# ============================================================

def load_waiting_loblaw_pos() -> list[dict[str, str]]:
    with get_database_connection() as connection:
        rows = connection.execute(
            """
            SELECT id, po_number, status
            FROM appointments
            WHERE upper(trim(retailer)) = upper(trim(?))
              AND upper(trim(COALESCE(status, ''))) = upper(trim(?))
            """,
            (C3_RETAILER, C3_WAITING_STATUS),
        ).fetchall()

    waiting: list[dict[str, str]] = []
    for row in rows:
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


def apply_scheduled_updates(
    matches: list[dict[str, Any]],
) -> int:
    updated = 0
    updated_at = current_timestamp()

    with get_database_connection() as connection:
        for match in matches:
            reservation = match["reservation"]
            site_name = clean_text(match.get("site_name", ""))
            state = clean_text(reservation.get("state", ""))

            note = "Matched to a booked C3 reservation."
            if state:
                note = f"C3 reservation state: {state}."

            connection.execute(
                """
                UPDATE appointments
                SET status = ?,
                    appointment_date = ?,
                    appointment_time = ?,
                    dc_store = CASE
                        WHEN ? != '' THEN ?
                        ELSE dc_store
                    END,
                    notes = ?,
                    last_updated = ?
                WHERE id = ?
                """,
                (
                    C3_SCHEDULED_STATUS,
                    reservation["appointment_date"],
                    reservation["appointment_time"],
                    site_name,
                    site_name,
                    note,
                    updated_at,
                    match["id"],
                ),
            )

            record_po_history(
                connection,
                C3_RETAILER,
                match["po_number"],
                source="C3",
                source_document_id=clean_text(
                    reservation.get("reservation_id", "")
                ),
                action="scheduled",
                notes=note,
                recorded_at=updated_at,
            )
            updated += 1

        connection.commit()

    return updated


# ============================================================
# MAIN SYNC
# ============================================================

def sync_c3_loblaw_appointments() -> dict[str, Any]:
    print("", flush=True)
    print("=" * 70, flush=True)
    print("STARTING C3 LOBLAW APPOINTMENT CHECK (READ-ONLY)", flush=True)
    print("=" * 70, flush=True)

    waiting = load_waiting_loblaw_pos()
    print(
        f"{len(waiting)} Loblaw PO(s) waiting for an appointment.",
        flush=True,
    )

    if not waiting:
        return {
            "success": True,
            "message": (
                "No Loblaw POs are waiting for an appointment."
            ),
            "pos_checked": 0,
            "reservations_found": 0,
            "scheduled_updated": 0,
            "still_waiting": 0,
        }

    captured_bodies: list[str] = []

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(C3_PROFILE_FOLDER),
            headless=C3_HEADLESS,
            viewport={"width": 1600, "height": 1000},
            args=[
                "--start-maximized",
                "--disable-blink-features=AutomationControlled",
            ],
        )

        page = (
            context.pages[0]
            if context.pages
            else context.new_page()
        )
        page.set_default_timeout(C3_PAGE_TIMEOUT_MS)

        def handle_response(response) -> None:
            url = response.url
            if "workflowChain" not in url:
                return
            try:
                body = response.text()
            except Exception:
                return
            if body and body.strip() not in ("", "[]"):
                captured_bodies.append(body)

        page.on("response", handle_response)

        try:
            open_reservations_board(page, captured_bodies)
            site_names = fetch_site_names(context)
        except Exception as error:
            print("", flush=True)
            print(f"C3 sync failed: {error}", flush=True)
            logger.exception("C3 sync failed")
            try:
                save_debug_files(page, "c3_sync_failed")
            except Exception:
                pass
            return {
                "success": False,
                "message": str(error),
                "pos_checked": len(waiting),
                "reservations_found": 0,
                "scheduled_updated": 0,
                "still_waiting": len(waiting),
            }
        finally:
            context.close()

    po_to_reservation = parse_reservations(captured_bodies)
    print(
        f"Parsed {len(po_to_reservation)} PO->reservation mapping(s) "
        f"from C3.",
        flush=True,
    )

    matches: list[dict[str, Any]] = []
    for po in waiting:
        reservation = po_to_reservation.get(po["normalized"])
        if reservation is None:
            continue
        site_name = site_names.get(
            str(reservation.get("site_id", "")),
            "",
        )
        matches.append(
            {
                "id": po["id"],
                "po_number": po["po_number"],
                "reservation": reservation,
                "site_name": site_name,
            }
        )

    scheduled_updated = apply_scheduled_updates(matches)
    still_waiting = len(waiting) - scheduled_updated

    print(
        f"C3 check complete. {scheduled_updated} PO(s) scheduled, "
        f"{still_waiting} still waiting.",
        flush=True,
    )

    return {
        "success": True,
        "message": "C3 Loblaw appointment check completed.",
        "pos_checked": len(waiting),
        "reservations_found": len(po_to_reservation),
        "scheduled_updated": scheduled_updated,
        "still_waiting": still_waiting,
    }


# ============================================================
# FLASK API ROUTE
# ============================================================

@c3_blueprint.route("/api/sync-c3", methods=["POST"])
def sync_c3_route():
    result = sync_c3_loblaw_appointments()
    status_code = 200 if result["success"] else 500
    return jsonify(result), status_code


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )
    print(sync_c3_loblaw_appointments())
