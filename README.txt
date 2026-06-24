Retail Order Dashboard - Runbook
=================================

Warehouse dashboard for Walmart, Costco Canada, Loblaws, Dollar Tree,
Sobeys, and related retailer PO / appointment tracking.

Project folder (server): Z:\retail_order_dashboard
Network path: \\GOUDAS-SERVER\Data\retail_order_dashboard


QUICK START
-----------

1. Install Python 3 from https://www.python.org/downloads/
   (check "Add Python to PATH" during install)

2. First-time setup:
   copy .env.example .env
   Fill in FLASK_SECRET_KEY, DASHBOARD_USERNAME, DASHBOARD_PASSWORD_HASH
   See "Dashboard login setup" below.

3. Install packages:
   py -m pip install -r requirements.txt
   py -m playwright install chromium

4. Run tests before deploy:
   run_tests.bat
   (or: py -m unittest discover -s tests -p "test_*.py" -v)

5. Start the website:
   run_website.bat
   (or: py app.py)

6. Open in Chrome:
   On the same PC:  http://127.0.0.1:5000
   On the network:  http://GOUDAS-SERVER:5000
                    http://<server-ip>:5000

7. Sign in with the username/password from your .env file.


START / STOP
------------

START (production-style, recommended):
  Double-click run_website.bat
  - Installs/updates Python packages
  - Requires .env to exist
  - Runs Waitress on port 5000 (not Flask debug mode)
  - Keep the command window open while the site is running

START (manual):
  cd /d Z:\retail_order_dashboard
  py app.py

STOP:
  In the command window running the dashboard, press Ctrl+C

ONLY ONE COPY should run on port 5000. If the site acts strange:
  netstat -ano | findstr :5000
  taskkill /PID <pid> /F
  Then start run_website.bat again.

Firewall (first time, other PCs cannot connect):
  Right-click allow_firewall.bat -> Run as administrator


DASHBOARD LOGIN SETUP (.env)
----------------------------

Copy the example file:
  copy .env.example .env

Generate a secret key:
  py -c "import secrets; print(secrets.token_hex(32))"

Generate a password hash (replace my-password):
  py -c "from werkzeug.security import generate_password_hash; print(generate_password_hash('my-password'))"

Put in .env:
  FLASK_SECRET_KEY=<64-char hex from first command>
  DASHBOARD_USERNAME=admin
  DASHBOARD_PASSWORD_HASH="<full scrypt:... line in quotes>"

Important: wrap DASHBOARD_PASSWORD_HASH in double quotes because it
contains $ characters.

Never commit .env to git.


WHEN DASHBOARD LOGIN FAILS
--------------------------

Symptom: "Invalid username or password"
  - Confirm DASHBOARD_USERNAME matches what you type
  - Regenerate DASHBOARD_PASSWORD_HASH and paste the FULL line
  - Keep the scrypt: prefix; do not truncate the hash
  - Use double quotes around the hash in .env

Symptom: Page will not load / connection refused
  - Confirm py app.py window is still open
  - Check only one process is on port 5000 (see START / STOP)
  - Run allow_firewall.bat as admin if connecting from another PC

Symptom: CSRF or 400 errors after login
  - Restart py app.py after any .env change
  - Hard-refresh browser (Ctrl+Shift+R)

Symptom: Yellow Werkzeug debugger page
  - An old Flask dev-server copy is still running
  - Kill all processes on port 5000 and restart with py app.py


RUNNING EACH SYNC
-----------------

All sync buttons are on the dashboard top bar. Each opens a Chromium
browser ON THE MACHINE RUNNING py app.py (usually GOUDAS-SERVER).

Auto Sync SPS (Walmart / Dollar Tree via SPS Commerce)
  - Button: Auto Sync SPS
  - Scans SPS Transactions (first 4 pages)
  - Imports New orders; skips Open orders
  - First run: log in when the SPS browser window opens
  - Env vars: SPS_LOGIN_USERNAME, SPS_LOGIN_PASSWORD
  - Optional: SPS_HEADLESS=true after first login

Auto Sync Redwave (Sobeys)
  - Button: Auto Sync Redwave
  - Scans Redwave PO-Inbox for New Sobeys orders
  - Env vars: REDWAVE_LOGIN_USERNAME, REDWAVE_LOGIN_PASSWORD

Sync Loblaw Appointments (C3)
  - Button: Sync Loblaw Appointments
  - Read-only check: waiting Loblaws POs vs C3 reservations
  - Marks matched POs as Scheduled with date/time
  - Env vars: C3_LOGIN_USERNAME, C3_LOGIN_PASSWORD
  - Does NOT import new POs

