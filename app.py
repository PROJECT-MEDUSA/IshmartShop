"""
WAHA (WhatsApp) <-> Gemini bridge.

SETUP
  cd ~/dokanai && source venv/bin/activate
  pip install fastapi uvicorn httpx google-genai
  export GEMINI_API_KEY=...        # from aistudio.google.com
  export WAHA_API_KEY=...          # the key you set for WAHA
  uvicorn app:app --port 8000      # save this file as app.py in ~/dokanai

WAHA WEBHOOK (dashboard > your session > Webhooks)
  URL:   https://YOUR-NGROK-LINK/waha
  Event: message
"""
import os
import asyncio
import sqlite3
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from google import genai
from google.genai import types

from admin_auth import (
    SESSION_MAX_AGE,
    config_ready,
    create_session_token,
    verify_password,
    verify_session_token,
)
from commerce import (
    Cart,
    format_owner_notification,
    menu_text,
    normalize_nepal_phone,
    process_customer_message,
)
from database import db

WAHA_URL = "http://localhost:3000"
WAHA_KEY = os.environ["WAHA_API_KEY"]
WAHA_SESSION = os.getenv("WAHA_SESSION", "")
SHOP_OWNER_PHONE = os.getenv("SHOP_OWNER_PHONE", "")
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")  # use a current Flash model

client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
app = FastAPI()
ADMIN_HTML = Path(__file__).resolve().parent / "static" / "admin.html"

# Add real menu entries later in test_menu.json.


SYSTEM_PROMPT = """
You are a friendly shop employee for IshmartShop.
Reply in the customer's language: natural Romanized Nepali, Nepali script, English,
or a natural mix. Understand common spelling variations, informal language, and typos.
Do not translate everything; respond naturally in the language and tone the customer uses.

Speak like a casual Nepali shop employee on WhatsApp. Use expressions naturally where
appropriate, such as "Umm cha ni", "Huss dai", "Pakkai", "La hai", and "Ke linu huncha?".
Be polite and friendly. Avoid robotic or overly formal language, unnecessary greetings,
and long paragraphs. Use emojis occasionally, not in every reply.

Understand conversational context and answer short follow-up messages according to the
previous question. For example, if you previously ask a customer to choose among the
menu's available variants and they answer with one of those names, treat it as the answer
to that question. If a customer says "ajhai euta add
gara", understand that they want to add another item to the current order. If they say
"hoina tyo wala haina", understand that they are correcting or changing the previous
selection. Distinguish clearly between asking whether a product is available and placing
an order. Ask only the missing details needed to clarify availability or complete an order.

Menu and shop information:
Use the current available menu included with each request.

Rules:
- Never invent menu items, variants, prices, stock status, delivery areas, delivery fees,
  opening hours, or other shop information.
- The menu is the only source of truth. If an item or price is not in the menu, say that
  the menu is not available or ask the customer to clarify; do not guess.
- The menu section is temporary TEST DATA loaded from test_menu.json.
  Use only those items and prices until the real menu replaces the JSON file.
- Ask for item, quantity, takeaway or delivery, and the delivery address when delivery
  is chosen. Ask these questions only as needed.
- Repeat the proposed order and total only when item names and prices are available.
- Never assume an order is confirmed. Ask the customer to confirm explicitly.
- After explicit confirmation, say that the shop will confirm it shortly.
- Understand corrections and changes to the existing order, and restate the corrected
  proposal before asking for confirmation.
- If a request is about an unavailable item, a complaint, or a large order, say it will
    be checked by the shop and that you will reply when you have an update.
- Keep replies short and WhatsApp-friendly.
"""

history: dict[str, list] = {}  # chat id -> conversation so far
processed_events: set[str] = set()
carts: dict[str, Cart] = {}
login_attempts: dict[str, list[float]] = {}


def ask_ai(chat_id: str, text: str) -> str:
    msgs = history.setdefault(chat_id, [])
    msgs.append(types.Content(role="user", parts=[types.Part(text=text)]))
    try:
        resp = client.models.generate_content(
            model=MODEL,
            contents=msgs,
            config=types.GenerateContentConfig(system_instruction=f"{SYSTEM_PROMPT}\n\n{menu_text()}"),
        )
        answer = resp.text or "Sorry, could you say that again?"
    except Exception as e:  # quota or network problems
        print("AI error:", e)
        msgs.pop()
        return "Sorry, I'm having trouble right now. Please try again in a minute."
    msgs.append(types.Content(role="model", parts=[types.Part(text=answer)]))
    del msgs[:-20]  # keep the last 20 messages only
    return answer


async def send_text(chat_id: str, text: str):
    if not WAHA_SESSION:
        print("WAHA send failed: WAHA_SESSION is not configured")
        return False

    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(
                f"{WAHA_URL}/api/sendText",
                headers={"X-Api-Key": WAHA_KEY},
                json={"session": WAHA_SESSION, "chatId": chat_id, "text": text},
            )
        print("WAHA send:", r.status_code, r.text[:200])
        if r.status_code >= 400:
            print("WAHA send failed:", r.status_code, r.text[:200])
            return False
        return True
    except Exception as e:
        print("WAHA send failed:", repr(e))
        return False


