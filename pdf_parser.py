from pathlib import Path
from datetime import datetime
from io import BytesIO
import re
import sqlite3

import fitz
import pytesseract
from PIL import Image, ImageEnhance, ImageFilter
from import_history import (
    get_po_import_status,
    initialize_po_history,
    record_po_history,
)
from po_documents import (
    copy_existing_file,
    mime_type_for_path,
)


APP_DIR = Path(__file__).parent
DB_PATH = APP_DIR / "orders.db"
DEBUG_FOLDER = APP_DIR / "debug_walmart_text"

TESSERACT_CANDIDATES = [
    Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe"),
    Path(r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"),
    Path(
        r"C:\Users\Lobby1\AppData\Local\Programs"
        r"\Tesseract-OCR\tesseract.exe"
    ),
]

for candidate in TESSERACT_CANDIDATES:
    if candidate.exists():
        pytesseract.pytesseract.tesseract_cmd = str(candidate)
        break


def connect_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def clean_space(text):
    return re.sub(r"\s+", " ", text or "").strip()


def clean_ocr_text(text):
    text = text or ""
    text = text.replace("\r", "\n")
    text = text.replace("|", " ")
    text = text.replace("—", "-")
    text = text.replace("–", "-")
    text = text.replace("“", '"')
    text = text.replace("”", '"')
    text = re.sub(r"[ \t]+", " ", text)
    return text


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

    existing_columns = {
        row[1]
        for row in conn.execute(
            "PRAGMA table_info(appointments)"
        ).fetchall()
    }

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
        "original_document_path": "TEXT",
        "original_document_type": "TEXT",
    }

    for column_name, column_type in required_columns.items():
        if column_name not in existing_columns:
            conn.execute(
                f"ALTER TABLE appointments "
                f"ADD COLUMN {column_name} {column_type}"
            )

    initialize_po_history(conn)

    conn.commit()
    conn.close()


def normalize_date(date_text):
    if not date_text:
        return ""

    date_text = clean_space(date_text)
    date_text = date_text.replace("-", "/")

    formats = [
        "%m/%d/%Y",
        "%m/%d/%y",
        "%Y/%m/%d",
    ]

    for date_format in formats:
        try:
            parsed = datetime.strptime(date_text, date_format)
            return parsed.strftime("%m/%d/%Y")
        except ValueError:
            continue

    return date_text


def find_date_after_label(text, labels):
    if isinstance(labels, str):
        labels = [labels]

    for label in labels:
        pattern = (
            rf"{re.escape(label)}\s*[:#]?\s*"
            rf"(\d{{1,2}}[/-]\d{{1,2}}[/-]\d{{2,4}})"
        )

        match = re.search(
            pattern,
            text,
            re.IGNORECASE
        )

        if match:
            return normalize_date(match.group(1))

    return ""


def extract_po_number(text):
    """
    Extract the Walmart purchase order number.

    This accepts OCR mistakes such as:
    Number / Nurnber / Nurnber
    0 being read as O
    """

    patterns = [
        r"Purchase\s+Order\s+Number\s*[:#]?\s*([0-9O]{7,15})",
        r"Purchase\s+Order\s+N[a-zA-Z]*\s*[:#]?\s*([0-9O]{7,15})",
        r"Purchase\s+Order\s*#\s*([0-9O]{7,15})",
        r"PO\s+Number\s*[:#]?\s*([0-9O]{7,15})",
        r"PO\s*#\s*([0-9O]{7,15})",
    ]

    for pattern in patterns:
        match = re.search(
            pattern,
            text,
            re.IGNORECASE
        )

        if match:
            po_number = match.group(1).upper()
            po_number = po_number.replace("O", "0")
            po_number = re.sub(r"\D", "", po_number)

            if len(po_number) >= 7:
                return po_number

    # Fallback: search close to the heading area.
    heading_match = re.search(
        r"PO\s+Number\s*&\s+Dates(.{0,500})",
        text,
        re.IGNORECASE | re.DOTALL
    )

    if heading_match:
        nearby = heading_match.group(1)

        number_match = re.search(
            r"\b([0-9O]{9,12})\b",
            nearby,
            re.IGNORECASE
        )

        if number_match:
            po_number = (
                number_match.group(1)
                .upper()
                .replace("O", "0")
            )

            return po_number

    return ""


def extract_total_units(text):
    patterns = [
        r"Total Units Ordered\s*[:#]?\s*([0-9,.]+)",
        r"Total Units\s*[:#]?\s*([0-9,.]+)",
        r"Units Ordered\s*[:#]?\s*([0-9,.]+)",
    ]

    for pattern in patterns:
        match = re.search(
            pattern,
            text,
            re.IGNORECASE
        )

        if match:
            return match.group(1).replace(",", "")

    return ""


