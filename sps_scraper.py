from pathlib import Path
from datetime import datetime
import re
import sqlite3
from playwright.sync_api import sync_playwright

APP_DIR = Path(__file__).parent
DB_PATH = APP_DIR / "orders.db"
PROFILE_DIR = APP_DIR / "sps_browser_profile"
SPS_DASHBOARD_URL = "https://commerce.spscommerce.com/fulfillment/"


def connect_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = connect_db()

    conn.execute("""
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
    """)

    existing = {
        row[1]
        for row in conn.execute("PRAGMA table_info(appointments)").fetchall()
    }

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
    }

    for col, col_type in columns.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE appointments ADD COLUMN {col} {col_type}")

    conn.commit()
    conn.close()


def clean_space(text):
    return re.sub(r"\s+", " ", text or "").strip()


def find_date(label, text):
    pattern = re.escape(label) + r"\s*[:#]?\s*(\d{1,2}/\d{1,2}/\d{4})"
    match = re.search(pattern, text, re.IGNORECASE)
    return match.group(1) if match else ""


def find_block_between(start_label, end_labels, text):
    start = re.search(re.escape(start_label), text, re.IGNORECASE)

    if not start:
        return ""

    start_pos = start.end()
    end_pos = len(text)

    for label in end_labels:
        match = re.search(re.escape(label), text[start_pos:], re.IGNORECASE)

        if match:
            end_pos = min(end_pos, start_pos + match.start())

    return text[start_pos:end_pos].strip()


def get_full_page_text(page):
    all_text = ""

    try:
        all_text += "\n" + page.locator("body").inner_text(timeout=10000)
    except Exception:
        pass

    for frame in page.frames:
        try:
            all_text += "\n" + frame.locator("body").inner_text(timeout=10000)
        except Exception:
            pass

    return all_text


def extract_item_number_from_gtin(gtin):
    digits = re.sub(r"\D", "", gtin)

    # Example:
    # 10065349005410 -> last 4 digits are 5410 -> item number 541
    # 065349005413   -> last 4 digits are 5413 -> item number 541
    if len(digits) >= 4:
        item_number = digits[-4:-1]
        return item_number.lstrip("0") or item_number

    return ""


def extract_items_from_text(text):
    items = []

    lines = [
        clean_space(line)
        for line in text.splitlines()
        if clean_space(line)
    ]

    for i, line in enumerate(lines):
        if "Item Detail:" not in line:
            continue

        description = clean_space(line.replace("Item Detail:", ""))

        # GTIN/UPC is usually before the Item Detail line
        before_text = " ".join(lines[max(0, i - 8): i + 1])
        gtins = re.findall(r"\b\d{12,14}\b", before_text)

        item_number = ""

        if gtins:
            # Use the closest GTIN before the item description
            item_number = extract_item_number_from_gtin(gtins[-1])

        # Quantity is usually after the Item Detail line.
        # This avoids grabbing the previous row's quantity.
        after_text = " ".join(lines[i: i + 10])

        qty = ""
        uom = ""

        qty_uom_match = re.search(
            r"\b([0-9]+(?:\.[0-9]+)?)\s+(Each|Case|EA|CS)\b",
            after_text,
            re.IGNORECASE
        )

        if qty_uom_match:
            qty = qty_uom_match.group(1)
            uom = qty_uom_match.group(2)

        items.append({
            "item_number": item_number,
            "qty": qty,
            "uom": uom,
            "description": description
        })

    item_lines = []

    for item in items:
        item_lines.append(
            f"{item['item_number']} | Qty {item['qty']} {item['uom']} | {item['description']}"
        )

    return "\n".join(item_lines)


