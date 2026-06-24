from flask import (
    Flask,
    render_template,
    request,
    redirect,
    send_file,
    jsonify,
    url_for,
)
from flask_login import (
    LoginManager,
    UserMixin,
    login_user,
    logout_user,
    current_user,
)
from flask_wtf.csrf import CSRFProtect, generate_csrf
from werkzeug.security import check_password_hash
from werkzeug.utils import secure_filename
from dotenv import load_dotenv
from sps_sync import (
    sps_blueprint,
    initialize_database,
)
from redwave_sync import redwave_blueprint
from c3_sync import c3_blueprint
from costco_sync import costco_blueprint
from import_history import (
    initialize_po_history,
    record_deleted_appointments,
    record_po_history,
)
from po_documents import (
    absolute_document_path,
    resolve_appointment_document,
)

import os
import sqlite3
from pathlib import Path
from datetime import datetime
import csv
import io
import re


# ============================================================
# APPLICATION SETTINGS
# ============================================================

APP_DIR = Path(__file__).resolve().parent
DB_PATH = APP_DIR / "orders.db"

load_dotenv(APP_DIR / ".env")

FORM_RETAILERS = [
    "Walmart",
    "Costco Canada",
    "Loblaws",
    "Dollar Tree Canada",
    "Sobeys",
]

app = Flask(__name__)

# ============================================================
# SECURITY CONFIGURATION
# ============================================================

app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY", "")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["REMEMBER_COOKIE_HTTPONLY"] = True

csrf = CSRFProtect(app)
app.config["WTF_CSRF_ENABLED"] = True

login_manager = LoginManager(app)
login_manager.login_view = "login"


class DashboardUser(UserMixin):
    """Single shared admin user — identity is always 'admin'."""
    id = "admin"


@login_manager.user_loader
def load_user(user_id: str):
    if user_id == "admin":
        return DashboardUser()
    return None


@app.before_request
def require_login():
    """Reject unauthenticated requests before they reach any view."""
    if request.endpoint in ("login", "logout", "static"):
        return
    if not current_user.is_authenticated:
        # Return JSON 401 for API callers so fetch() sees a real error.
        if request.path.startswith("/api/"):
            return jsonify({
                "success": False,
                "message": "Login required.",
            }), 401
        return redirect(url_for("login", next=request.path))


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect("/")

    error = None

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        expected = os.environ.get("DASHBOARD_USERNAME", "")
        pw_hash = os.environ.get("DASHBOARD_PASSWORD_HASH", "")

        if (
            expected
            and pw_hash
            and username == expected
            and check_password_hash(pw_hash, password)
        ):
            login_user(DashboardUser(), remember=True)
            next_url = request.args.get("next") or "/"
            return redirect(next_url)

        error = "Invalid username or password."

    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    logout_user()
    return redirect(url_for("login"))


@app.context_processor
def inject_retailer_options():
    return {"retailer_options": FORM_RETAILERS}


@app.context_processor
def inject_csrf_token():
    return {"csrf_token": generate_csrf}


def retailer_for_form(retailer: str | None) -> str:
    value = (retailer or "").strip()
    if value == "Costco":
        return "Costco Canada"
    return value


# ============================================================
# SPS BLUEPRINT
# ============================================================

app.register_blueprint(
    sps_blueprint
)
app.register_blueprint(
    redwave_blueprint
)
app.register_blueprint(
    c3_blueprint
)
app.register_blueprint(
    costco_blueprint
)

# Adds the SPS tracking columns and history table.
initialize_database()


# ============================================================
# DATABASE HELPERS
# ============================================================

def db() -> sqlite3.Connection:
    connection = sqlite3.connect(
        DB_PATH,
        timeout=30,
    )

    connection.row_factory = sqlite3.Row

    return connection


