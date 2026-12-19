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
import hmac
import os
import asyncio
import hashlib
import json
import sqlite3
import time
import unicodedata
from pathlib import Path
import re
from urllib.parse import quote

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
    _verified_sender_phone,
    apply_conversation_plan,
    classify_customer_intent,
    format_owner_notification,
    menu_text,
    normalize_nepal_phone,
    process_customer_message,
)
from database import db

ADMIN_HTML = Path(__file__).resolve().parent / "static" / "admin.html"
WAHA_URL = os.getenv("WAHA_URL", "http://localhost:3000").rstrip("/")
WAHA_KEY = os.getenv("WAHA_API_KEY", "")
WAHA_SESSION = os.getenv("WAHA_SESSION", "")
SHOP_OWNER_PHONE = os.getenv("SHOP_OWNER_PHONE", "")
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
client = genai.Client(api_key=GEMINI_KEY) if GEMINI_KEY else None
app = FastAPI()
login_attempts: dict[str, list[float]] = {}
owner_pairing_attempts: dict[str, list[float]] = {}
owner_lid_cache: dict[str, dict] = {}


CONVERSATION_PLAN_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "intent": {
            "type": "STRING",
            "enum": ["greeting", "small_talk", "menu", "availability", "add", "set_quantity", "remove", "replace", "exclude", "order_all", "undo", "clear", "cart", "total", "checkout", "customize", "note", "order_status", "clarify", "reply", "unknown"],
        },
        "operations": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "enum": ["add", "set_quantity", "remove", "replace", "exclude", "order_all", "undo", "clear", "note", "customize", "add_extra", "availability"]},
                    "product": {"type": "STRING"},
                    "target": {"type": "STRING"},
                    "quantity": {"type": "INTEGER", "nullable": True},
                    "note": {"type": "STRING"},
                },
                "required": ["action", "product", "target", "quantity", "note"],
            },
        },
        "reply": {"type": "STRING"},
        "clarification": {"type": "STRING"},
    },
    "required": ["intent", "operations", "reply", "clarification"],
}


def ask_ai(text: str, cart: Cart) -> dict:
    if client is None:
        return {"intent": "unknown"}

        history = cart.conversation_history[-12:]
        products = db.list_products(include_archived=False)
        menu = [{"name": product["name"], "aliases": product.get("aliases", []), "price": product["price"], "available": bool(product.get("available"))} for product in products]
        options = db.list_customizations(include_unavailable=False) if hasattr(db, "list_customizations") else []
        configured_addons = [{"name": option["name"], "price": option.get("price")} for option in options]
        recent_orders = db.list_customer_orders(cart.customer_chat_id, limit=3) if cart.customer_chat_id and hasattr(db, "list_customer_orders") else []
        order_context = [
            {"order_id": order.get("order_id"), "status": order.get("status"),
             "items": [{"name": item.get("name") or item.get("product_name"), "quantity": item.get("quantity")} for item in order.get("items", [])]}
            for order in recent_orders
        ]
        prompt = f"""
You interpret a customer's conversation with IshmartShop. Return JSON matching the supplied schema.
Understand English, Nepali, Romanized Nepali, mixed language, informal speech, typos, short replies,
corrections, exclusions, and references to prior turns. Interpret intent in context, not by isolated
keywords. The conversation messages are ordered oldest to newest; the last entry is the current message.

Plan rules:
- Propose operations only. Python validates the live menu, quantities, availability and all mutations.
- Product labels in operations should be copied from the live catalog's canonical name. Never invent products or prices.
- Use set_quantity when correcting/replacing a quantity; do not add a correction on top of the old quantity.
- For an omitted quantity, set quantity to null so Python asks only for that missing value.
- Use replace with product=new canonical name, target=old canonical name, and quantity if stated.
- For "all except" requests, emit exclude operations first, then order_all. Never include excluded items.
- Use add_extra only when the exact extra is in configured_addons. Put unconfigured preferences in a note operation.
- Do not claim an operation happened, an order was placed, a price, or policy unless the backend context provides it.
- For unsupported shop information, leave reply empty and ask one concise clarification rather than inventing.
- Keep reply and clarification natural and brief. Empty operations are appropriate for questions and conversation.

Recent conversation: {json.dumps(history, ensure_ascii=False)}
Current message: {text}
Cart: {json.dumps(cart.items, ensure_ascii=False)}
Excluded products: {json.dumps(cart.excluded_products, ensure_ascii=False)}
Pending question: {cart.pending_question or 'none'}
Last selected item: {cart.last_item or 'none'}
Customer details: name={cart.customer_name!r}, contact={cart.customer_phone!r}, address={cart.address!r}
Cart notes: general={cart.general_note!r}, special={cart.special_instructions!r}
Configured paid add-ons: {json.dumps(configured_addons, ensure_ascii=False)}
This sender's recent orders: {json.dumps(order_context, ensure_ascii=False)}
Live available menu: {json.dumps(menu, ensure_ascii=False)}
"""
    try:
        response = client.models.generate_content(
            model=MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=CONVERSATION_PLAN_SCHEMA,
                temperature=0.2,
            ),
        )
        return json.loads(response.text or "{}")
    except Exception as error:
        print("AI error:", error)
        return {"intent": "unknown"}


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
        print("WAHA send status:", r.status_code)
        if r.status_code >= 400:
            print("WAHA send failed:", r.status_code)
            return False
        return True
    except Exception as e:
        print("WAHA send failed:", repr(e))
        return False