def extract_html_fallbacks(page):
    data = {
        "po_number": "",
        "po_date": "",
        "requested_delivery_date": "",
        "requested_ship_date": "",
        "cancel_date": "",
        "destination_name": "",
        "destination_address": "",
        "total_units": "",
        "item_description": "",
        "partner": "",
    }

    try:
        contexts = [page] + page.frames

        for ctx in contexts:
            try:
                page_text = ctx.locator("body").inner_text(timeout=5000)
            except Exception:
                page_text = ""

            text_lower = page_text.lower()

            if "costco canada" in text_lower or "costco" in text_lower:
                data["partner"] = "Costco Canada"
            elif "loblaws inc" in text_lower or "loblaws" in text_lower:
                data["partner"] = "Loblaws"
            elif "dollar tree canada" in text_lower or "dollar tree" in text_lower:
                data["partner"] = "Dollar Tree Canada"

            elements = ctx.locator("td, th, div, span, p").all()

            for element in elements:
                try:
                    txt = clean_space(element.inner_text())
                except Exception:
                    continue

                if not txt:
                    continue

                if not data["po_number"]:
                    match = re.search(
                        r"(?:Order|PO|Purchase\s+Order)\s*#?[:\s]+([0-9A-Z-]{5,20})",
                        txt,
                        re.IGNORECASE
                    )
                    if match:
                        data["po_number"] = match.group(1).strip()

                if not data["po_date"]:
                    value = find_date("PO Date", txt)
                    if value:
                        data["po_date"] = value

                if not data["requested_delivery_date"]:
                    value = find_date("Requested Delivery Date", txt)
                    if value:
                        data["requested_delivery_date"] = value

                if not data["requested_ship_date"]:
                    value = find_date("Requested Ship Date", txt)
                    if value:
                        data["requested_ship_date"] = value

                if not data["cancel_date"]:
                    value = find_date("Cancel Date", txt)
                    if value:
                        data["cancel_date"] = value

                if not data["total_units"]:
                    match = re.search(
                        r"(?:Total Qty|Total Quantity|Total Units)\s*[:\s]+([0-9,.]+)",
                        txt,
                        re.IGNORECASE
                    )
                    if match:
                        data["total_units"] = match.group(1).replace(",", "").strip()

                if not data["item_description"]:
                    if "Item Detail:" in txt:
                        data["item_description"] = clean_space(
                            txt.split("Item Detail:", 1)[1]
                        )

    except Exception:
        pass

    return data