Sync Costco Appointments
  - Button: Sync Costco Appointments
  - Read-only check: waiting Costco POs vs My Appointments
  - Marks matched POs as Scheduled with date/time
  - Credentials: COSTCO_LOGIN_USERNAME/PASSWORD in .env
    OR costco_secrets.json (gitignored)

Walmart PDF import
  - Drag a queued Walmart PDF onto the dashboard drop zone
  - Or drop files into Imports\Walmart\ and run start_folder_watcher.bat

Deleted POs
  - Dashboard -> Deleted POs
  - Future scans ask before re-importing deleted PO numbers


AUTOMATED TESTS
---------------

Run before every deploy or code change:

  run_tests.bat

Tests cover:
  - PO import dedup and deleted-PO blocking
  - Retailer dropdown on edit (Costco -> Costco Canada)
  - C3 / Costco waiting -> scheduled DB update logic (mock DB)

Do not deploy if tests fail.


BACKUP / RESTORE
----------------

What to back up:
  orders.db          - all PO data (required)
  .env               - dashboard login secret (store securely, not in git)
  costco_secrets.json - Costco portal login (if used)
  Uploads\           - uploaded Walmart PDFs (optional)
  *_browser_profile\ - saved portal login sessions (optional but saves re-login)

Backup (manual, while dashboard is STOPPED):
  1. Stop py app.py (Ctrl+C)
  2. Copy orders.db to a safe folder, e.g.:
     copy orders.db \\backup-server\retail_dashboard\orders_2026-06-23.db
  3. Copy .env and costco_secrets.json separately (secure location)

Backup (while running - acceptable for SQLite):
  copy orders.db orders_backup.db

Restore:
  1. Stop py app.py
  2. Replace orders.db with your backup copy
  3. Restart run_website.bat

If restore fails with "database is locked":
  - Make sure no py app.py or folder_watcher is running
  - Delete orders.db-wal and orders.db-shm if present, then restore again


HTTPS (BEYOND TRUSTED LAN)
--------------------------

The built-in server (Waitress on port 5000) does NOT provide TLS.
For access outside a trusted office LAN, put a reverse proxy in front.

Option A - Caddy (simplest on Windows):
  1. Install Caddy from https://caddyserver.com/download
  2. Create Caddyfile:
       dashboard.yourcompany.com {
         reverse_proxy 127.0.0.1:5000
       }
  3. Run: caddy run
  4. Caddy obtains and renews Let's Encrypt certificates automatically
  5. Keep py app.py bound to 127.0.0.1 only:
       DASHBOARD_HOST=127.0.0.1 in .env

Option B - IIS (Windows Server):
  1. Install IIS + URL Rewrite + Application Request Routing
  2. Bind HTTPS certificate in IIS
  3. Reverse-proxy to http://127.0.0.1:5000
  4. Set DASHBOARD_HOST=127.0.0.1 in .env

Option C - nginx (Linux or WSL):
  1. Terminate TLS on nginx (certbot for Let's Encrypt)
  2. proxy_pass http://127.0.0.1:5000;
  3. Set DASHBOARD_HOST=127.0.0.1 in .env

Also recommended when exposing beyond LAN:
  - Strong dashboard password (rotate regularly)
  - VPN for remote access instead of public port 5000
  - Firewall: only proxy port 443 open, not 5000


OTHER README FILES
------------------

README_PDF_IMPORT.txt      - Walmart PDF drag-and-drop
README_FOLDER_IMPORT.txt   - Auto-import from Imports\Walmart\
README_DRAG_DROP.txt       - Drop zone usage
README_14DAY_DELETE.txt      - Shipped PO auto-hide rule
README_DEBUG.txt           - OCR / PDF troubleshooting
SERVER_SETUP.txt           - Short GOUDAS-SERVER checklist


PORTAL CREDENTIAL OWNERSHIP
---------------------------

Document who owns each portal login and rotate after any exposure:

  Portal          Env vars / file
  --------------  ------------------------------------------
  Dashboard       .env (DASHBOARD_USERNAME, DASHBOARD_PASSWORD_HASH)
  SPS Commerce    SPS_LOGIN_USERNAME, SPS_LOGIN_PASSWORD
  Redwave         REDWAVE_LOGIN_USERNAME, REDWAVE_LOGIN_PASSWORD
  C3 / Loblaws    C3_LOGIN_USERNAME, C3_LOGIN_PASSWORD
  Costco          costco_secrets.json or COSTCO_LOGIN_* in .env

Never store credentials in git or chat logs.