async def handle(chat_id: str, text: str, customer_name: str = ""):
    pairing_secret = os.getenv("OWNER_PAIRING_SECRET", "")
    owner, owner_reason = await resolved_owner_identity(chat_id)
    print(f"sender={mask_chat_id(chat_id)} is_owner={owner} reason={owner_reason}")

    if str(text) == "/whoami":
        await send_text(chat_id, "You are the shop owner." if owner else "You are a customer.")
        return

    if text.startswith("/owner "):
        if text == "/owner unpair":
            if not owner:
                await send_text(chat_id, "Only a verified owner can unpair.")
                return
            ids = [item for item in owner_chat_ids() if item != chat_id]
            db.set_business_setting("owner_chat_ids", ids)
            await send_text(chat_id, "Owner pairing removed.")
            owner_pairing_attempts.pop(chat_id, None)
            return

        if not pairing_secret:
            await send_text(chat_id, "Owner pairing is disabled.")
            return

        candidate = text[len("/owner "):]
        if hmac.compare_digest(candidate, pairing_secret):
            ids = owner_chat_ids()
            if chat_id not in ids:
                ids = (ids + [chat_id])[:5]
                db.set_business_setting("owner_chat_ids", ids)
            owner_pairing_attempts.pop(chat_id, None)
            await send_text(chat_id, "Owner verified. You will get order alerts here.")
            return

        now = time.time()
        attempts = [stamp for stamp in owner_pairing_attempts.get(chat_id, []) if now - stamp < 900]
        if len(attempts) >= 5:
            owner_pairing_attempts[chat_id] = attempts
            await send_text(chat_id, "Too many wrong pairing attempts. Try again in 15 minutes.")
            return
        attempts.append(now)
        owner_pairing_attempts[chat_id] = attempts
        await send_text(chat_id, "Owner pairing secret is incorrect.")
        return

    if owner:
        raw_clean = re.sub(r"\s+", " ", str(text).strip())
        while raw_clean and unicodedata.category(raw_clean[-1]).startswith("P"):
            raw_clean = raw_clean[:-1].rstrip()
        normalized = raw_clean.casefold()
        action = ""
        order_id = ""
        reason = ""

        command_phrases = (
            ("accepted", "accept order"), ("accepted", "ok accept"),
            ("accepted", "approve"), ("accepted", "accept"), ("accepted", "1"),
            ("accepted", "✅"), ("rejected", "reject order"),
            ("rejected", "decline"), ("rejected", "reject"),
            ("rejected", "2"), ("rejected", "❌"),
        )
        for command_action, phrase in command_phrases:
            if normalized == phrase:
                action = command_action
                break
            if normalized.startswith(phrase + " "):
                action = command_action
                remainder = raw_clean[len(phrase):].strip()
                if command_action == "rejected":
                    parts = remainder.split(maxsplit=1)
                    order_id = parts[0] if parts else ""
                    reason = parts[1].strip() if len(parts) > 1 else ""
                else:
                    order_id = remainder
                break

        if action:
            if not order_id:
                pending = db.list_orders(status="pending")
                if not pending:
                    await send_text(chat_id, "No pending orders.")
                    return
                if len(pending) > 1:
                    lines = ["Several pending orders:"]
                    for order in pending:
                        lines.append(f"- {order['order_id']} — {order.get('customer_name') or 'Not provided'} — NPR {order['total']}")
                    lines.append("Reply with accept <id> or reject <id> [reason].")
                    await send_text(chat_id, "\n".join(lines))
                    return
                order_id = pending[0]["order_id"]

            order = db.get_order(order_id)
            if not order:
                await send_text(chat_id, f"Order {order_id} not found.")
                return
            if order.get("status") != "pending":
                await send_text(chat_id, f"Order {order_id} is already {order.get('status')}.")
                return

            await _apply_order_status(order_id, action, reason, "shop_owner")
            await send_text(chat_id, f"Order {order_id} {'accepted' if action == 'accepted' else 'rejected'}.")
            return

        await send_text(chat_id, owner_help())
        return

    if not owner:
        cart = Cart.load(db, chat_id)
        owner_command = re.sub(r"\s+", " ", str(text).strip()).casefold()
        while owner_command and unicodedata.category(owner_command[-1]).startswith("P"):
            owner_command = owner_command[:-1].rstrip()
        if (
            owner_command in {"accept", "accept order", "reject", "reject order"}
            and not (cart.state == "collecting_customer_details" and cart.pending_question)
        ):
            await send_text(chat_id, "Owner commands only work from the paired owner phone. Owners: send /owner <secret> to pair.")
            return
    else:
        cart = Cart.load(db, chat_id)
    cart.customer_chat_id = chat_id
    if customer_name and not cart.customer_name:
        cart.customer_name = customer_name
    cart.remember("user", text)
    answer, action = process_customer_message(cart, text, db, chat_id)

    if answer is None and action is None:
        try:
            plan = await asyncio.wait_for(asyncio.to_thread(ask_ai, text, cart), timeout=12)
            answer, action = apply_conversation_plan(cart, plan, db)
        except asyncio.TimeoutError:
            answer = "Maaf garnuhola, message bujhna dhilo bhayo. Menu item ra quantity feri pathaunu hola."
        except Exception as error:
            print("Conversation planning failed:", type(error).__name__)
            answer = "Ali clear bhayena hajur. Kun item chahiyo wa ke sodhna chahanu bhayo?"

    if action == "confirm":
        cart.confirmation_key = hashlib.sha256(
            f"{chat_id}:{cart.summary(database=db, include_customer=True)}".encode("utf-8")
        ).hexdigest()
        try:
            cart.customer_chat_id = chat_id
            order = db.create_order(cart, cart.customer_phone, cart.customer_name)
        except (ValueError, sqlite3.IntegrityError) as exc:
            answer = f"Order confirm garna sakiyena: {exc}. Details milayera feri try garnuhos."
            action = None
        else:
            cart.items = {}
            cart.state = "confirmed"
            cart.pending_question = ""
            cart.awaiting_confirmation = False

            destinations = list(dict.fromkeys(owner_chat_ids()))
            owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
            if owner_phone:
                destinations.append(owner_phone + "@c.us")

            alert_sent = False
            for owner_chat_id in destinations:
                sent = await send_text(owner_chat_id, format_owner_notification(order))
                alert_sent = alert_sent or sent
            db.mark_notification_sent(order["order_id"], alert_sent)

            suffix = "" if alert_sent else " Owner notification is not configured or could not be sent."
            answer = (
                f"Order receive bhayo ra shop le confirm garna parkhairaheko cha. "
                f"Order ID: {order['order_id']}. Shop accept or reject garda hami yahi message garnechhau."
                f"{suffix}"
            )
    cart.confirmation_key = hashlib.sha256(
        f"{chat_id}:{cart.summary(database=db, include_customer=True)}".encode("utf-8")
    ).hexdigest()

    if answer:
        cart.remember("assistant", answer)
    cart.save(db, chat_id)

    if answer:
        await send_text(chat_id, answer)
        return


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


@app.get("/api/business-settings")
async def business_settings_api(request: Request):
    require_admin(request)
    return {"service_areas": db.get_business_setting("service_areas", ["Dharan"])}


@app.put("/api/business-settings")
async def update_business_settings_api(request: Request):
    require_admin(request)
    payload = await request.json()
    areas = payload.get("service_areas")
    if not isinstance(areas, list) or not areas or any(not isinstance(area, str) or not area.strip() for area in areas):
        raise HTTPException(status_code=400, detail="Provide at least one non-empty service area")
    areas = list(dict.fromkeys(area.strip() for area in areas))
    if len(areas) > 20 or any(len(area) > 80 for area in areas):
        raise HTTPException(status_code=400, detail="Service areas must be 1-20 names, each up to 80 characters")
    db.set_business_setting("service_areas", areas)
    return {"service_areas": areas}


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
    with db.connection() as connection:
        order["status_history"] = [dict(row) for row in connection.execute(
            "SELECT old_status, new_status, changed_at FROM order_status_history WHERE order_id=? ORDER BY id",
            (order["id"],),
        )]
    return order