def parse_sps_order_text(text):
    text = text.replace("\r", "\n")

    po_patterns = [
        r"Order[:\s]+([0-9A-Z-]+)",
        r"Order\s*#[:\s]+([0-9A-Z-]+)",
        r"Order Number[:\s]+([0-9A-Z-]+)",
        r"PO[:\s#]+([0-9A-Z-]+)",
        r"PO\s*#[:\s]+([0-9A-Z-]+)",
        r"Purchase\s+Order[:\s#]+([0-9A-Z-]+)",
        r"Purchase\s+Order\s+Number[:\s#]+([0-9A-Z-]+)",
    ]

    po_number = ""

    for pattern in po_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            po_number = match.group(1).strip()
            break

    partner = ""
    text_lower = text.lower()

    if "costco canada" in text_lower or "costco" in text_lower:
        partner = "Costco Canada"
    elif "loblaws inc" in text_lower or "loblaws" in text_lower:
        partner = "Loblaws"
    elif "dollar tree canada" in text_lower or "dollar tree" in text_lower:
        partner = "Dollar Tree Canada"

    po_date = find_date("PO Date", text)

    if not po_date:
        po_date = find_date("Order Date", text)

    requested_delivery_date = find_date("Requested Delivery Date", text)

    if not requested_delivery_date:
        requested_delivery_date = find_date("Delivery Date", text)

    if not requested_delivery_date:
        requested_delivery_date = find_date("Must Arrive By", text)

    # Dollar Tree often has Delivery Window instead of Requested Delivery Date
    delivery_window_match = re.search(
        r"Delivery Window[:\s]+(\d{1,2}/\d{1,2}/\d{4})\s*-\s*(\d{1,2}/\d{1,2}/\d{4})",
        text,
        re.IGNORECASE
    )

    if delivery_window_match and not requested_delivery_date:
        requested_delivery_date = (
            delivery_window_match.group(1)
            + " - "
            + delivery_window_match.group(2)
        )

    requested_ship_date = find_date("Requested Ship Date", text)

    if not requested_ship_date:
        requested_ship_date = find_date("Ship Date", text)

    if not requested_ship_date:
        requested_ship_date = find_date("Ship Not Before", text)

    cancel_date = find_date("Cancel Date", text)

    if not cancel_date:
        cancel_date = find_date("Ship No Later Than", text)

    if not cancel_date:
        shipping_window_match = re.search(
            r"Shipping Window[:\s]+(\d{1,2}/\d{1,2}/\d{4})\s*-\s*(\d{1,2}/\d{1,2}/\d{4})",
            text,
            re.IGNORECASE
        )

        if shipping_window_match:
            cancel_date = (
                shipping_window_match.group(1)
                + " - "
                + shipping_window_match.group(2)
            )

    ship_to_block = find_block_between(
        "Ship To:",
        [
            "Bill To/Ordered By:",
            "Bill To:",
            "Vendor:",
            "Factory:",
            "Freight Terms:",
            "Item Detail",
            "LINE",
            "SKU",
        ],
        text
    )

    destination_name = ""
    destination_address = ""

    if ship_to_block:
        lines = [
            clean_space(line)
            for line in ship_to_block.splitlines()
            if clean_space(line)
        ]

        clean_lines = []

        for line in lines:
            lower = line.lower()

            if lower.startswith("location id"):
                continue

            if lower in ["ship to:", "ship to"]:
                continue

            clean_lines.append(line)

        if len(clean_lines) >= 1:
            destination_name = clean_lines[0]

        if len(clean_lines) >= 2:
            destination_address = " ".join(clean_lines[1:])

    total_qty = ""

    qty_patterns = [
        r"Total Qty[:\s]+([0-9,.]+)",
        r"Total Quantity[:\s]+([0-9,.]+)",
        r"Total Units[:\s]+([0-9,.]+)",
        r"Merchandise Total\s+([0-9,.]+)",
    ]

    for pattern in qty_patterns:
        qty_match = re.search(pattern, text, re.IGNORECASE)

        if qty_match:
            total_qty = qty_match.group(1).replace(",", "")
            break

    item_description = extract_items_from_text(text)

    if not item_description:
        desc_patterns = [
            r"Item Detail[:\s]+(.+?)(?:Unit Price|Merchandise Total|ALLOWANCE|Notes/Comments|$)",
            r"DESCRIPTION\s+(.+?)(?:MARKS AND|UNIT COST|QTY|$)",
        ]

        for pattern in desc_patterns:
            desc_match = re.search(
                pattern,
                text,
                re.IGNORECASE | re.DOTALL
            )

            if desc_match:
                item_description = clean_space(desc_match.group(1))
                break

    return {
        "po_number": po_number,
        "partner": partner,
        "retailer": partner or "SPS",
        "po_date": po_date,
        "requested_delivery_date": requested_delivery_date,
        "requested_ship_date": requested_ship_date,
        "cancel_date": cancel_date,
        "destination_name": destination_name,
        "destination_address": destination_address,
        "total_units": total_qty,
        "item_description": item_description,
    }


def merge_fallback_data(parsed_data, fallback_data):
    for key, value in fallback_data.items():
        if key in parsed_data and not parsed_data[key] and value:
            parsed_data[key] = value

    if parsed_data.get("partner"):
        parsed_data["retailer"] = parsed_data["partner"]

    return parsed_data


