# IshmartShop

## Admin dashboard

The dashboard is served by the existing FastAPI application at `http://localhost:8000/admin`.
The app uses SQLite for WhatsApp order writes and admin API reads. By default the database is
`data/ishmartshop.sqlite3` locally and on Render. Set `SHOP_DB_PATH` to an explicit SQLite file
path to keep using an existing database or a mounted disk. To persist Render data across deploys,
attach a disk mounted at `/var/data` and set `SHOP_DB_PATH=/var/data/ishmartshop.sqlite3`.
SQLite schema creation and migrations run automatically at startup. On first startup, products
are seeded from `test_menu.json` and remain marked as test data.

Configure `ADMIN_PASSWORD_HASH` and `ADMIN_SESSION_SECRET` in `.env` before signing in.

Order acceptance and rejection are available in the authenticated dashboard. Customer notification delivery state is stored per decision; failed notifications can be retried from the order details. The current authentication configuration represents one shared admin account, so order attribution is recorded as `admin` rather than a distinct staff username.

Delivery service areas are editable from Settings and are used by both WhatsApp checkout validation and order persistence.

Generate a password hash interactively with:

```fish
venv/bin/python admin_auth.py
```

Paste the printed hash into `ADMIN_PASSWORD_HASH`. Set `ADMIN_SESSION_SECRET` to a unique
random value. For HTTPS deployments, set `ADMIN_COOKIE_SECURE=true`.

Start the app with:

```fish
source venv/bin/activate.fish
uvicorn app:app --host 127.0.0.1 --port 8000
```