def init_db() -> None:
    connection = db()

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

    existing_columns = {
        row[1]
        for row in connection.execute(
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

    for column_name, column_type in required_columns.items():
        if column_name not in existing_columns:
            connection.execute(
                f"""
                ALTER TABLE appointments
                ADD COLUMN {column_name} {column_type}
                """
            )

    initialize_po_history(connection)

    connection.commit()
    connection.close()


def sqlite_date_expression(
    column_name: str,
) -> str:
    return f"""
        CASE
            WHEN {column_name} IS NULL
              OR trim({column_name}) = ''
            THEN NULL

            WHEN date({column_name}) IS NOT NULL
            THEN date({column_name})

            WHEN instr({column_name}, '/') > 0
            THEN date(
                substr(
                    {column_name},
                    length({column_name}) - 3,
                    4
                )
                || '-'
                || printf(
                    '%02d',
                    CAST(
                        substr(
                            {column_name},
                            1,
                            instr({column_name}, '/') - 1
                        )
                        AS INTEGER
                    )
                )
                || '-'
                || printf(
                    '%02d',
                    CAST(
                        substr(
                            {column_name},
                            instr({column_name}, '/') + 1,
                            instr(
                                substr(
                                    {column_name},
                                    instr({column_name}, '/') + 1
                                ),
                                '/'
                            ) - 1
                        )
                        AS INTEGER
                    )
                )
            )

            ELSE NULL
        END
    """


# ============================================================
# DASHBOARD
# ============================================================

@app.route("/")
def dashboard():
    init_db()

    retailer = request.args.get(
        "retailer",
        "",
    )

    status = request.args.get(
        "status",
        "",
    )

    search = request.args.get(
        "search",
        "",
    )

    query = """
        SELECT *
        FROM appointments
        WHERE NOT (
            COALESCE(lower(trim(status)), '') IN ('shipped', 'ship')
            AND last_updated IS NOT NULL
            AND trim(last_updated) != ''
            AND datetime(last_updated) <= datetime('now', '-2 days')
        )
    """

    parameters = []

    if retailer:
        query += " AND retailer = ?"
        parameters.append(retailer)

    if status:
        query += " AND status = ?"
        parameters.append(status)

    if search:
        query += """
            AND (
                po_number LIKE ?
                OR dc_store LIKE ?
                OR destination_name LIKE ?
                OR destination_address LIKE ?
                OR retailer LIKE ?
                OR partner LIKE ?
                OR source_document_id LIKE ?
                OR source_id LIKE ?
            )
        """

        search_value = f"%{search}%"

        parameters.extend([
            search_value,
            search_value,
            search_value,
            search_value,
            search_value,
            search_value,
            search_value,
            search_value,
        ])

    appointment_date_sort = sqlite_date_expression(
        "appointment_date"
    )

    ship_no_later_sort = sqlite_date_expression(
        "ship_no_later_than"
    )

    must_arrive_sort = sqlite_date_expression(
        "must_arrive_by"
    )

    # Sort by the next important date:
    # appointment date first, otherwise ship-no-later,
    # then must-arrive as the fallback/tie-breaker.
    query += f"""
        ORDER BY
            CASE
                WHEN COALESCE(
                    {appointment_date_sort},
                    {ship_no_later_sort},
                    {must_arrive_sort}
                ) IS NULL
                THEN 1
                ELSE 0
            END,

            COALESCE(
                {appointment_date_sort},
                {ship_no_later_sort},
                {must_arrive_sort}
            ) ASC,

            CASE
                WHEN {appointment_date_sort} IS NULL
                THEN {must_arrive_sort}
                ELSE NULL
            END ASC,

            last_updated DESC
    """

    connection = db()

    rows = connection.execute(
        query,
        parameters,
    ).fetchall()

    connection.close()

    return render_template(
        "dashboard.html",
        rows=rows,
        retailer=retailer,
        status=status,
        search=search,
        retailer_options=FORM_RETAILERS,
    )


# ============================================================
# WALMART PDF IMPORT
# ============================================================

@app.route(
    "/upload-walmart-pdf",
    methods=["POST"],
)
def upload_walmart_pdf():
    uploaded_file = request.files.get(
        "file"
    )

    if not uploaded_file:
        return jsonify({
            "ok": False,
            "message": "No file uploaded.",
        }), 400

    original_filename = (
        uploaded_file.filename or ""
    )

    if not original_filename.lower().endswith(
        ".pdf"
    ):
        return jsonify({
            "ok": False,
            "message": "Please upload a PDF file.",
        }), 400

    uploads_directory = APP_DIR / "Uploads"

    uploads_directory.mkdir(
        parents=True,
        exist_ok=True,
    )

    safe_filename = secure_filename(
        original_filename
    )

    if not safe_filename:
        safe_filename = (
            "walmart_upload_"
            + datetime.now().strftime(
                "%Y%m%d_%H%M%S"
            )
            + ".pdf"
        )

    save_path = (
        uploads_directory
        / safe_filename
    )

    uploaded_file.save(
        save_path
    )

    try:
        from pdf_parser import import_walmart_pdf

        restore_deleted = (
            request.form.get(
                "restore_deleted",
                "",
            ).lower()
            == "true"
        )

        result = import_walmart_pdf(
            save_path,
            restore_deleted=restore_deleted,
        )

        imported = int(
            result.get(
                "imported",
                0,
            )
        )

        skipped = int(
            result.get(
                "skipped",
                0,
            )
        )

        deleted_conflicts = result.get(
            "deleted_conflicts",
            [],
        )

        requires_confirmation = (
            bool(deleted_conflicts)
            and not restore_deleted
        )

        return jsonify({
            "ok": True,
            "message": (
                f"PDF import complete: "
                f"{imported} POs imported, "
                f"{skipped} pages skipped."
            ),
            "imported": imported,
            "skipped": skipped,
            "deleted_conflicts": deleted_conflicts,
            "deleted_conflicts_count": len(
                deleted_conflicts
            ),
            "requires_confirmation": (
                requires_confirmation
            ),
        })

    except Exception as error:
        return jsonify({
            "ok": False,
            "message": (
                "PDF import failed: "
                + str(error)
            ),
        }), 500


# ============================================================
# ORDER DETAILS
# ============================================================

def parse_item_description(
    item_description: str,
) -> list[dict[str, str]]:
    text = (item_description or "").strip()

    if not text:
        return []

    item_rows: list[dict[str, str]] = []

    sps_pattern = re.compile(
        r"(?P<item>[A-Za-z0-9.-]+)\s*\|\s*"
        r"Qty(?:\s+(?P<quantity>[0-9,.]+(?:\.[0-9]+)?))?"
        r"(?:\s+(?P<uom>[A-Za-z0-9]+))?\s*\|\s*"
        r"(?P<description>.*?)(?="
        r"\s+[A-Za-z0-9.-]+\s*\|\s*Qty"
        r"(?:\s+[0-9,.]+(?:\.[0-9]+)?)?"
        r"(?:\s+[A-Za-z0-9]+)?\s*\|"
        r"|$)",
        re.IGNORECASE | re.DOTALL,
    )

    for match in sps_pattern.finditer(text):
        description = re.sub(
            r"\s+",
            " ",
            match.group("description") or "",
        ).strip()

        item_rows.append({
            "item_number": match.group("item") or "",
            "walmart_item": "",
            "quantity": match.group("quantity") or "",
            "uom": match.group("uom") or "",
            "description": description,
        })

    if item_rows:
        return item_rows

    walmart_pattern = re.compile(
        r"Item\s+(?P<item>[A-Za-z0-9.-]+)\s*\|\s*"
        r"Walmart\s+Item\s+"
        r"(?P<walmart_item>[A-Za-z0-9.-]+)\s*\|\s*"
        r"Qty\s+(?P<quantity>[0-9,.]+(?:\.[0-9]+)?)"
        r"(?:\s+(?P<uom>[A-Za-z0-9]+))?",
        re.IGNORECASE,
    )

    for match in walmart_pattern.finditer(text):
        item_rows.append({
            "item_number": match.group("item") or "",
            "walmart_item": match.group("walmart_item") or "",
            "quantity": match.group("quantity") or "",
            "uom": match.group("uom") or "",
            "description": "",
        })

    if item_rows:
        return item_rows

    # Redwave fallback:
    # Some rows arrive as one long string like:
    # "MrGoudas Table Salt 12X1KG MrGoudas Rice ... 1X8KG ..."
    # with no delimiters/qty markers. Split by trailing pack token.
    pack_token = re.compile(
        r"^\d+(?:\.\d+)?[xX]\d+(?:\.\d+)?(?:KG|G|LB|L|ML|OZ)$",
        re.IGNORECASE,
    )
    words = text.split()
    current: list[str] = []
    redwave_lines: list[str] = []

    for word in words:
        current.append(word)
        normalized_word = re.sub(r"[^A-Za-z0-9.xX]", "", word)
        if pack_token.match(normalized_word):
            line = " ".join(current).strip()
            if line:
                redwave_lines.append(line)
            current = []

    if current and redwave_lines:
        # Attach any trailing text to the last parsed line.
        redwave_lines[-1] = (
            redwave_lines[-1] + " " + " ".join(current).strip()
        ).strip()

    if redwave_lines:
        for line in redwave_lines:
            item_rows.append(
                {
                    "item_number": "",
                    "walmart_item": "",
                    "quantity": "",
                    "uom": "",
                    "description": line,
                }
            )

    return item_rows

@app.route(
    "/details/<int:item_id>"
)
def details(item_id: int):
    init_db()

    connection = db()

    item = connection.execute(
        """
        SELECT *
        FROM appointments
        WHERE id = ?
        """,
        (item_id,),
    ).fetchone()

    connection.close()

    if not item:
        return """
            <h2>Order not found</h2>
            <p><a href="/">Back</a></p>
        """, 404

    document = resolve_appointment_document(item)

    return render_template(
        "details.html",
        item=item,
        item_rows=parse_item_description(
            item["item_description"]
        ),
        document=document,
    )


@app.route(
    "/details/<int:item_id>/document"
)
def details_document(item_id: int):
    init_db()

    connection = db()
    item = connection.execute(
        """
        SELECT *
        FROM appointments
        WHERE id = ?
        """,
        (item_id,),
    ).fetchone()
    connection.close()

    if not item:
        return "Order not found", 404

    document = resolve_appointment_document(item)
    if not document:
        return "Original PO document not found", 404

    try:
        file_path = absolute_document_path(
            document["relative_path"]
        )
    except ValueError:
        return "Invalid document path", 403

    if not file_path.exists():
        return "Original PO document file missing", 404

    return send_file(
        file_path,
        mimetype=document["mime_type"],
        as_attachment=False,
        download_name=document["label"],
    )


# ============================================================
# ADD ORDER
# ============================================================

@app.route(
    "/add",
    methods=["GET", "POST"],
)
def add():
    init_db()

    if request.method == "POST":
        connection = db()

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
                partner,
                requested_ship_date,
                requested_delivery_date,
                cancel_date,
                item_description
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                request.form.get(
                    "retailer",
                    "",
                ),
                request.form.get(
                    "po_number",
                    "",
                ),
                request.form.get(
                    "appointment_date",
                    "",
                ),
                request.form.get(
                    "appointment_time",
                    "",
                ),
                request.form.get(
                    "dc_store",
                    "",
                ),
                (
                    request.form.get(
                        "pallets"
                    )
                    or None
                ),
                request.form.get(
                    "status",
                    "Waiting for Appointment",
                ),
                request.form.get(
                    "notes",
                    "",
                ),
                datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                request.form.get(
                    "po_date",
                    "",
                ),
                request.form.get(
                    "ship_not_before",
                    "",
                ),
                request.form.get(
                    "ship_no_later_than",
                    "",
                ),
                request.form.get(
                    "must_arrive_by",
                    "",
                ),
                request.form.get(
                    "destination_name",
                    "",
                ),
                request.form.get(
                    "destination_address",
                    "",
                ),
                request.form.get(
                    "total_units",
                    "",
                ),
                request.form.get(
                    "partner",
                    "",
                ),
                request.form.get(
                    "requested_ship_date",
                    "",
                ),
                request.form.get(
                    "requested_delivery_date",
                    "",
                ),
                request.form.get(
                    "cancel_date",
                    "",
                ),
                request.form.get(
                    "item_description",
                    "",
                ),
            ),
        )

        record_po_history(
            connection,
            request.form.get(
                "retailer",
                "",
            ),
            request.form.get(
                "po_number",
                "",
            ),
            source="manual",
            action="manual",
            notes="Manually added from dashboard.",
        )

        connection.commit()
        connection.close()

        return redirect("/")

    return render_template(
        "form.html",
        item=None,
        retailers=FORM_RETAILERS,
        selected_retailer="",
    )


