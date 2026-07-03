# AGENTS.md

## Cursor Cloud specific instructions

Retail Order Dashboard is a single Python/Flask web app (server-rendered Jinja
templates + SQLite `orders.db`). There is no build step and no JS bundler. The
repo's launcher scripts are Windows-only `.bat` files; on this Linux VM run the
underlying Python commands directly (use `python3`, not the Windows `py`).

Dependencies (installed by the startup update script): `pip install -r
requirements.txt` plus `python3 -m playwright install --with-deps chromium`.
Tesseract OCR is NOT installed — it is only needed for scanned-PDF OCR import
and is optional; the dashboard, tests, and all other imports run without it.

### Services

- Dashboard (only required service): `python3 app.py` — serves via Waitress on
  `0.0.0.0:5000` and auto-creates/migrates `orders.db` on startup. Override with
  `DASHBOARD_HOST` / `DASHBOARD_PORT`. There is no separate DB server.
- Retailer sync buttons (SPS/Walmart, Redwave/Sobeys, C3/Loblaws, Costco) and
  the optional `folder_watcher.py` launch Chromium and require real portal
  credentials; they are not needed to run or test the core dashboard.

### Auth / `.env` gotcha (non-obvious)

The app requires a `.env` file (gitignored, so it does NOT persist in the repo)
with `FLASK_SECRET_KEY`, `DASHBOARD_USERNAME`, and `DASHBOARD_PASSWORD_HASH`
before login works — there is no default account and no committed `.env.example`
despite what `README.txt` says. Recreate it if missing, e.g.:

```bash
python3 -c "import secrets;from werkzeug.security import generate_password_hash as g;\
open('.env','w').write(f'FLASK_SECRET_KEY={secrets.token_hex(32)}\nDASHBOARD_USERNAME=admin\nDASHBOARD_PASSWORD_HASH=\"{g(\"admin123\")}\"\n')"
```

`DASHBOARD_PASSWORD_HASH` must be wrapped in double quotes in `.env` (it contains
`$`). All routes are login-protected; POST routes are CSRF-protected via
Flask-WTF, so form posts must include the `csrf_token` hidden field.

### Lint / test

- Tests: `python3 -m unittest discover -s tests -p "test_*.py" -v` (stdlib
  `unittest`, uses temp/mock DBs — no credentials or network needed).
- No linter/formatter is configured in this repo.