def normalize_uom(uom):
    value = clean_space(uom).upper()

    replacements = {
        "FA": "EA",
        "E4": "EA",
        "EACH": "EA",
        "CASE": "CS",
        "CASES": "CS",
    }

    return replacements.get(value, value)


def extract_item_number_from_gtin(gtin):
    """
    Internal item number rule:

    Take the three digits immediately before the final GTIN check digit.

    Examples:
    065349000166 -> 016 -> 16
    065349000753 -> 075 -> 75
    065349002931 -> 293
    10065349005410 -> 541
    """

    digits = re.sub(r"\D", "", gtin or "")

    if len(digits) < 4:
        return ""

    item_number = digits[-4:-1]

    return item_number.lstrip("0") or "0"


def extract_walmart_items(text):
    """
    Extract Walmart item table rows.

    Expected columns:

    Line
    Item
    GTIN
    Supplier Stock #
    Color
    Size
    Quantity Ordered
    UOM
    Pack
    Cost
    Extended Cost
    """

    lines = [
        clean_space(line)
        for line in text.splitlines()
        if clean_space(line)
    ]

    items = []
    seen = set()

    row_pattern = re.compile(
        r"^\s*"
        r"(\d{1,3})\s+"                    # Line
        r"(\d{7,11})\s+"                   # Walmart item
        r"(\d{11,14})"                     # GTIN
        r"(?:\s+\(GTIN\s*-?\s*12\))?\s+"
        r"(\d{1,8})\s+"                    # Supplier stock number
        r"(?:(?:NA|N/A)\s+)?"              # Optional color
        r"([A-Z0-9.]+)\s+"                 # Size
        r"(\d+(?:\.\d+)?)\s+"              # Quantity
        r"(EA|FA|E4|CS|CASE|EACH)\s+"       # UOM
        r"(\d+\s*/\s*\d+)\s+"              # Pack
        r"([0-9.]+)\s+"                    # Cost
        r"([0-9,.]+)"                      # Extended cost
        r"\s*$",
        re.IGNORECASE
    )

    for line in lines:
        match = row_pattern.match(line)

        if not match:
            continue

        line_number = match.group(1).zfill(3)
        walmart_item = match.group(2)
        gtin = match.group(3)
        supplier_stock_number = match.group(4)
        size = match.group(5)
        quantity = match.group(6)
        uom = normalize_uom(match.group(7))
        pack = clean_space(match.group(8))
        cost = match.group(9)
        extended_cost = match.group(10).replace(",", "")

        item_number = extract_item_number_from_gtin(gtin)

        unique_key = (
            walmart_item,
            gtin,
            quantity,
            uom
        )

        if unique_key in seen:
            continue

        seen.add(unique_key)

        items.append({
            "line_number": line_number,
            "walmart_item": walmart_item,
            "gtin": gtin,
            "supplier_stock_number": supplier_stock_number,
            "item_number": item_number,
            "size": size,
            "quantity": quantity,
            "uom": uom,
            "pack": pack,
            "cost": cost,
            "extended_cost": extended_cost,
        })

    # Fallback when OCR joins the table into one long text block.
    if not items:
        combined_text = " ".join(lines)

        fallback_pattern = re.compile(
            r"\b"
            r"(\d{3})\s+"
            r"(\d{7,11})\s+"
            r"(\d{11,14})"
            r"(?:\s+\(GTIN\s*-?\s*12\))?\s+"
            r"(\d{1,8})\s+"
            r"(?:(?:NA|N/A)\s+)?"
            r"([A-Z0-9.]+)\s+"
            r"(\d+(?:\.\d+)?)\s+"
            r"(EA|FA|E4|CS|CASE|EACH)\s+"
            r"(\d+\s*/\s*\d+)\s+"
            r"([0-9.]+)\s+"
            r"([0-9,.]+)",
            re.IGNORECASE
        )

        for match in fallback_pattern.finditer(combined_text):
            line_number = match.group(1)
            walmart_item = match.group(2)
            gtin = match.group(3)
            supplier_stock_number = match.group(4)
            size = match.group(5)
            quantity = match.group(6)
            uom = normalize_uom(match.group(7))
            pack = clean_space(match.group(8))
            cost = match.group(9)
            extended_cost = match.group(10).replace(",", "")

            item_number = extract_item_number_from_gtin(gtin)

            unique_key = (
                walmart_item,
                gtin,
                quantity,
                uom
            )

            if unique_key in seen:
                continue

            seen.add(unique_key)

            items.append({
                "line_number": line_number,
                "walmart_item": walmart_item,
                "gtin": gtin,
                "supplier_stock_number": supplier_stock_number,
                "item_number": item_number,
                "size": size,
                "quantity": quantity,
                "uom": uom,
                "pack": pack,
                "cost": cost,
                "extended_cost": extended_cost,
            })

    item_lines = []

    for item in items:
        item_lines.append(
            f"Item {item['item_number']} | "
            f"Walmart Item {item['walmart_item']} | "
            f"Qty {item['quantity']} {item['uom']}"
        )

    return "\n".join(item_lines)