# ============================================================
# EDIT ORDER
# ============================================================

@app.route(
    "/edit/<int:item_id>",
    methods=["GET", "POST"],
)
def edit(item_id: int):
    init_db()

    connection = db()

    if request.method == "POST":
        existing = connection.execute(
            """
            SELECT *
            FROM appointments
            WHERE id = ?
            """,
            (item_id,),
        ).fetchone()

        if not existing:
            connection.close()
            return """
                <h2>Order not found</h2>
                <p><a href="/">Back</a></p>
            """, 404

        connection.execute(
            """
            UPDATE appointments
            SET
                retailer = ?,
                po_number = ?,
                appointment_date = ?,
                appointment_time = ?,
                dc_store = ?,
                pallets = ?,
                status = ?,
                notes = ?,
                last_updated = ?,
                po_date = ?,
                ship_not_before = ?,
                ship_no_later_than = ?,
                must_arrive_by = ?,
                destination_name = ?,
                destination_address = ?,
                total_units = ?,
                partner = ?,
                requested_ship_date = ?,
                requested_delivery_date = ?,
                cancel_date = ?,
                item_description = ?
            WHERE id = ?
            """,
            (
                request.form.get(
                    "retailer",
                    "",
                ),
                request.form.get(
                    "po_number",
                    "",
                ),
                request.form.get(
                    "appointment_date",
                    "",
                ),
                request.form.get(
                    "appointment_time",
                    "",
                ),
                request.form.get(
                    "dc_store",
                    "",
                ),
                (
                    request.form.get(
                        "pallets"
                    )
                    or None
                ),
                request.form.get(
                    "status",
                    "Waiting for Appointment",
                ),
                request.form.get(
                    "notes",
                    "",
                ),
                datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                request.form.get(
                    "po_date",
                    "",
                ),
                request.form.get(
                    "ship_not_before",
                    "",
                ),
                request.form.get(
                    "ship_no_later_than",
                    "",
                ),
                request.form.get(
                    "must_arrive_by",
                    "",
                ),
                request.form.get(
                    "destination_name",
                    "",
                ),
                request.form.get(
                    "destination_address",
                    "",
                ),
                request.form.get(
                    "total_units",
                    "",
                ),
                existing["partner"] or "",
                existing["requested_ship_date"] or "",
                existing["requested_delivery_date"] or "",
                existing["cancel_date"] or "",
                existing["item_description"] or "",
                item_id,
            ),
        )

        record_po_history(
            connection,
            request.form.get(
                "retailer",
                "",
            ),
            request.form.get(
                "po_number",
                "",
            ),
            source="manual",
            action="manual",
            notes="Manually edited from dashboard.",
        )

        connection.commit()
        connection.close()

        return redirect("/")

    item = connection.execute(
        """
        SELECT *
        FROM appointments
        WHERE id = ?
        """,
        (item_id,),
    ).fetchone()

    connection.close()

    if not item:
        return """
            <h2>Order not found</h2>
            <p><a href="/">Back</a></p>
        """, 404

    db_retailer = item["retailer"] or ""
    selected_retailer = retailer_for_form(db_retailer)

    return render_template(
        "form.html",
        item=item,
        retailers=FORM_RETAILERS,
        selected_retailer=selected_retailer,
    )