@app.patch("/api/orders/{order_id}")
async def update_order_api(order_id: str, request: Request):
    require_admin(request)
    payload = await request.json()
    status = str(payload.get("status", ""))
    rejection_reason = str(payload.get("rejection_reason", ""))
    if status == "rejected" and not rejection_reason.strip():
        raise HTTPException(status_code=400, detail="A rejection reason is required")
    return await _apply_order_status(order_id, status, rejection_reason, "admin")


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
async def archive_product_api(product_id: int, request: Request, permanent: bool = False):
    require_admin(request)
    if permanent:
        if not db.delete_product(product_id):
            raise HTTPException(status_code=404, detail="Product not found")
        return {"deleted": True}
    if not db.archive_product(product_id):
        raise HTTPException(status_code=404, detail="Product not found")
    return {"archived": True}


@app.post("/api/products/{product_id}/restore")
async def restore_product_api(product_id: int, request: Request):
    require_admin(request)
    if not db.restore_product(product_id):
        raise HTTPException(status_code=404, detail="Archived product not found")
    return {"restored": True}


@app.get("/api/categories")
async def categories_api(request: Request):
    require_admin(request)
    return db.list_categories()


@app.post("/api/categories")
async def create_category_api(request: Request):
    require_admin(request)
    try:
        return db.save_category(await request.json())
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/categories/{category_id}")
async def update_category_api(category_id: int, request: Request):
    require_admin(request)
    try:
        return db.save_category(await request.json(), category_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Category not found") from exc
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/categories/{category_id}")
async def delete_category_api(category_id: int, request: Request):
    require_admin(request)
    try:
        if not db.delete_category(category_id):
            raise HTTPException(status_code=404, detail="Category not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"deleted": True}


@app.post("/api/orders/{order_id}/notifications/retry")
async def retry_order_notification_api(order_id: str, request: Request):
    require_admin(request)
    order = db.get_order(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    kind = "acceptance" if order.get("status") == "accepted" else "rejection" if order.get("status") == "rejected" else ""
    if not kind:
        raise HTTPException(status_code=409, detail="Only accepted or rejected orders have customer notifications")
    await _deliver_order_notification(order, kind)
    return db.get_order(order_id)


@app.get("/api/customizations")
async def customizations_api(request: Request):
    require_admin(request)
    return db.list_customizations()


@app.post("/api/customizations")
async def create_customization_api(request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_customization(payload)
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/customizations/{option_id}")
async def update_customization_api(option_id: int, request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_customization(payload, option_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Customization not found") from exc
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/customizations/{option_id}")
async def delete_customization_api(option_id: int, request: Request):
    require_admin(request)
    if not db.delete_customization(option_id):
        raise HTTPException(status_code=404, detail="Customization not found")
    return {"deleted": True}


async def process_webhook_event(event_id: str, chat_id: str, text: str, customer_name: str):
    try:
        await handle(chat_id, text, customer_name)
    except Exception:
        db.release_webhook(event_id)
        raise


@app.post("/waha")
@app.post("/webhook/waha")
async def waha(req: Request, bg: BackgroundTasks):
    try:
        data = await req.json()
    except Exception:
        return {"ok": True, "ignored": "invalid_json"}
    if not isinstance(data, dict):
        return {"ok": True, "ignored": "invalid_payload"}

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
        digest = hashlib.sha256(f"{chat_id}:{timestamp or ''}:{text}".encode("utf-8")).hexdigest()
        event_id = f"fallback:{digest}"

    if event_id:
        if not db.claim_webhook(str(event_id)):
            return {"ok": True}

    bg.add_task(process_webhook_event, str(event_id), chat_id, text, customer_name)
    return {"ok": True}


async def apply_order_status(order_id: str, status: str, rejection_reason: str = ""):
    try:
        order = db.update_status(order_id, status, rejection_reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    messages = {
        "accepted": "Hajur ko order accept bhayo! Ahile prepare gardai chhau.",
        "rejected": "Maaf garnuhola hajur, hajur ko order ahile accept garna sakiyena." + (f" {rejection_reason.strip()}" if rejection_reason.strip() else ""),
        "preparing": "Hajur ko order prepare gariraheko cha.",
        "ready": "Hajur ko order tayari bhayo.",
        "out_for_delivery": "Hajur ko order delivery ma pathaiyo.",
        "delivered": "Hajur ko order delivered bhayo. Dhanyabad!",
        "cancelled": "Hajur ko order cancel bhayo.",
    }
    if status in messages and order.get("customer_phone"):
        customer_chat_id = normalize_nepal_phone(order["customer_phone"]) + "@c.us"
        sent = await send_text(customer_chat_id, f"{messages[status]}\nOrder ID: {order_id}")
        db.mark_notification_sent(order_id, sent)
    return order


def owner_chat_ids() -> list[str]:
    value = db.get_business_setting("owner_chat_ids", [])
    return [str(chat_id) for chat_id in value if isinstance(chat_id, str)] if isinstance(value, list) else []


def mask_chat_id(chat_id: str) -> str:
    value = str(chat_id or "")
    if "@" not in value:
        prefix = re.sub(r"\D", "", value)
        return (prefix[-4:] if prefix else "****")
    local, suffix = value.rsplit("@", 1)
    digits = re.sub(r"\D", "", local)
    return f"{digits[-4:] if digits else '****'}@{suffix}"


def is_owner(chat_id: str) -> bool:
    if chat_id in owner_chat_ids():
        return True
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    return bool(sender_phone and owner_phone and sender_phone == owner_phone)


def owner_identity_reason(chat_id: str) -> str:
    if chat_id in owner_chat_ids():
        return "paired"
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if sender_phone and owner_phone and sender_phone == owner_phone:
        return "phone"
    return "none"


def _phone_from_lid_payload(payload):
    if isinstance(payload, str):
        return payload
    if isinstance(payload, list):
        for item in payload:
            found = _phone_from_lid_payload(item)
            if found:
                return found
    if isinstance(payload, dict):
        for key in ("phone", "phoneNumber", "phone_number", "pn", "number", "chatId", "id"):
            if key in payload:
                found = _phone_from_lid_payload(payload[key])
                if found:
                    return found
        for value in payload.values():
            if isinstance(value, (dict, list)):
                found = _phone_from_lid_payload(value)
                if found:
                    return found
    return ""


async def resolve_lid_owner(chat_id: str) -> bool:
    if not chat_id.endswith("@lid"):
        return False

    now = time.time()
    cached = owner_lid_cache.get(chat_id)
    if cached and now >= float(cached.get("expires", 0)):
        owner_lid_cache.pop(chat_id, None)
        cached = None
    if cached:
        resolved = cached.get("phone")
    else:
        lid = chat_id.rsplit("@", 1)[0]
        resolved = ""
        try:
            if WAHA_SESSION:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.get(
                        f"{WAHA_URL}/api/{quote(WAHA_SESSION, safe='')}/lids/{quote(lid, safe='')}",
                        headers={"X-Api-Key": WAHA_KEY},
                    )
                    if response.status_code < 400:
                        payload = response.json()
                        candidate = _phone_from_lid_payload(payload)
                        if candidate.endswith("@c.us"):
                            candidate = candidate.rsplit("@", 1)[0]
                        resolved = normalize_nepal_phone(candidate) if candidate else ""
        except Exception:
            resolved = ""
        owner_lid_cache[chat_id] = {"phone": resolved, "expires": now + 600}

    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if resolved and owner_phone and resolved == owner_phone:
        ids = owner_chat_ids()
        if chat_id not in ids:
            ids.append(chat_id)
            db.set_business_setting("owner_chat_ids", ids)
        return True
    return False


async def resolved_owner_identity(chat_id: str):
    if chat_id in owner_chat_ids():
        return True, "paired"
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if sender_phone and owner_phone and sender_phone == owner_phone:
        return True, "phone"
    if chat_id.endswith("@lid"):
        if await resolve_lid_owner(chat_id):
            return True, "phone"
    return False, "none"


def owner_help() -> str:
    return "Owner commands: 1 or accept [order id]; 2 or reject [order id] [reason]; /owner unpair."


async def _deliver_order_notification(order, kind):
    order_id = order["order_id"]
    if not db.claim_order_notification(order_id, kind):
        return False
    chat_id = str(order.get("customer_chat_id") or "").strip()
    if not chat_id.endswith(("@c.us", "@lid")):
        phone = normalize_nepal_phone(order.get("customer_phone", ""))
        chat_id = f"{phone}@c.us" if phone else ""
    if kind == "acceptance":
        message = "Namaste! Your order has been accepted by IshmartShop. Our shopkeeper will call you shortly to confirm the details. Thank you for ordering with us!"
    else:
        rejection_reason = str(order.get("rejection_reason", "")).strip()
        message = (
            "Namaste! Sorry, we cannot process your IshmartShop order. "
            f"Reason: {rejection_reason}. We apologize for the inconvenience."
        )
    if not chat_id:
        db.finish_order_notification(order_id, kind, False, "Customer WhatsApp destination is unavailable")
        return False
    try:
        sent = await send_text(chat_id, message)
    except Exception as exc:
        sent = False
        error = str(exc)
    else:
        error = "WAHA did not confirm delivery"
    db.finish_order_notification(order_id, kind, bool(sent), "" if sent else error)
    return bool(sent)


async def _apply_order_status(order_id, status, rejection_reason="", admin_identity="admin"):
    try:
        order, changed = db.update_status(
            order_id, status, rejection_reason, admin_identity=admin_identity, return_change=True
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if not changed:
        return order
    if status == "accepted":
        await _deliver_order_notification(order, "acceptance")
    elif status == "rejected":
        await _deliver_order_notification(order, "rejection")
    else:
        messages = {
            "preparing": "Hajur ko order prepare gariraheko cha.",
            "ready": "Hajur ko order tayari bhayo.",
            "out_for_delivery": "Hajur ko order delivery ma pathaiyo.",
            "delivered": "Hajur ko order delivered bhayo. Dhanyabad!",
            "completed": "Hajur ko order delivered bhayo. Dhanyabad!",
            "cancelled": "Hajur ko order cancel bhayo.",
        }
        if status in messages:
            chat_id = str(order.get("customer_chat_id") or "").strip()
            if not chat_id.endswith(("@c.us", "@lid")):
                phone = normalize_nepal_phone(order.get("customer_phone", ""))
                chat_id = f"{phone}@c.us" if phone else ""
            if chat_id:
                await send_text(chat_id, f"{messages[status]}\nOrder ID: {order_id}")
    return db.get_order(order_id)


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


@app.get("/api/business-settings")
async def business_settings_api(request: Request):
    require_admin(request)
    return {"service_areas": ["Dharan"]}


@app.put("/api/business-settings")
async def update_business_settings_api(request: Request):
    require_admin(request)
    payload = await request.json()
    areas = payload.get("service_areas")
    if not isinstance(areas, list) or not areas or any(not isinstance(area, str) or not area.strip() for area in areas):
        raise HTTPException(status_code=400, detail="Provide at least one non-empty service area")
    areas = list(dict.fromkeys(area.strip() for area in areas))
    if [area.casefold() for area in areas] != ["dharan"]:
        raise HTTPException(status_code=400, detail="Delivery is currently limited to Dharan")
    if len(areas) > 20 or any(len(area) > 80 for area in areas):
        raise HTTPException(status_code=400, detail="Service areas must be 1-20 names, each up to 80 characters")
    db.set_business_setting("service_areas", areas)
    return {"service_areas": areas}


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
    with db.connection() as connection:
        order["status_history"] = [dict(row) for row in connection.execute(
            "SELECT old_status, new_status, changed_at FROM order_status_history WHERE order_id=? ORDER BY id",
            (order["id"],),
        )]
    return order


@app.patch("/api/orders/{order_id}")
async def update_order_api(order_id: str, request: Request):
    require_admin(request)
    payload = await request.json()
    status = str(payload.get("status", ""))
    rejection_reason = str(payload.get("rejection_reason", ""))
    return await apply_order_status(order_id, status, rejection_reason)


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


@app.get("/api/customizations")
async def customizations_api(request: Request):
    require_admin(request)
    return db.list_customizations()


@app.post("/api/customizations")
async def create_customization_api(request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_customization(payload)
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/customizations/{option_id}")
async def update_customization_api(option_id: int, request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_customization(payload, option_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Customization not found") from exc
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/customizations/{option_id}")
async def delete_customization_api(option_id: int, request: Request):
    require_admin(request)
    if not db.delete_customization(option_id):
        raise HTTPException(status_code=404, detail="Customization not found")
    return {"deleted": True}


@app.post("/waha")
@app.post("/webhook/waha")
async def waha(req: Request, bg: BackgroundTasks):
    try:
        data = await req.json()
    except Exception:
        return {"ok": True, "ignored": "invalid_json"}
    if not isinstance(data, dict):
        return {"ok": True, "ignored": "invalid_payload"}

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
        digest = hashlib.sha256(f"{chat_id}:{timestamp or ''}:{text}".encode("utf-8")).hexdigest()
        event_id = f"fallback:{digest}"

    if event_id:
        if not db.claim_webhook(str(event_id)):
            return {"ok": True}

    bg.add_task(handle, chat_id, text, customer_name)
    return {"ok": True}


async def apply_order_status(order_id: str, status: str, rejection_reason: str = ""):
    try:
        order = db.update_status(order_id, status, rejection_reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    messages = {
        "accepted": "Hajur ko order accept bhayo! Ahile prepare gardai chhau.",
        "rejected": "Maaf garnuhola hajur, hajur ko order ahile accept garna sakiyena." + (f" {rejection_reason.strip()}" if rejection_reason.strip() else ""),
        "preparing": "Hajur ko order prepare gariraheko cha.",
        "ready": "Hajur ko order tayari bhayo.",
        "out_for_delivery": "Hajur ko order delivery ma pathaiyo.",
        "delivered": "Hajur ko order delivered bhayo. Dhanyabad!",
        "cancelled": "Hajur ko order cancel bhayo.",
    }
    if status in messages and order.get("customer_phone"):
        customer_chat_id = normalize_nepal_phone(order["customer_phone"]) + "@c.us"
        sent = await send_text(customer_chat_id, f"{messages[status]}\nOrder ID: {order_id}")
        db.mark_notification_sent(order_id, sent)
    return order


def owner_chat_ids() -> list[str]:
    value = db.get_business_setting("owner_chat_ids", [])
    return [str(chat_id) for chat_id in value if isinstance(chat_id, str)] if isinstance(value, list) else []


def mask_chat_id(chat_id: str) -> str:
    value = str(chat_id or "")
    if "@" not in value:
        prefix = re.sub(r"\D", "", value)
        return (prefix[-4:] if prefix else "****")
    local, suffix = value.rsplit("@", 1)
    digits = re.sub(r"\D", "", local)
    return f"{digits[-4:] if digits else '****'}@{suffix}"


def is_owner(chat_id: str) -> bool:
    if chat_id in owner_chat_ids():
        return True
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    return bool(sender_phone and owner_phone and sender_phone == owner_phone)


def owner_identity_reason(chat_id: str) -> str:
    if chat_id in owner_chat_ids():
        return "paired"
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if sender_phone and owner_phone and sender_phone == owner_phone:
        return "phone"
    return "none"


def _phone_from_lid_payload(payload):
    if isinstance(payload, str):
        return payload
    if isinstance(payload, list):
        for item in payload:
            found = _phone_from_lid_payload(item)
            if found:
                return found
    if isinstance(payload, dict):
        for key in ("phone", "phoneNumber", "phone_number", "pn", "number", "chatId", "id"):
            if key in payload:
                found = _phone_from_lid_payload(payload[key])
                if found:
                    return found
        for value in payload.values():
            if isinstance(value, (dict, list)):
                found = _phone_from_lid_payload(value)
                if found:
                    return found
    return ""


async def resolve_lid_owner(chat_id: str) -> bool:
    if not chat_id.endswith("@lid"):
        return False

    now = time.time()
    cached = owner_lid_cache.get(chat_id)
    if cached and now >= float(cached.get("expires", 0)):
        owner_lid_cache.pop(chat_id, None)
        cached = None
    if cached:
        resolved = cached.get("phone")
    else:
        lid = chat_id.rsplit("@", 1)[0]
        resolved = ""
        try:
            if WAHA_SESSION:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.get(
                        f"{WAHA_URL}/api/{quote(WAHA_SESSION, safe='')}/lids/{quote(lid, safe='')}",
                        headers={"X-Api-Key": WAHA_KEY},
                    )
                    if response.status_code < 400:
                        payload = response.json()
                        candidate = _phone_from_lid_payload(payload)
                        if candidate.endswith("@c.us"):
                            candidate = candidate.rsplit("@", 1)[0]
                        resolved = normalize_nepal_phone(candidate) if candidate else ""
        except Exception:
            resolved = ""
        owner_lid_cache[chat_id] = {"phone": resolved, "expires": now + 600}

    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if resolved and owner_phone and resolved == owner_phone:
        ids = owner_chat_ids()
        if chat_id not in ids:
            ids.append(chat_id)
            db.set_business_setting("owner_chat_ids", ids)
        return True
    return False


async def resolved_owner_identity(chat_id: str):
    if chat_id in owner_chat_ids():
        return True, "paired"
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if sender_phone and owner_phone and sender_phone == owner_phone:
        return True, "phone"
    if chat_id.endswith("@lid"):
        if await resolve_lid_owner(chat_id):
            return True, "phone"
    return False, "none"


def owner_help() -> str:
    return "Owner commands: 1 or accept [order id]; 2 or reject [order id] [reason]; /owner unpair."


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


@app.get("/api/business-settings")
async def business_settings_api(request: Request):
    require_admin(request)
    return {"service_areas": ["Dharan"]}


@app.put("/api/business-settings")
async def update_business_settings_api(request: Request):
    require_admin(request)
    payload = await request.json()
    areas = payload.get("service_areas")
    if not isinstance(areas, list) or not areas or any(not isinstance(area, str) or not area.strip() for area in areas):
        raise HTTPException(status_code=400, detail="Provide at least one non-empty service area")
    areas = list(dict.fromkeys(area.strip() for area in areas))
    if [area.casefold() for area in areas] != ["dharan"]:
        raise HTTPException(status_code=400, detail="Delivery is currently limited to Dharan")
    if len(areas) > 20 or any(len(area) > 80 for area in areas):
        raise HTTPException(status_code=400, detail="Service areas must be 1-20 names, each up to 80 characters")
    db.set_business_setting("service_areas", areas)
    return {"service_areas": areas}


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
    with db.connection() as connection:
        order["status_history"] = [dict(row) for row in connection.execute(
            "SELECT old_status, new_status, changed_at FROM order_status_history WHERE order_id=? ORDER BY id",
            (order["id"],),
        )]
    return order


@app.patch("/api/orders/{order_id}")
async def update_order_api(order_id: str, request: Request):
    require_admin(request)
    payload = await request.json()
    status = str(payload.get("status", ""))
    rejection_reason = str(payload.get("rejection_reason", ""))
    return await apply_order_status(order_id, status, rejection_reason)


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


@app.get("/api/customizations")
async def customizations_api(request: Request):
    require_admin(request)
    return db.list_customizations()


@app.post("/api/customizations")
async def create_customization_api(request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_customization(payload)
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/customizations/{option_id}")
async def update_customization_api(option_id: int, request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_customization(payload, option_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Customization not found") from exc
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/customizations/{option_id}")
async def delete_customization_api(option_id: int, request: Request):
    require_admin(request)
    if not db.delete_customization(option_id):
        raise HTTPException(status_code=404, detail="Customization not found")
    return {"deleted": True}


@app.post("/waha")
@app.post("/webhook/waha")
async def waha(req: Request, bg: BackgroundTasks):
    try:
        data = await req.json()
    except Exception:
        return {"ok": True, "ignored": "invalid_json"}
    if not isinstance(data, dict):
        return {"ok": True, "ignored": "invalid_payload"}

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
        digest = hashlib.sha256(f"{chat_id}:{timestamp or ''}:{text}".encode("utf-8")).hexdigest()
        event_id = f"fallback:{digest}"

    if event_id:
        if not db.claim_webhook(str(event_id)):
            return {"ok": True}

    bg.add_task(handle, chat_id, text, customer_name)
    return {"ok": True}


async def apply_order_status(order_id: str, status: str, rejection_reason: str = ""):
    try:
        order = db.update_status(order_id, status, rejection_reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    messages = {
        "accepted": "Hajur ko order accept bhayo! Ahile prepare gardai chhau.",
        "rejected": "Maaf garnuhola hajur, hajur ko order ahile accept garna sakiyena." + (f" {rejection_reason.strip()}" if rejection_reason.strip() else ""),
        "preparing": "Hajur ko order prepare gariraheko cha.",
        "ready": "Hajur ko order tayari bhayo.",
        "out_for_delivery": "Hajur ko order delivery ma pathaiyo.",
        "delivered": "Hajur ko order delivered bhayo. Dhanyabad!",
        "cancelled": "Hajur ko order cancel bhayo.",
    }
    if status in messages and order.get("customer_phone"):
        customer_chat_id = normalize_nepal_phone(order["customer_phone"]) + "@c.us"
        sent = await send_text(customer_chat_id, f"{messages[status]}\nOrder ID: {order_id}")
        db.mark_notification_sent(order_id, sent)
    return order


def owner_chat_ids() -> list[str]:
    value = db.get_business_setting("owner_chat_ids", [])
    return [str(chat_id) for chat_id in value if isinstance(chat_id, str)] if isinstance(value, list) else []


def mask_chat_id(chat_id: str) -> str:
    value = str(chat_id or "")
    if "@" not in value:
        prefix = re.sub(r"\D", "", value)
        return (prefix[-4:] if prefix else "****")
    local, suffix = value.rsplit("@", 1)
    digits = re.sub(r"\D", "", local)
    return f"{digits[-4:] if digits else '****'}@{suffix}"


def is_owner(chat_id: str) -> bool:
    if chat_id in owner_chat_ids():
        return True
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    return bool(sender_phone and owner_phone and sender_phone == owner_phone)


def owner_identity_reason(chat_id: str) -> str:
    if chat_id in owner_chat_ids():
        return "paired"
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if sender_phone and owner_phone and sender_phone == owner_phone:
        return "phone"
    return "none"


def _phone_from_lid_payload(payload):
    if isinstance(payload, str):
        return payload
    if isinstance(payload, list):
        for item in payload:
            found = _phone_from_lid_payload(item)
            if found:
                return found
    if isinstance(payload, dict):
        for key in ("phone", "phoneNumber", "phone_number", "pn", "number", "chatId", "id"):
            if key in payload:
                found = _phone_from_lid_payload(payload[key])
                if found:
                    return found
        for value in payload.values():
            if isinstance(value, (dict, list)):
                found = _phone_from_lid_payload(value)
                if found:
                    return found
    return ""


async def resolve_lid_owner(chat_id: str) -> bool:
    if not chat_id.endswith("@lid"):
        return False

    now = time.time()
    cached = owner_lid_cache.get(chat_id)
    if cached and now >= float(cached.get("expires", 0)):
        owner_lid_cache.pop(chat_id, None)
        cached = None
    if cached:
        resolved = cached.get("phone")
    else:
        lid = chat_id.rsplit("@", 1)[0]
        resolved = ""
        try:
            if WAHA_SESSION:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.get(
                        f"{WAHA_URL}/api/{quote(WAHA_SESSION, safe='')}/lids/{quote(lid, safe='')}",
                        headers={"X-Api-Key": WAHA_KEY},
                    )
                    if response.status_code < 400:
                        payload = response.json()
                        candidate = _phone_from_lid_payload(payload)
                        if candidate.endswith("@c.us"):
                            candidate = candidate.rsplit("@", 1)[0]
                        resolved = normalize_nepal_phone(candidate) if candidate else ""
        except Exception:
            resolved = ""
        owner_lid_cache[chat_id] = {"phone": resolved, "expires": now + 600}

    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if resolved and owner_phone and resolved == owner_phone:
        ids = owner_chat_ids()
        if chat_id not in ids:
            ids.append(chat_id)
            db.set_business_setting("owner_chat_ids", ids)
        return True
    return False


async def resolved_owner_identity(chat_id: str):
    if chat_id in owner_chat_ids():
        return True, "paired"
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if sender_phone and owner_phone and sender_phone == owner_phone:
        return True, "phone"
    if chat_id.endswith("@lid"):
        if await resolve_lid_owner(chat_id):
            return True, "phone"
    return False, "none"


def owner_help() -> str:
    return "Owner commands: 1 or accept [order id]; 2 or reject [order id] [reason]; /owner unpair."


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


@app.get("/api/business-settings")
async def business_settings_api(request: Request):
    require_admin(request)
    return {"service_areas": ["Dharan"]}


@app.put("/api/business-settings")
async def update_business_settings_api(request: Request):
    require_admin(request)
    payload = await request.json()
    areas = payload.get("service_areas")
    if not isinstance(areas, list) or not areas or any(not isinstance(area, str) or not area.strip() for area in areas):
        raise HTTPException(status_code=400, detail="Provide at least one non-empty service area")
    areas = list(dict.fromkeys(area.strip() for area in areas))
    if [area.casefold() for area in areas] != ["dharan"]:
        raise HTTPException(status_code=400, detail="Delivery is currently limited to Dharan")
    if len(areas) > 20 or any(len(area) > 80 for area in areas):
        raise HTTPException(status_code=400, detail="Service areas must be 1-20 names, each up to 80 characters")
    db.set_business_setting("service_areas", areas)
    return {"service_areas": areas}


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
    with db.connection() as connection:
        order["status_history"] = [dict(row) for row in connection.execute(
            "SELECT old_status, new_status, changed_at FROM order_status_history WHERE order_id=? ORDER BY id",
            (order["id"],),
        )]
    return order


@app.patch("/api/orders/{order_id}")
async def update_order_api(order_id: str, request: Request):
    require_admin(request)
    payload = await request.json()
    status = str(payload.get("status", ""))
    rejection_reason = str(payload.get("rejection_reason", ""))
    return await apply_order_status(order_id, status, rejection_reason)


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


@app.get("/api/customizations")
async def customizations_api(request: Request):
    require_admin(request)
    return db.list_customizations()


@app.post("/api/customizations")
async def create_customization_api(request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_customization(payload)
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/customizations/{option_id}")
async def update_customization_api(option_id: int, request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_customization(payload, option_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Customization not found") from exc
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/customizations/{option_id}")
async def delete_customization_api(option_id: int, request: Request):
    require_admin(request)
    if not db.delete_customization(option_id):
        raise HTTPException(status_code=404, detail="Customization not found")
    return {"deleted": True}


@app.post("/waha")
@app.post("/webhook/waha")
async def waha(req: Request, bg: BackgroundTasks):
    try:
        data = await req.json()
    except Exception:
        return {"ok": True, "ignored": "invalid_json"}
    if not isinstance(data, dict):
        return {"ok": True, "ignored": "invalid_payload"}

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
        digest = hashlib.sha256(f"{chat_id}:{timestamp or ''}:{text}".encode("utf-8")).hexdigest()
        event_id = f"fallback:{digest}"

    if event_id:
        if not db.claim_webhook(str(event_id)):
            return {"ok": True}

    bg.add_task(handle, chat_id, text, customer_name)
    return {"ok": True}


async def apply_order_status(order_id: str, status: str, rejection_reason: str = ""):
    try:
        order = db.update_status(order_id, status, rejection_reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    messages = {
        "accepted": "Hajur ko order accept bhayo! Ahile prepare gardai chhau.",
        "rejected": "Maaf garnuhola hajur, hajur ko order ahile accept garna sakiyena." + (f" {rejection_reason.strip()}" if rejection_reason.strip() else ""),
        "preparing": "Hajur ko order prepare gardai raheko cha.",
        "ready": "Hajur ko order tayari bhayo.",
        "out_for_delivery": "Hajur ko order delivery ma pathaiyo.",
        "delivered": "Hajur ko order delivered bhayo. Dhanyabad!",
        "cancelled": "Hajur ko order cancel bhayo.",
    }
    if status in messages and order.get("customer_phone"):
        customer_chat_id = normalize_nepal_phone(order["customer_phone"]) + "@c.us"
        sent = await send_text(customer_chat_id, f"{messages[status]}\nOrder ID: {order_id}")
        db.mark_notification_sent(order_id, sent)
    return order


def owner_chat_ids() -> list[str]:
    value = db.get_business_setting("owner_chat_ids", [])
    return [str(chat_id) for chat_id in value if isinstance(chat_id, str)] if isinstance(value, list) else []


def mask_chat_id(chat_id: str) -> str:
    value = str(chat_id or "")
    if "@" not in value:
        prefix = re.sub(r"\D", "", value)
        return (prefix[-4:] if prefix else "****")
    local, suffix = value.rsplit("@", 1)
    digits = re.sub(r"\D", "", local)
    return f"{digits[-4:] if digits else '****'}@{suffix}"


def is_owner(chat_id: str) -> bool:
    if chat_id in owner_chat_ids():
        return True
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    return bool(sender_phone and owner_phone and sender_phone == owner_phone)


def owner_identity_reason(chat_id: str) -> str:
    if chat_id in owner_chat_ids():
        return "paired"
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if sender_phone and owner_phone and sender_phone == owner_phone:
        return "phone"
    return "none"


def _phone_from_lid_payload(payload):
    if isinstance(payload, str):
        return payload
    if isinstance(payload, list):
        for item in payload:
            found = _phone_from_lid_payload(item)
            if found:
                return found
    if isinstance(payload, dict):
        for key in ("phone", "phoneNumber", "phone_number", "pn", "number", "chatId", "id"):
            if key in payload:
                found = _phone_from_lid_payload(payload[key])
                if found:
                    return found
        for value in payload.values():
            if isinstance(value, (dict, list)):
                found = _phone_from_lid_payload(value)
                if found:
                    return found
    return ""


async def resolve_lid_owner(chat_id: str) -> bool:
    if not chat_id.endswith("@lid"):
        return False

    now = time.time()
    cached = owner_lid_cache.get(chat_id)
    if cached and now >= float(cached.get("expires", 0)):
        owner_lid_cache.pop(chat_id, None)
        cached = None
    if cached:
        resolved = cached.get("phone")
    else:
        lid = chat_id.rsplit("@", 1)[0]
        resolved = ""
        try:
            if WAHA_SESSION:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.get(
                        f"{WAHA_URL}/api/{quote(WAHA_SESSION, safe='')}/lids/{quote(lid, safe='')}",
                        headers={"X-Api-Key": WAHA_KEY},
                    )
                    if response.status_code < 400:
                        payload = response.json()
                        candidate = _phone_from_lid_payload(payload)
                        if candidate.endswith("@c.us"):
                            candidate = candidate.rsplit("@", 1)[0]
                        resolved = normalize_nepal_phone(candidate) if candidate else ""
        except Exception:
            resolved = ""
        owner_lid_cache[chat_id] = {"phone": resolved, "expires": now + 600}

    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if resolved and owner_phone and resolved == owner_phone:
        ids = owner_chat_ids()
        if chat_id not in ids:
            ids.append(chat_id)
            db.set_business_setting("owner_chat_ids", ids)
        return True
    return False


async def resolved_owner_identity(chat_id: str):
    if chat_id in owner_chat_ids():
        return True, "paired"
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if sender_phone and owner_phone and sender_phone == owner_phone:
        return True, "phone"
    if chat_id.endswith("@lid"):
        if await resolve_lid_owner(chat_id):
            return True, "phone"
    return False, "none"


def owner_help() -> str:
    return "Owner commands: 1 or accept [order id]; 2 or reject [order id] [reason]; /owner unpair."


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


@app.get("/api/business-settings")
async def business_settings_api(request: Request):
    require_admin(request)
    return {"service_areas": ["Dharan"]}


@app.put("/api/business-settings")
async def update_business_settings_api(request: Request):
    require_admin(request)
    payload = await request.json()
    areas = payload.get("service_areas")
    if not isinstance(areas, list) or not areas or any(not isinstance(area, str) or not area.strip() for area in areas):
        raise HTTPException(status_code=400, detail="Provide at least one non-empty service area")
    areas = list(dict.fromkeys(area.strip() for area in areas))
    if [area.casefold() for area in areas] != ["dharan"]:
        raise HTTPException(status_code=400, detail="Delivery is currently limited to Dharan")
    if len(areas) > 20 or any(len(area) > 80 for area in areas):
        raise HTTPException(status_code=400, detail="Service areas must be 1-20 names, each up to 80 characters")
    db.set_business_setting("service_areas", areas)
    return {"service_areas": areas}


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
    with db.connection() as connection:
        order["status_history"] = [dict(row) for row in connection.execute(
            "SELECT old_status, new_status, changed_at FROM order_status_history WHERE order_id=? ORDER BY id",
            (order["id"],),
        )]
    return order


@app.patch("/api/orders/{order_id}")
async def update_order_api(order_id: str, request: Request):
    require_admin(request)
    payload = await request.json()
    status = str(payload.get("status", ""))
    rejection_reason = str(payload.get("rejection_reason", ""))
    return await apply_order_status(order_id, status, rejection_reason)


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


@app.get("/api/customizations")
async def customizations_api(request: Request):
    require_admin(request)
    return db.list_customizations()


@app.post("/api/customizations")
async def create_customization_api(request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_customization(payload)
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/customizations/{option_id}")
async def update_customization_api(option_id: int, request: Request):
    require_admin(request)
    payload = await request.json()
    try:
        return db.save_customization(payload, option_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Customization not found") from exc
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/customizations/{option_id}")
async def delete_customization_api(option_id: int, request: Request):
    require_admin(request)
    if not db.delete_customization(option_id):
        raise HTTPException(status_code=404, detail="Customization not found")
    return {"deleted": True}


@app.post("/waha")
@app.post("/webhook/waha")
async def waha(req: Request, bg: BackgroundTasks):
    try:
        data = await req.json()
    except Exception:
        return {"ok": True, "ignored": "invalid_json"}
    if not isinstance(data, dict):
        return {"ok": True, "ignored": "invalid_payload"}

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
        digest = hashlib.sha256(f"{chat_id}:{timestamp or ''}:{text}".encode("utf-8")).hexdigest()
        event_id = f"fallback:{digest}"

    if event_id:
        if not db.claim_webhook(str(event_id)):
            return {"ok": True}

    bg.add_task(handle, chat_id, text, customer_name)
    return {"ok": True}


async def apply_order_status(order_id: str, status: str, rejection_reason: str = ""):
    try:
        order = db.update_status(order_id, status, rejection_reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    messages = {
        "accepted": "Hajur ko order accept bhayo! Ahile prepare gardai chhau.",
        "rejected": "Maaf garnuhola hajur, hajur ko order ahile accept garna sakiyena." + (f" {rejection_reason.strip()}" if rejection_reason.strip() else ""),
        "preparing": "Hajur ko order prepare gardai raheko cha.",
        "ready": "Hajur ko order tayari bhayo.",
        "out_for_delivery": "Hajur ko order delivery ma pathaiyo.",
        "delivered": "Hajur ko order delivered bhayo. Dhanyabad!",
        "cancelled": "Hajur ko order cancel bhayo.",
    }
    if status in messages and order.get("customer_phone"):
        customer_chat_id = normalize_nepal_phone(order["customer_phone"]) + "@c.us"
        sent = await send_text(customer_chat_id, f"{messages[status]}\nOrder ID: {order_id}")
        db.mark_notification_sent(order_id, sent)
    return order


def owner_chat_ids() -> list[str]:
    value = db.get_business_setting("owner_chat_ids", [])
    return [str(chat_id) for chat_id in value if isinstance(chat_id, str)] if isinstance(value, list) else []


def mask_chat_id(chat_id: str) -> str:
    value = str(chat_id or "")
    if "@" not in value:
        prefix = re.sub(r"\D", "", value)
        return (prefix[-4:] if prefix else "****")
    local, suffix = value.rsplit("@", 1)
    digits = re.sub(r"\D", "", local)
    return f"{digits[-4:] if digits else '****'}@{suffix}"


def is_owner(chat_id: str) -> bool:
    if chat_id in owner_chat_ids():
        return True
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    return bool(sender_phone and owner_phone and sender_phone == owner_phone)


def owner_identity_reason(chat_id: str) -> str:
    if chat_id in owner_chat_ids():
        return "paired"
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if sender_phone and owner_phone and sender_phone == owner_phone:
        return "phone"
    return "none"


def _phone_from_lid_payload(payload):
    if isinstance(payload, str):
        return payload
    if isinstance(payload, list):
        for item in payload:
            found = _phone_from_lid_payload(item)
            if found:
                return found
    if isinstance(payload, dict):
        for key in ("phone", "phoneNumber", "phone_number", "pn", "number", "chatId", "id"):
            if key in payload:
                found = _phone_from_lid_payload(payload[key])
                if found:
                    return found
        for value in payload.values():
            if isinstance(value, (dict, list)):
                found = _phone_from_lid_payload(value)
                if found:
                    return found
    return ""


async def resolve_lid_owner(chat_id: str) -> bool:
    if not chat_id.endswith("@lid"):
        return False

    now = time.time()
    cached = owner_lid_cache.get(chat_id)
    if cached and now >= float(cached.get("expires", 0)):
        owner_lid_cache.pop(chat_id, None)
        cached = None
    if cached:
        resolved = cached.get("phone")
    else:
        lid = chat_id.rsplit("@", 1)[0]
        resolved = ""
        try:
            if WAHA_SESSION:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.get(
                        f"{WAHA_URL}/api/{quote(WAHA_SESSION, safe='')}/lids/{quote(lid, safe='')}",
                        headers={"X-Api-Key": WAHA_KEY},
                    )
                    if response.status_code < 400:
                        payload = response.json()
                        candidate = _phone_from_lid_payload(payload)
                        if candidate.endswith("@c.us"):
                            candidate = candidate.rsplit("@", 1)[0]
                        resolved = normalize_nepal_phone(candidate) if candidate else ""
        except Exception:
            resolved = ""
        owner_lid_cache[chat_id] = {"phone": resolved, "expires": now + 600}

    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if resolved and owner_phone and resolved == owner_phone:
        ids = owner_chat_ids()
        if chat_id not in ids:
            ids.append(chat_id)
            db.set_business_setting("owner_chat_ids", ids)
        return True
    return False


async def resolved_owner_identity(chat_id: str):
    if chat_id in owner_chat_ids():
        return True, "paired"
    sender_phone = _verified_sender_phone(chat_id)
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if sender_phone and owner_phone and sender_phone == owner_phone:
        return True, "phone"
    if chat_id.endswith("@lid"):
        if await resolve_lid_owner(chat_id):
            return True, "phone"
    return False, "none"


def owner_help() -> str:
    return "Owner commands: 1 or accept [order id]; 2 or reject [order id] [reason]; /owner unpair."