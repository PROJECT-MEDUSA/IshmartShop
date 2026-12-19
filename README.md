# IshmartShop

WhatsApp ordering system for local Nepali restaurants that actually understands mixed English/Nepali conversations.

## Why this exists

Customers already message local shops in informal English, Romanized Nepali, and Nepali script, often with typos, corrections, and missing details. Taking those orders accurately over chat is repetitive for shop owners and easy to get wrong. IshmartShop turns that conversation into a validated cart and an order the owner can review.

## How it works

1. A customer sends a WhatsApp message.
2. WAHA delivers the event to the FastAPI webhook.
3. Gemini proposes a structured conversation plan: intent, operations, reply, and any clarification.
4. Python checks the proposed operations against the live menu and applies valid changes to the cart atomically. Unknown products, unavailable items, and invalid quantities are not accepted.
5. At checkout, Python validates customer details and the service area before creating an order.
6. The owner receives an order notification and can accept or reject from the dashboard or WhatsApp.
7. Customers receive status updates as the order moves through its lifecycle.

## Key technical decisions

- **Hybrid AI, not an autonomous agent:** Gemini interprets language and suggests a plan; it cannot write to the cart, invent catalog entries, choose prices, or create orders. Deterministic Python validates and executes every operation against SQLite. This keeps natural conversation flexible while making order state predictable and testable.
- **Context and recovery:** Conversation history is persisted with the customer's cart. Multi-operation plans support additions, quantity corrections, replacements, exclusions, and undo across turns.
- **Structured output:** Gemini is asked for schema-constrained JSON rather than free-form commands. The backend still validates the result; structured output is an input contract, not a trust boundary.
- **Service-area checks:** Delivery addresses are checked against configured service areas. The demo menu is test data and should be replaced before serving real customers.
- **SQLite is the primary store:** Orders, carts, products, settings, and conversation context use the same SQLite database. MongoDB files are retained only as an optional migration path.

## Demo flow

Use the seeded demo menu (Buff Momo, Chicken Momo, Veg Momo, Chicken Chowmein, Buff Chowmein, Chicken Fried Rice, French Fries, Cold Drinks, and Milk Tea). Each numbered customer message is a separate WhatsApp message; answer checkout prompts as they arrive.

1. **Greeting and menu**
    - Customer: `Namaste, menu cha?`
    - Bot: Lists the current menu and prices.
2. **Multiple items and quantities**
    - Customer: `2 chicken momo ra 1 cold drink`
    - Bot: Adds both items and returns the cart total.
3. **Correction / replace**
    - Customer: `Cold drink ko satta 2 milk tea rakhnu`
    - Bot: Replaces the drink with two Milk Teas and recalculates the total.
4. **Undo**
    - Customer: `undo gara`
    - Bot: Restores the cart snapshot from before the last change.
5. **Availability question**
    - Customer: `Chicken momo cha?`
    - Bot: Answers from the current product availability without adding anything to the cart.
6. **Start checkout**
    - Customer: `checkout`
    - Bot: Requests the missing customer details one at a time.
7. **Provide checkout details**
    - Customer: Reply with the requested name, contact confirmation, delivery or pickup choice, and a Dharan address when prompted.
    - Bot: Summarizes the order and asks for final confirmation.
8. **Service-area rejection**
    - In a separate checkout attempt, provide an address outside Dharan when the address is requested.
    - Bot: Rejects that delivery address and keeps the order from being submitted; use a valid Dharan address or choose pickup to continue.
9. **Place the order**
    - Customer: `confirm`
    - Bot: Creates a pending order and returns its order ID.
10. **Owner review**

- Owner: Receives the order summary in WhatsApp; can reply `accept <order-id>` or `reject <order-id> <reason>`, or make the decision in the admin dashboard.

The service-area rejection is a branch demonstration; run it separately from the successful checkout so the owner notification can be shown for a confirmed order.

## Setup

Requirements: Python 3.11+ and a running WAHA instance. Gemini and WhatsApp credentials are needed for the live conversation demo; the dashboard and core tests use SQLite locally.

```fish
python -m venv venv
source venv/bin/activate.fish
pip install -r requirements.txt
```

Create a `.env` file in the project root and configure:

```dotenv
GEMINI_API_KEY=...
WAHA_URL=http://localhost:3000
WAHA_API_KEY=...
WAHA_SESSION=...
SHOP_OWNER_PHONE=97798XXXXXXXX
ADMIN_PASSWORD_HASH=...
ADMIN_SESSION_SECRET=...
```

Generate the admin password hash with `venv/bin/python admin_auth.py`, then put the printed hash in `.env`. Use a unique random `ADMIN_SESSION_SECRET`. `OWNER_PAIRING_SECRET` is optional if the owner will pair through WhatsApp. `SHOP_DB_PATH` is optional; by default the app stores data in `data/ishmartshop.sqlite3`.

Start the app:

```fish
uvicorn app:app --host 127.0.0.1 --port 8000
```

Set the WAHA message webhook to `https://<reachable-host>/waha` (or `/webhook/waha`) for the message event. For local testing, expose the app through a tunnel reachable by WAHA. Open the dashboard at `http://127.0.0.1:8000/admin` and sign in with the configured password.

Run the test suite with `venv/bin/python -m pytest -q`.

SQLite schema creation and migrations run at startup. On a fresh database, the app seeds products from `test_menu.json`; they are marked as test data and must be replaced with the shop's real menu before production use. To keep data across deployments, mount persistent storage and set `SHOP_DB_PATH` to a file on that volume. Set `ADMIN_COOKIE_SECURE=true` when serving the dashboard over HTTPS.

## Architecture

```text
Customer WhatsApp
       |
       v
WAHA webhook
       |
       v
FastAPI (app.py) <----> Gemini structured plan
       |
       v
Python validation and atomic plan application
       |
       v
SQLite (menu, carts, conversation history, orders)
       +----> Admin dashboard (admin_routes.py)
       +----> Owner WhatsApp notification
```

The dashboard is served at `/admin`; its authenticated API manages orders, products, categories, customizations, and service areas. The WhatsApp handler and conversation logic remain in `app.py`; admin API routes live in `admin_routes.py`.

## Judges / Demo notes

In a 90-second pitch, highlight:

1. **Real mixed-language ordering:** Show an English/Romanized Nepali conversation with a correction and a quantity follow-up.
2. **AI with a deterministic boundary:** Gemini proposes structured operations, while Python validates the live menu and applies the full plan atomically with undo.
3. **A complete shop workflow:** Show the service-area check, pending order in the dashboard, owner approval, and customer status notification.

For a reliable demo, verify WAHA connectivity and the Gemini key first, use a reachable webhook URL, and keep the sample menu loaded. Owner notification delivery depends on the paired/configured owner destination being reachable.