def extract_ship_to(text):
    destination_name = ""
    destination_address = ""

    lines = [
        clean_space(line)
        for line in text.splitlines()
        if clean_space(line)
    ]

    for index, line in enumerate(lines):
        if re.fullmatch(
            r"Ship To\s*:?",
            line,
            re.IGNORECASE
        ):
            ship_lines = []

            for next_line in lines[index + 1:index + 8]:
                lower = next_line.lower()

                if lower.startswith("bill to"):
                    break

                if lower.startswith("gln"):
                    continue

                if lower.startswith("supplier"):
                    break

                ship_lines.append(next_line)

            if ship_lines:
                destination_name = ship_lines[0]

            if len(ship_lines) > 1:
                destination_address = " ".join(ship_lines[1:])

            break

    if not destination_name:
        match = re.search(
            r"Ship To\s*:?\s*\n?"
            r"([^\n]+)\n"
            r"([^\n]+)\n"
            r"([^\n]+)",
            text,
            re.IGNORECASE
        )

        if match:
            destination_name = clean_space(match.group(1))
            destination_address = clean_space(
                f"{match.group(2)} {match.group(3)}"
            )

    return normalize_destination(
        destination_name,
        destination_address
    )


def normalize_destination(name, address):
    original_name = clean_space(name)
    original_address = clean_space(address)

    combined = (
        f"{original_name} {original_address}"
    ).upper()

    if "CALGARY" in combined and "OMNI" in combined:
        return (
            "Walmart OMNI - Calgary, AB",
            original_address
        )

    if "MISSISSAUGA" in combined and "OMNI" in combined:
        return (
            "Walmart OMNI - Mississauga, ON",
            original_address
        )

    if "7103" in combined or "CORNWALL" in combined:
        return (
            "Walmart DC 7103 - Cornwall, ON",
            original_address
        )

    if "7101" in combined:
        return (
            "Walmart DC 7101",
            original_address
        )

    if "7102" in combined:
        return (
            "Walmart DC 7102",
            original_address
        )

    if "REGIONAL DC" in combined:
        return (
            original_name or "Walmart Regional DC",
            original_address
        )

    return original_name, original_address


def parse_po_page(text):
    text = clean_ocr_text(text)

    po_number = extract_po_number(text)

    po_date = find_date_after_label(
        text,
        [
            "Purchase Order Date",
            "PO Date",
        ]
    )

    ship_not_before = find_date_after_label(
        text,
        "Ship Not Before"
    )

    ship_no_later_than = find_date_after_label(
        text,
        [
            "Ship No Later Than",
            "Ship Not Later Than",
        ]
    )

    must_arrive_by = find_date_after_label(
        text,
        "Must Arrive By"
    )

    destination_name, destination_address = extract_ship_to(text)

    total_units = extract_total_units(text)
    item_description = extract_walmart_items(text)

    return {
        "po_number": po_number,
        "po_date": po_date,
        "ship_not_before": ship_not_before,
        "ship_no_later_than": ship_no_later_than,
        "must_arrive_by": must_arrive_by,
        "destination_name": destination_name,
        "destination_address": destination_address,
        "total_units": total_units,
        "item_description": item_description,
    }


def render_page_image(page):
    pixmap = page.get_pixmap(
        matrix=fitz.Matrix(3.0, 3.0),
        alpha=False
    )

    image_bytes = pixmap.tobytes("png")

    image = Image.open(
        BytesIO(image_bytes)
    ).convert("L")

    image = ImageEnhance.Contrast(image).enhance(1.8)
    image = ImageEnhance.Sharpness(image).enhance(1.5)
    image = image.filter(ImageFilter.SHARPEN)

    return image


def ocr_page(page):
    """
    Run multiple OCR layouts because Walmart pages contain
    both form fields and a table.
    """

    image = render_page_image(page)

    text_psm6 = pytesseract.image_to_string(
        image,
        config="--oem 3 --psm 6"
    )

    text_psm4 = pytesseract.image_to_string(
        image,
        config="--oem 3 --psm 4"
    )

    text_psm11 = pytesseract.image_to_string(
        image,
        config="--oem 3 --psm 11"
    )

    combined_text = (
        text_psm6
        + "\n\n"
        + text_psm4
        + "\n\n"
        + text_psm11
    )

    return clean_ocr_text(combined_text)