# ============================================================
# DELETE ONE ORDER
# ============================================================

@app.route(
    "/delete/<int:item_id>",
    methods=["POST"],
)
def delete(item_id: int):
    init_db()

    connection = db()

    record_deleted_appointments(
        connection,
        [item_id],
    )

    connection.execute(
        """
        DELETE FROM appointments
        WHERE id = ?
        """,
        (item_id,),
    )

    connection.commit()
    connection.close()

    return redirect("/")


# ============================================================
# DELETE SELECTED ORDERS
# ============================================================

@app.route(
    "/delete-selected",
    methods=["POST"],
)
def delete_selected():
    init_db()

    selected_ids = request.form.getlist(
        "selected_ids"
    )

    if selected_ids:
        item_ids = [
            int(item_id)
            for item_id in selected_ids
            if item_id.isdigit()
        ]

        if not item_ids:
            return redirect("/")

        placeholders = ",".join(
            ["?"] * len(item_ids)
        )

        connection = db()

        record_deleted_appointments(
            connection,
            item_ids,
        )

        connection.execute(
            f"""
            DELETE FROM appointments
            WHERE id IN ({placeholders})
            """,
            item_ids,
        )

        connection.commit()
        connection.close()

    return redirect("/")


# ============================================================
# DELETED PO HISTORY
# ============================================================

