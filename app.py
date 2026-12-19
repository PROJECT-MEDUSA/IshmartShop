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
import hashlib
import json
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
    apply_extracted_intent,
    format_owner_notification,
    menu_text,
    normalize_nepal_phone,
    process_customer_message,
)
from database import db

ADMIN_HTML = Path(__file__).resolve().parent / "static" / "admin.html"
WAHA_URL = "http://localhost:3000"
WAHA_KEY = os.getenv("WAHA_API_KEY", "")
WAHA_SESSION = os.getenv("WAHA_SESSION", "")
SHOP_OWNER_PHONE = os.getenv("SHOP_OWNER_PHONE", "")
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
client = genai.Client(api_key=GEMINI_KEY) if GEMINI_KEY else None
app = FastAPI()
login_attempts: dict[str, list[float]] = {}


def ask_ai(text: str, cart: Cart) -> dict:
    if client is None:
        return {"intent": "unknown"}

    prompt = f"""
You extract customer intent for IshmartShop. Return only JSON with this shape:
{{"intent":"add|set_quantity|remove|cart|total|checkout|unknown|reply",
  "items":[{{"product":"exact menu product name","quantity":1}}], "reply":"short text"}}
Use only products and prices in the menu below. Never claim an item was added, an order was
confirmed, a phone number/address was provided, or a cart is empty. Never invent customer
details. Python validates and applies all changes; only Python can confirm an order.
Understand English, Romanized Nepali, Nepali script, mixed language, and typos. If unsure,
choose unknown or ask one short clarification question.

Current message: {text}
Workflow state: {cart.state}
Pending question: {cart.pending_question or 'none'}
Cart: {cart.summary()}
Menu:
{menu_text()}
"""
    try:
        response = client.models.generate_content(
            model=MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json"),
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
        print("WAHA send:", r.status_code, r.text[:200])
        if r.status_code >= 400:
            print("WAHA send failed:", r.status_code, r.text[:200])
            return False
        return True
    except Exception as e:
        print("WAHA send failed:", repr(e))
        return False


async def handle(chat_id: str, text: str, customer_name: str = ""):
    cart = Cart.load(db, chat_id)
    if customer_name and not cart.customer_name:
        cart.customer_name = customer_name
    answer, action = process_customer_message(cart, text, db, chat_id)

    if answer is None and action is None:
        extracted = await asyncio.to_thread(ask_ai, text, cart)
        if extracted.get("intent") == "reply":
            answer = str(extracted.get("reply", ""))[:500] or "Ali clear bhayena, ke order garnu huncha?"
        else:
            answer, action = apply_extracted_intent(cart, extracted, db)

    if action == "confirm":
        cart.confirmation_key = hashlib.sha256(
            f"{chat_id}:{cart.summary(database=db, include_customer=True)}".encode("utf-8")
        ).hexdigest()
        try:
            order = db.create_order(cart, cart.customer_phone, cart.customer_name)
        except (ValueError, sqlite3.IntegrityError) as exc:
            answer = f"Order confirm garna sakiyena: {exc}. Details milayera feri try garnuhos."
            action = None
        else:
            cart.items = {}
            cart.state = "confirmed"
            cart.pending_question = ""
            cart.awaiting_confirmation = False
            if SHOP_OWNER_PHONE:
                owner_chat_id = normalize_nepal_phone(SHOP_OWNER_PHONE) + "@c.us"
                sent = await send_text(owner_chat_id, format_owner_notification(order))
                db.mark_notification_sent(order["order_id"], sent)
            else:
                print("Owner notification not sent: SHOP_OWNER_PHONE is not configured")
            suffix = "" if SHOP_OWNER_PHONE else " Owner notification is not configured."
            answer = f"Pakkai! Order confirmed bhayo. Order ID: {order['order_id']}.{suffix}"
    cart.confirmation_key = hashlib.sha256(
        f"{chat_id}:{cart.summary(database=db, include_customer=True)}".encode("utf-8")
    ).hexdigest()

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
        chat_id = normalize_nepal_phone(order["customer_phone"]) + "@c.us"
        sent = await send_text(chat_id, f"{messages[status]}\nOrder ID: {order_id}")
        db.mark_notification_sent(order_id, sent)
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

    print(f"Incoming WAHA message chat={chat_id} text={text[:200]}")
    bg.add_task(handle, chat_id, text, customer_name)
    return {"ok": True}