def save_or_update_order(
    conn,
    data,
    source_filename,
    restore_deleted=False,
    pdf_source_path=None,
):
    po_number = data["po_number"]

    if not po_number:
        return False

    now = datetime.now().strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    notes = (
        f"Imported from Walmart PDF: "
        f"{source_filename}"
    )

    po_status = get_po_import_status(
        conn,
        "Walmart",
        po_number,
    )

    if po_status == "active":
        print(
            f"Skipped Walmart PO {po_number}: "
            "it is already on the dashboard."
        )

        return "skipped"

    if (
        po_status == "deleted"
        and not restore_deleted
    ):
        print(
            f"Walmart PO {po_number} was "
            "previously deleted."
        )

        return "deleted"

    if po_status == "seen":
        print(
            f"Skipped Walmart PO {po_number}: "
            "it was already imported before."
        )

        return "skipped"

    original_document_path = ""
    original_document_type = ""
    if pdf_source_path is not None:
        source_path = Path(pdf_source_path)
        if source_path.exists():
            try:
                original_document_path = copy_existing_file(
                    source_path,
                    "Walmart",
                    po_number,
                )
                original_document_type = mime_type_for_path(
                    original_document_path
                )
            except Exception:
                original_document_path = ""
                original_document_type = ""

    conn.execute("""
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
            requested_ship_date,
            requested_delivery_date,
            cancel_date,
            destination_name,
            destination_address,
            total_units,
            item_description,
            source_file,
            partner,
            original_document_path,
            original_document_type
        )
        VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?
        )
    """, (
        "Walmart",
        po_number,
        "",
        "",
        "",
        None,
        "Waiting for Appointment",
        notes,
        now,
        data["po_date"],
        data["ship_not_before"],
        data["ship_no_later_than"],
        data["must_arrive_by"],
        data["ship_not_before"],
        data["must_arrive_by"],
        data["ship_no_later_than"],
        data["destination_name"],
        data["destination_address"],
        data["total_units"],
        data["item_description"],
        source_filename,
        "Walmart",
        original_document_path,
        original_document_type,
    ))

    record_po_history(
        conn,
        "Walmart",
        po_number,
        source="Walmart PDF",
        source_document_id=source_filename,
        action="imported",
        notes=notes,
        recorded_at=now,
    )

    return "imported"


def import_walmart_pdf(
    pdf_path,
    restore_deleted=False,
):
    init_db()

    pdf_path = Path(pdf_path)

    if not pdf_path.exists():
        raise FileNotFoundError(
            f"Walmart PDF not found: {pdf_path}"
        )

    DEBUG_FOLDER.mkdir(
        parents=True,
        exist_ok=True
    )

    document = fitz.open(str(pdf_path))
    conn = connect_db()

    imported = 0
    skipped = 0
    deleted_conflicts = []

    try:
        print(
            f"Walmart PDF contains {len(document)} page(s)."
        )

        for page_index in range(len(document)):
            page = document[page_index]
            page_number = page_index + 1

            print(
                f"\nScanning Walmart PDF page "
                f"{page_number} of {len(document)}..."
            )

            text = ocr_page(page)

            debug_file = (
                DEBUG_FOLDER
                / (
                    f"{pdf_path.stem}"
                    f"_page_{page_number}.txt"
                )
            )

            debug_file.write_text(
                text,
                encoding="utf-8",
                errors="ignore"
            )

            data = parse_po_page(text)

            print(
                f"Page {page_number}: "
                f"PO={data['po_number'] or 'NOT FOUND'}, "
                f"Units={data['total_units'] or 'NOT FOUND'}"
            )

            if data["item_description"]:
                print(
                    "Items found:\n"
                    + data["item_description"]
                )
            else:
                print(
                    f"No item rows found on page "
                    f"{page_number}."
                )

            if not data["po_number"]:
                skipped += 1

                print(
                    f"Skipped page {page_number}: "
                    f"PO number was not recognized."
                )

                continue

            saved = save_or_update_order(
                conn,
                data,
                pdf_path.name,
                restore_deleted=restore_deleted,
                pdf_source_path=pdf_path,
            )

            if saved == "imported":
                imported += 1

                print(
                    f"Saved Walmart PO "
                    f"{data['po_number']}."
                )
            elif saved == "deleted":
                skipped += 1
                deleted_conflicts.append({
                    "retailer": "Walmart",
                    "po_number": data["po_number"],
                })
            else:
                skipped += 1

        conn.commit()

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()
        document.close()

    print(
        f"\nWalmart PDF import complete. "
        f"Imported or updated: {imported}. "
        f"Skipped: {skipped}."
    )

    return {
        "imported": imported,
        "skipped": skipped,
        "deleted_conflicts": deleted_conflicts,
    }
