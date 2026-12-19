# IshmartShop

## Admin dashboard

The dashboard is served by the existing FastAPI application at `http://localhost:8000/admin`.
The app uses one shared repository for WhatsApp order writes and admin API reads. Without
`MONGODB_URI`, that repository is SQLite at `data/ishmartshop.sqlite3`; when `MONGODB_URI` is
configured, it uses MongoDB. A configured but unavailable MongoDB now prevents startup rather
than silently writing orders to a different SQLite store. Products, customers, orders, order
items, status history, business settings, and webhook deduplication all use the selected store.
On first startup, products are seeded from `test_menu.json` and remain marked as test data.

Configure `ADMIN_PASSWORD_HASH` and `ADMIN_SESSION_SECRET` in `.env` before signing in.

MongoDB Atlas setup:

- Set `MONGODB_URI` to your Atlas connection string in local `.env` or the Render environment.
- Optionally set `MONGODB_DB_NAME` (default: `ishmartshop`).
- Keep `SHOP_DB_PATH` pointing to the existing SQLite file. It is retained and imported once when MongoDB is first used. After migration, MongoDB is the live store; do not run concurrent app instances with different storage configuration.
- Do not commit the URI or credentials.
- On Render, add `MONGODB_URI` in the service's Environment settings and redeploy. Confirm the deployment has the expected Mongo database and network access before sending real orders.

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