@app.route("/deleted-pos")
def deleted_pos():
    init_db()

    connection = db()

    rows = connection.execute(
        """
        SELECT
            retailer,
            po_number,
            source,
            source_document_id,
            notes,
            recorded_at
        FROM po_import_history
        WHERE action = 'deleted'
        ORDER BY recorded_at DESC
        """
    ).fetchall()

    connection.close()

    return render_template(
        "deleted_pos.html",
        rows=rows,
    )


# ============================================================
# EXPORT CSV
# ============================================================

@app.route("/export")
def export_csv():
    init_db()

    connection = db()

    rows = connection.execute(
        """
        SELECT *
        FROM appointments
        ORDER BY last_updated DESC
        """
    ).fetchall()

    connection.close()

    output = io.StringIO()

    writer = csv.writer(
        output
    )

    writer.writerow([
        "Retailer",
        "Partner",
        "PO Number",
        "Destination",
        "Address",
        "PO Date",
        "Ship Not Before",
        "Ship No Later Than",
        "Must Arrive By",
        "Requested Ship Date",
        "Requested Delivery Date",
        "Cancel Date",
        "Appointment Date",
        "Appointment Time",
        "DC/Store",
        "Units",
        "Pallets",
        "Status",
        "Item Description",
        "Notes",
        "Source",
        "SPS Document ID",
        "SPS Source ID",
        "SPS Source Status",
        "Last Updated",
    ])

    for row in rows:
        writer.writerow([
            row["retailer"],
            row["partner"],
            row["po_number"],
            row["destination_name"],
            row["destination_address"],
            row["po_date"],
            row["ship_not_before"],
            row["ship_no_later_than"],
            row["must_arrive_by"],
            row["requested_ship_date"],
            row["requested_delivery_date"],
            row["cancel_date"],
            row["appointment_date"],
            row["appointment_time"],
            row["dc_store"],
            row["total_units"],
            row["pallets"],
            row["status"],
            row["item_description"],
            row["notes"],
            row["source"],
            row["source_document_id"],
            row["source_id"],
            row["source_status"],
            row["last_updated"],
        ])

    csv_bytes = io.BytesIO(
        output.getvalue().encode(
            "utf-8-sig"
        )
    )

    return send_file(
        csv_bytes,
        mimetype="text/csv",
        as_attachment=True,
        download_name=(
            "retail_order_dashboard.csv"
        ),
    )


# ============================================================
# START FLASK
# ============================================================

if __name__ == "__main__":
    init_db()

    from waitress import serve

    host = os.environ.get("DASHBOARD_HOST", "0.0.0.0")
    port = int(os.environ.get("DASHBOARD_PORT", "5000"))

    print(
        f"Starting Retail Order Dashboard on http://{host}:{port}",
        flush=True,
    )

    serve(app, host=host, port=port)
