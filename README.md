# IshmartShop

## Admin dashboard

The dashboard is served by the existing FastAPI application at `http://localhost:8000/admin`.
It uses SQLite at `data/ishmartshop.sqlite3` for products, customers, orders, order items,
status history, and webhook deduplication. On first startup, products are seeded from
`test_menu.json` and remain marked as test data. After that, the database is the menu source
for both the dashboard and the WhatsApp assistant.

Configure `ADMIN_PASSWORD_HASH` and `ADMIN_SESSION_SECRET` in `.env` before signing in.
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