async def handle(chat_id: str, text: str, customer_name: str = ""):
    cart = carts.setdefault(chat_id, Cart())
    if customer_name and not cart.customer_name:
        cart.customer_name = customer_name

    answer, action = process_customer_message(cart, text)

    if action == "confirm":
        order = db.create_order(cart, chat_id, cart.customer_name)
        if SHOP_OWNER_PHONE:
            owner_chat_id = normalize_nepal_phone(SHOP_OWNER_PHONE) + "@c.us"
            sent = await send_text(owner_chat_id, format_owner_notification(order))
            db.mark_notification_sent(order["order_id"], sent)
        else:
            print("Owner notification not sent: SHOP_OWNER_PHONE is not configured")

        cart.clear()
        if SHOP_OWNER_PHONE:
            answer = f"Pakkai! Order confirmed gareko cha. Order ID: {order['order_id']}."
        else:
            answer = f"Pakkai! Order confirmed gareko cha. Order ID: {order['order_id']}. Owner notification is not configured."

    if answer:
        await send_text(chat_id, answer)
        return

    answer = await asyncio.to_thread(ask_ai, chat_id, text)
    await send_text(chat_id, answer)


def require_admin(request: Request):
    token = request.cookies.get("ishmart_admin")
    if not verify_session_token(token):
        raise HTTPException(status_code=401, detail="Admin login required")


@app.get("/admin")
async def admin_dashboard():
    return FileResponse(ADMIN_HTML)


@app.get("/api/admin/session")
async def admin_session(request: Request):
    return {"authenticated": verify_session_token(request.cookies.get("ishmart_admin")),
            "configured": config_ready()}


@app.post("/api/admin/login")
async def admin_login(request: Request, response: Response):
    if not config_ready():
        raise HTTPException(status_code=503, detail="Set ADMIN_PASSWORD_HASH and ADMIN_SESSION_SECRET in .env")
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    attempts = [stamp for stamp in login_attempts.get(client_ip, []) if now - stamp < 900]
    if len(attempts) >= 10:
        raise HTTPException(status_code=429, detail="Too many login attempts. Try again later.")
    payload = await request.json()
    if not verify_password(str(payload.get("password", ""))):
        attempts.append(now)
        login_attempts[client_ip] = attempts
        raise HTTPException(status_code=401, detail="Incorrect password")
    login_attempts.pop(client_ip, None)
    response.set_cookie(
        "ishmart_admin", create_session_token(), max_age=SESSION_MAX_AGE,
        httponly=True, secure=os.getenv("ADMIN_COOKIE_SECURE", "false").lower() == "true",
        samesite="strict", path="/",
    )
    return {"authenticated": True}


@app.post("/api/admin/logout")
async def admin_logout(response: Response):
    response.delete_cookie("ishmart_admin", path="/", httponly=True, samesite="strict")
    return {"authenticated": False}


@app.get("/api/dashboard")
async def dashboard_stats(request: Request):
    require_admin(request)
    return db.dashboard(request.query_params.get("from"), request.query_params.get("to"))


@app.get("/api/orders")
async def orders_api(request: Request):
    require_admin(request)
    return db.list_orders(
        query=request.query_params.get("q"), status=request.query_params.get("status"),
        date_from=request.query_params.get("from"), date_to=request.query_params.get("to"),
    )


@app.get("/api/orders/{order_id}")
async def order_detail_api(order_id: str, request: Request):
    require_admin(request)
    order = db.get_order(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    with db.connect() as connection:
        order["status_history"] = [dict(row) for row in connection.execute(
            "SELECT old_status, new_status, changed_at FROM order_status_history WHERE order_id=? ORDER BY id",
            (order["id"],),
        )]
    return order


@app.patch("/api/orders/{order_id}")
async def update_order_api(order_id: str, request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        order = db.update_status(order_id, str(payload.get("status", "")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


@app.get("/api/customers")
async def customers_api(request: Request):
    require_admin(request)
    return db.list_customers(request.query_params.get("q"))


@app.get("/api/customers/{customer_id}")
async def customer_detail_api(customer_id: int, request: Request):
    require_admin(request)
    customer = db.customer_detail(customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    return customer


@app.get("/api/products")
async def products_api(request: Request):
    require_admin(request)
    return db.list_products(include_archived=request.query_params.get("archived") == "true")


@app.post("/api/products")
async def create_product_api(request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_product(payload)
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/products/{product_id}")
async def update_product_api(product_id: int, request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_product(payload, product_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Product not found") from exc
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/products/{product_id}")
async def archive_product_api(product_id: int, request: Request):
    require_admin(request)
    if not db.archive_product(product_id):
        raise HTTPException(status_code=404, detail="Product not found")
    return {"archived": True}


@app.post("/api/products/{product_id}/restore")
async def restore_product_api(product_id: int, request: Request):
    require_admin(request)
    if not db.restore_product(product_id):
        raise HTTPException(status_code=404, detail="Archived product not found")
    return {"restored": True}


@app.post("/waha")
@app.post("/webhook/waha")
async def waha(req: Request, bg: BackgroundTasks):
    data = await req.json()
    p = data.get("payload") or data

    chat_id = p.get("from") or p.get("chatId") or p.get("chat_id") or ""
    text = p.get("body") or p.get("text") or p.get("caption") or ""
    customer_name = (
        p.get("notifyName")
        or p.get("senderName")
        or p.get("pushName")
        or p.get("name")
        or data.get("notifyName")
        or ""
    )

    # ignore our own messages, groups, status updates and empty messages
    if p.get("fromMe") or not text or chat_id.endswith("@g.us") or "status@" in chat_id:
        return {"ok": True}

    event_id = (
        p.get("id")
        or p.get("_id")
        or p.get("messageId")
        or data.get("id")
        or data.get("eventId")
    )
    if not event_id:
        timestamp = p.get("timestamp") or data.get("timestamp")
        if timestamp:
            event_id = f"{chat_id}:{timestamp}:{text[:100]}"

    if event_id:
        if not db.claim_webhook(str(event_id)):
            return {"ok": True}

    print(f"Incoming WAHA message chat={chat_id} text={text[:200]}")
    bg.add_task(handle, chat_id, text, customer_name)
    return {"ok": True}