def save_order(data):
    if not data["po_number"]:
        return False

    conn = connect_db()

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    retailer = data["retailer"] or "SPS"
    notes = "Imported from SPS Commerce browser scraper"

    exists = conn.execute(
        """
        SELECT id FROM appointments
        WHERE po_number=? AND retailer=?
        """,
        (data["po_number"], retailer)
    ).fetchone()

    if exists:
        conn.execute("""
            UPDATE appointments
            SET partner=?,
                po_date=?,
                requested_ship_date=?,
                requested_delivery_date=?,
                cancel_date=?,
                destination_name=?,
                destination_address=?,
                total_units=?,
                item_description=?,
                must_arrive_by=?,
                ship_not_before=?,
                notes=?,
                last_updated=?
            WHERE id=?
        """, (
            data["partner"],
            data["po_date"],
            data["requested_ship_date"],
            data["requested_delivery_date"],
            data["cancel_date"],
            data["destination_name"],
            data["destination_address"],
            data["total_units"],
            data["item_description"],
            data["requested_delivery_date"],
            data["requested_ship_date"],
            notes,
            now,
            exists["id"]
        ))

    else:
        conn.execute("""
            INSERT INTO appointments
            (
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
                requested_ship_date,
                requested_delivery_date,
                cancel_date,
                destination_name,
                destination_address,
                total_units,
                item_description,
                must_arrive_by,
                ship_not_before,
                partner
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            retailer,
            data["po_number"],
            "",
            "",
            "",
            None,
            "Waiting for Appointment",
            notes,
            now,
            data["po_date"],
            data["requested_ship_date"],
            data["requested_delivery_date"],
            data["cancel_date"],
            data["destination_name"],
            data["destination_address"],
            data["total_units"],
            data["item_description"],
            data["requested_delivery_date"],
            data["requested_ship_date"],
            data["partner"]
        ))

    conn.commit()
    conn.close()

    return True


def get_order_links(page, limit=30):
    print("Looking for SPS order links across main page and frames...")

    try:
        view_all = page.get_by_text("View All Open Orders")
        if view_all.is_visible():
            view_all.click(timeout=3000)
            page.wait_for_timeout(5000)
    except Exception:
        pass

    links = []

    for attempt in range(36):
        links = []

        try:
            anchors = page.locator("a").all()

            for frame in page.frames:
                try:
                    anchors.extend(frame.locator("a").all())
                except Exception:
                    continue

            for anchor in anchors:
                try:
                    href = anchor.get_attribute("href")
                    label = clean_space(anchor.inner_text())

                    if not href:
                        continue

                    if "/fulfillment/transactions/document/" in href:
                        full_url = href if href.startswith("http") else "https://commerce.spscommerce.com" + href
                        links.append((label, full_url))

                except Exception:
                    continue

            if links:
                break

        except Exception:
            pass

        print(f"No links found yet. Waiting... attempt {attempt + 1}/36")
        page.wait_for_timeout(5000)

    seen = set()
    unique = []

    for label, url in links:
        if url not in seen:
            seen.add(url)
            unique.append((label, url))

    print(f"Links found on dashboard: {len(unique)}")

    for label, url in unique[:limit]:
        print(f" -> {label}: {url}")

    return unique[:limit]


def run_sps_sync(limit=30, headless=False):
    init_db()
    PROFILE_DIR.mkdir(exist_ok=True)

    imported = 0
    skipped = 0

    debug_folder = APP_DIR / "debug_sps_text"
    debug_folder.mkdir(exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=headless,
            viewport={
                "width": 1600,
                "height": 1000
            }
        )

        page = browser.new_page()

        page.goto(
            SPS_DASHBOARD_URL,
            wait_until="domcontentloaded",
            timeout=90000
        )

        print("If SPS asks you to log in, complete login in the browser window.")
        print("Go to the Fulfillment dashboard where Open Orders are visible.")
        print("The script will wait until it finds order links.")

        order_links = get_order_links(page, limit=limit)

        print(f"Found {len(order_links)} unique SPS order links to scrape.")

        for label, url in order_links:
            try:
                detail = browser.new_page()

                detail.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=90000
                )

                detail.wait_for_timeout(8000)

                text = get_full_page_text(detail)

                safe_label = re.sub(r"[^0-9A-Za-z_-]", "_", label.strip())
                debug_file = debug_folder / f"{safe_label}.txt"
                debug_file.write_text(text, encoding="utf-8", errors="ignore")

                data = parse_sps_order_text(text)

                fallback_data = extract_html_fallbacks(detail)
                data = merge_fallback_data(data, fallback_data)

                if not data["po_number"]:
                    data["po_number"] = label.strip()

                if not data["partner"]:
                    dashboard_partner = ""

                    try:
                        for possible in ["Costco Canada", "Loblaws", "Dollar Tree Canada"]:
                            if possible.lower() in text.lower():
                                dashboard_partner = possible
                                break
                    except Exception:
                        dashboard_partner = ""

                    data["partner"] = dashboard_partner
                    data["retailer"] = dashboard_partner or "SPS"

                if save_order(data):
                    imported += 1
                    print(
                        f"Imported SPS order {data['po_number']} "
                        f"{data['partner']} "
                        f"PO Date: {data['po_date']} "
                        f"Delivery: {data['requested_delivery_date']}"
                    )

                else:
                    skipped += 1
                    print(f"Skipped order link {label}: no PO number found.")

                detail.close()

            except Exception as e:
                skipped += 1
                print(f"Error scraping {label}: {e}")

        browser.close()

    return imported, skipped


if __name__ == "__main__":
    imported, skipped = run_sps_sync(limit=30, headless=False)
    print(f"Done. Imported/updated {imported}, skipped {skipped}.")