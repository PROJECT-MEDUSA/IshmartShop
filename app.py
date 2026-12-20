"""FastAPI WhatsApp ordering app. See README.md for setup and WAHA webhook configuration."""
import hmac
import os
import asyncio
from copy import deepcopy
import hashlib
import json
import sqlite3
import time
import unicodedata
import re
from urllib.parse import quote

from dotenv import load_dotenv

load_dotenv()

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from google import genai
from google.genai import types

import admin_auth
from commerce import (
    Cart,
    _verified_sender_phone,
    apply_conversation_plan,
    classify_customer_intent,
    classify_support_intent,
    customer_identity,
    format_owner_notification,
    normalize_nepal_phone,
    process_customer_message,
    current_products,
    menu_text,
)
from admin_routes import create_admin_router
from database import db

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


def verify_session_token(token):
    return admin_auth.verify_session_token(token)


CONVERSATION_PLAN_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "intent": {
            "type": "STRING",
            "enum": ["greeting", "small_talk", "menu", "availability", "add", "set_quantity", "remove", "replace", "exclude", "order_all", "undo", "clear", "cart", "total", "checkout", "customize", "note", "order_status", "repeat_order", "complaint", "clarify", "reply", "unknown"],
        },
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "product": {"type": "STRING"},
                    "quantity": {"type": "INTEGER", "nullable": True},
                },
                "required": ["product", "quantity"],
            },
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
        "needs_owner": {"type": "BOOLEAN"},
        "suggested_items": {"type": "ARRAY", "items": {"type": "STRING"}},
        "complaint_category": {
            "type": "STRING",
            "enum": ["payment", "missing_order", "delay", "wrong_product", "missing_items", "quality", "refund", "cancellation", "delivery", "service", "general"],
        },
        "complaint_priority": {"type": "STRING", "enum": ["normal", "high"]},
        "complaint_summary": {"type": "STRING"},
        "related_order_id": {"type": "STRING"},
    },
    "required": ["intent", "items", "operations", "reply", "needs_owner", "suggested_items", "clarification", "complaint_category", "complaint_priority", "complaint_summary", "related_order_id"],
}


def ask_ai(text: str, cart: Cart) -> dict:
    if client is None:
        return {"intent": "unknown"}

    history = cart.conversation_history[-6:]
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
    live_menu = menu_text(db)
    cart_summary = cart.summary(database=db)
    prompt = f"""
You are IshmartShop, a friendly Nepali shopkeeper's assistant. Return JSON matching the supplied schema.
Understand context, informal language, spelling mistakes, English, Romanized Nepali and Devanagari.
Reply in the customer's own language and script. Keep conversational replies to at most 3 short sentences
and gently steer toward the menu without pressuring a customer who has a problem.

For item requests, propose only canonical available product names from the live menu. Python validates
all items and applies cart changes. Use set_quantity for corrections, not an additional add. Return a
null quantity when it is genuinely missing. Put structured cart mutations in operations; items is a
compatibility list for simple add/set_quantity/remove plans.

For general questions, small talk, recommendations and replies use intent=reply and a natural reply.
Set needs_owner=true for anything not stated in the context, including opening hours, ingredients,
allergens, discounts, delivery time, and special requests. Suggested items must be exact live menu names.
Never state a price not shown on the menu; never state totals; never say an order is placed, confirmed,
accepted, ready, or on the way; never mention payments, refunds, or delivery times; never recommend an
item absent from the menu. Do not invent business policies or facts. For a complaint, use intent=complaint
and provide a factual short summary; Python handles the owner handoff and writes the customer response.

Shop name: IshmartShop
Delivery area: Dharan only. Fulfillment: pickup or delivery.
Live menu and prices:
{live_menu}
Current cart summary and workflow state: {cart_summary}; state={cart.state}; pending_question={cart.pending_question or 'none'}
Conversation history, oldest to newest: {json.dumps(history, ensure_ascii=False)}
Current message: {text}
Recent orders for this customer: {json.dumps(order_context, ensure_ascii=False)}
Configured paid add-ons: {json.dumps(configured_addons, ensure_ascii=False)}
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
        print("AI request failed:", type(error).__name__)
        return {"intent": "unknown"}


def reply_language(text):
    value = str(text or "")
    if not value.isascii():
        return "ne"
    words = set(re.findall(r"[a-z']+", value.casefold()))
    english_words = {"the", "is", "my", "me", "i", "want", "what", "where", "order", "please", "recommend", "paid", "get", "something"}
    nepali_markers = {"cha", "chha", "deu", "dinus", "ho", "huncha", "ko", "ma", "ra", "lai", "hajur", "k"}
    return "en" if len(words & english_words) >= 2 and not words.intersection(nepali_markers) else "ne"


def validate_ai_reply(plan, products=None):
    if not isinstance(plan, dict):
        return False
    reply = str(plan.get("reply") or "").strip()
    if not reply or len(reply) > 400:
        return False
    available = products if products is not None else current_products(db)
    product_names = {str(product["name"]).casefold() for product in available if product.get("available", True) and not product.get("archived", False)}
    suggested = plan.get("suggested_items", [])
    if not isinstance(suggested, list) or any(str(name).casefold() not in product_names for name in suggested):
        return False

    forbidden_claims = (
        r"\border\b.{0,45}\b(?:(?:has been|is|was)\s+)?(?:placed|confirmed|accepted|ready|on the way)\b",
        r"\b(?:refund|paid|payment|discount|free delivery)\b",
        r"\b(?:arrive|delivery)\s+in\b",
        r"\btotal\b",
    )
    if any(re.search(pattern, reply, re.I) for pattern in forbidden_claims):
        return False
    if re.search(r"(?:https?://|www\.)\S+|\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", reply, re.I):
        return False
    if re.search(r"(?<!\w)\+?\d[\d ()-]{6,}\d(?!\w)", reply):
        return False

    prices = {int(product["price"]) for product in available if product.get("available", True) and not product.get("archived", False)}
    amount_pattern = r"(?:\b(?:rs\.?|npr)\s*|रु\.?\s*)(\d[\d,]*(?:\.\d{1,2})?)|(\d[\d,]*(?:\.\d{1,2})?)\s*(?:rs\.?|npr|रु\.?)"
    for match in re.finditer(amount_pattern, reply, re.I):
        try:
            amount_text = (match.group(1) or match.group(2)).replace(",", "")
            if "." in amount_text and amount_text.split(".", 1)[1] not in {"0", "00"}:
                return False
            amount = int(amount_text.split(".", 1)[0])
        except ValueError:
            return False
        if amount not in prices:
            return False
    return True


def _daily_gemini_limit():
    try:
        return max(0, int(os.getenv("GEMINI_DAILY_LIMIT", "300")))
    except (TypeError, ValueError):
        return 300


def _code_reply(english, nepali, language):
    return english if language == "en" else nepali


def _format_latest_order(order, language):
    status_text = {
        "pending": ("waiting for the shop to confirm", "shop le confirm garna parkhirahanu bhayeko cha"),
        "accepted": ("accepted by the shop", "shop le accept garisakeko cha"),
        "preparing": ("being prepared", "prepare hudai cha"),
        "ready": ("ready", "ready bhaisakyo"),
        "out_for_delivery": ("out for delivery", "delivery ko lagi niskisakyo"),
        "delivered": ("delivered", "deliver bhaisakyo"),
        "completed": ("completed", "complete bhaisakyo"),
        "rejected": ("not accepted by the shop", "shop le accept garna sakena"),
        "cancelled": ("cancelled", "cancel bhaisakyo"),
    }
    english_status, nepali_status = status_text.get(order.get("status"), ("status needs checking", "status check garnu parcha"))
    items = order.get("items", [])
    item_text = ", ".join(f"{int(item.get('quantity', 0))}x {item.get('name') or item.get('product_name')}" for item in items)
    if not item_text:
        item_text = "item details unavailable" if language == "en" else "item ko detail bhetiyena"
    if language == "en":
        return f"Latest order {order['order_id']} is {english_status}. Items: {item_text}. Total: NPR {order['total']}."
    return f"Tapai ko latest order {order['order_id']} {nepali_status}. Items: {item_text}. Total: NPR {order['total']}."


async def _send_support_alert(chat_id, cart, text, support_request, extra_complaint=None):
    customer_key = cart.customer_phone or chat_id
    latest = db.list_customer_orders(customer_key, limit=1) if hasattr(db, "list_customer_orders") else []
    latest_summary = f"{latest[0]['order_id']}/{latest[0]['status']}" if latest else "none"
    display_name = cart.customer_name.strip() or mask_chat_id(chat_id)
    phone = cart.customer_phone or _verified_sender_phone(chat_id) or mask_chat_id(chat_id)
    message = (
        f"SUPPORT REQUEST: {display_name}, wa {phone}, latest order {latest_summary}, "
        f"message: {str(text).strip()[:300]}"
    )
    if extra_complaint:
        message += (
            f"\nCUSTOMER COMPLAINT: {extra_complaint['complaint_id']} ({extra_complaint['category']})"
            f"\nCustomer message: {extra_complaint['original_message'][:300]}"
            f"\nCustomer context summary: {extra_complaint['summary']}"
        )

    complaint_claimed = False
    if extra_complaint:
        complaint_claimed = db.claim_complaint_notification(extra_complaint["complaint_id"], "owner")
    delivered = False
    destinations = list(dict.fromkeys(owner_chat_ids()))
    for destination in destinations:
        try:
            delivered = bool(await send_text(destination, message)) or delivered
        except Exception as error:
            print("Support notification failed:", type(error).__name__)
    db.finish_support_request(support_request["id"], delivered)
    if extra_complaint and complaint_claimed:
        db.finish_complaint_notification(extra_complaint["complaint_id"], delivered, "" if delivered else "WAHA did not confirm delivery", "owner")
        if delivered:
            db.update_complaint(extra_complaint["complaint_id"], status="OWNER_NOTIFIED", actor="system")
    return delivered


async def _handle_support_intent(chat_id, cart, text, intent, complaint_plan=None, follow_up_only=False):
    language = reply_language(text)
    if intent == "recommendation":
        products = db.recommended_products(limit=4) if hasattr(db, "recommended_products") else current_products(db)[:4]
        if not products:
            return _code_reply(
                "There are no available menu items to recommend right now. Type 'menu' to check again later.",
                "Ahile recommend garna milne available menu item chaina. Pachi herna 'menu' type garnuhos.",
                language,
            )
        lines = [f"{product['name']} — NPR {product['price']}" for product in products]
        listing = "\n".join(lines)
        return _code_reply(
            f"Here are a few available choices:\n{listing}\nWhich item would you like, and how many?",
            f"Yi available option haru chan:\n{listing}\nKun item ra kati ota chahinchha?",
            language,
        )

    if intent == "order_status":
        customer_key = cart.customer_phone or chat_id
        orders = db.list_customer_orders(customer_key, limit=1) if hasattr(db, "list_customer_orders") else []
        legacy_complaint = _fallback_complaint(text)
        if legacy_complaint:
            _unused_response, complaint = await _record_customer_complaint(
                chat_id, cart, text, legacy_complaint, notify_owner=False
            )
            support_request = db.create_support_request(
                chat_id, text, customer_key=cart.customer_phone or _verified_sender_phone(chat_id) or chat_id
            )
            delivered = False
            if support_request["should_notify"]:
                delivered = await _send_support_alert(chat_id, cart, text, support_request, complaint)
            if not orders:
                if delivered or support_request.get("already_notified"):
                    handoff_en = "I've sent the concern to the owner; they will message you here."
                    handoff_ne = "Tapai ko concern owner lai pathaeko chhu; uha le yahai message garnuhunchha."
                elif not support_request["should_notify"]:
                    handoff_en = "Your concern is recorded; an owner alert is already being sent for a recent request."
                    handoff_ne = "Tapai ko concern record bhayo; bharkharai ko request ko owner alert pathaune kram ma cha."
                else:
                    handoff_en = "Your concern is saved, but I couldn't confirm the owner alert was delivered."
                    handoff_ne = "Tapai ko concern save bhayo, tara owner alert pugyo bhanera confirm garna sakina."
                response = _code_reply(
                    f"I couldn't find an order linked to this WhatsApp number. {handoff_en} Please share your Order ID.",
                    f"Yo WhatsApp number sanga order bhetiyena. {handoff_ne} Order ID pathaunuhos.",
                    language,
                )
                return f"{response} Complaint reference: {complaint['complaint_id']}."
            return _format_latest_order(orders[0], language) + f" Complaint reference: {complaint['complaint_id']}."
        if not orders:
            return _code_reply(
                "I couldn't find an order linked to this WhatsApp number. Please send your Order ID or the number used to order.",
                "Yo WhatsApp number sanga link bhayeko order bhetiyena. Order ID wa order garda use gareko number pathaunuhos.",
                language,
            )
        return _format_latest_order(orders[0], language)

    fallback = _fallback_complaint(text) or {}
    complaint = None
    if complaint_plan or fallback:
        plan = complaint_plan or fallback
        if not plan.get("complaint_category"):
            plan = {**plan, "complaint_category": fallback.get("complaint_category", "general")}
        _unused_response, complaint = await _record_customer_complaint(chat_id, cart, text, plan, notify_owner=False)

    support_request = db.create_support_request(
        chat_id, text, customer_key=cart.customer_phone or _verified_sender_phone(chat_id) or chat_id
    )
    delivered = False
    if support_request["should_notify"]:
        delivered = await _send_support_alert(chat_id, cart, text, support_request, complaint)

    if delivered:
        status_line_en = "I've told the shop owner; they will message you here."
        status_line_ne = "Shop owner lai tapai ko message bataeko chhu; uha le yahai message garnuhunchha."
    elif support_request.get("already_notified"):
        status_line_en = "Your request is recorded, and I have already sent the owner a recent alert."
        status_line_ne = "Tapai ko request record bhayo, ra owner lai bharkharai alert pathaisakeko chhu."
    elif not support_request["should_notify"]:
        status_line_en = "Your request is saved; an owner alert is already being sent for a recent request."
        status_line_ne = "Tapai ko request save bhayo; bharkharai ko request ko owner alert pathaune kram ma cha."
    else:
        status_line_en = "Your request is saved, but I couldn't confirm the WhatsApp alert reached the owner (owner lai reach garna sakina)."
        status_line_ne = "Tapai ko request save bhayo, tara owner samma WhatsApp alert pugyo bhanera confirm garna sakina."
    if follow_up_only:
        response = _code_reply(
            f"I don't have confirmed details for that. {status_line_en}",
            f"Yo kura ko pakka detail ma sanga chaina. {status_line_ne}",
            language,
        )
    elif intent == "complaint_payment":
        response = _code_reply(
            f"I'm sorry you're dealing with this. {status_line_en} Please send your Order ID so the owner can check. I can't verify payments or promise refunds.",
            f"Yo samasya bhayeko ma maaf garnuhola. {status_line_ne} Owner le check garna Order ID pathaunuhos. Ma payment verify wa refund promise garna sakdina.",
            language,
        )
    else:
        response = _code_reply(
            f"I understand. {status_line_en} Please send your Order ID and a short note about what you need help with.",
            f"Bujhe hajur. {status_line_ne} Order ID ra ke sahayog chahiyeko ho chhoto ma pathaunuhos.",
            language,
        )
    if complaint:
        response += f" Complaint reference: {complaint['complaint_id']}."
    return response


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
        print("WAHA send failed:", type(e).__name__)
        return False


def owner_notification_destinations():
    destinations = [
        str(chat_id).strip()
        for chat_id in owner_chat_ids()
        if str(chat_id).strip().endswith(("@c.us", "@lid"))
    ]
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if owner_phone:
        destinations.append(owner_phone + "@c.us")
    return list(dict.fromkeys(destinations))


async def _notify_new_order_owner(order_id):
    order = db.get_order(order_id)
    if not order:
        return False
    if order.get("notification_sent"):
        return True
    if not db.claim_new_order_notification(order_id):
        return False

    destinations = owner_notification_destinations()
    delivered = False
    error = (
        "No shopkeeper WhatsApp destination configured; pair an owner chat or configure SHOP_OWNER_PHONE"
        if not destinations
        else "WAHA_SESSION is not configured"
        if not WAHA_SESSION
        else "WAHA did not confirm delivery"
    )
    message = format_owner_notification(order)
    for destination in destinations:
        try:
            if await send_text(destination, message):
                delivered = True
                error = ""
                break
            error = "WAHA did not confirm delivery"
        except Exception as exc:
            error = f"WAHA send failed: {type(exc).__name__}"
    db.mark_notification_sent(order_id, delivered, error)
    return delivered


COMPLAINT_PATTERNS = (
    ("payment", r"\b(paid|payment (?:failed|missing|deducted|not received|issue|problem)|sent (?:the )?money (?:but|and)|charged (?:but|twice)|debit(?:ed)? but)\b|पैसा (?:तिरे|पठाए) (?:तर|तरै)|पेमेन्ट (?:कट्यो|आएन)"),
    ("missing_order", r"\b(order (?:is )?(?:missing|not arrived|hasn.t arrived|never came)|haven.t received (?:my )?order)\b|mero order (?:aako chaina|aayena|bhetiyena)|अर्डर आएको छैन"),
    ("delay", r"\b(wait(?:ing)? (?:for )?(?:an? )?(?:hour|long time)|late|delayed|too long)\b|dherai dhilo|ek ghanta|dhilo bhayo|ढिला भयो"),
    ("wrong_product", r"\b(wrong (?:item|order|product)|sent me the wrong|received the wrong)\b|galat item|arko item pathayo|गलत सामान"),
    ("missing_items", r"\b(missing items?|items? (?:is |are )?missing|(?:one|an?) item is missing|forgot (?:my )?(?:items?|food)|not included|incomplete order)\b|item chhutyo|saman pugena|छुटेको सामान"),
    ("quality", r"\b(damaged|spoiled|food poisoning|bad quality|cold food|stale|unsafe)\b|bigreko khana|khana bigriyo|खाना बिग्रियो"),
    ("refund", r"\b(refund|money back|return my money)\b|paisaa firta|paisa firta|फिर्ता"),
    ("cancellation", r"\b(cancel (?:it|my order|the order)|don.t want (?:it|to order)|stop my order)\b|order cancel|cancel garnu|radda|रद्द"),
    ("delivery", r"\b(delivery problem|driver|wrong address|delivered to the wrong|can.t find my address)\b|delivery samasya|गलत ठेगाना"),
    ("service", r"\b(nobody (?:is )?answering|no one (?:is )?answering|not answering (?:my )?calls|rude staff|bad service|ignored my call)\b|phone uthaudaina|call uthayena|फोन उठाएन"),
    ("general", r"\b(complaint|complain|unhappy|upset|angry|furious|pissed|disappointed|terrible experience|unacceptable|not acceptable|problem with (?:my )?order|issue with (?:my )?order|talk to (?:the )?(?:owner|manager))\b|gunaso|naraz|गुनासो|रिस उठ्यो"),
)
HIGH_PRIORITY_CATEGORIES = {"payment", "missing_order", "delay", "wrong_product", "missing_items", "quality", "refund", "service"}


def _fallback_complaint(text):
    normalized = str(text or "").casefold()
    for category, pattern in COMPLAINT_PATTERNS:
        if re.search(pattern, normalized):
            return {
                "intent": "complaint",
                "complaint_category": category,
                "complaint_priority": "high" if category in HIGH_PRIORITY_CATEGORIES or re.search(r"\b(angry|furious|pissed|unacceptable)\b", normalized) else "normal",
                "complaint_summary": str(text).strip()[:500],
                "related_order_id": "",
                "reply": "",
                "_source": "fallback",
            }
    return None


def _looks_like_complaint(text):
    return _fallback_complaint(text) is not None


def _queue_owner_action(chat_id, action):
    action["chat_id"] = chat_id
    action["created_at"] = time.time()
    db.set_business_setting("owner_pending_action", action)


def _clear_owner_action():
    db.set_business_setting("owner_pending_action", {})


def _owner_availability_request(text):
    match = re.fullmatch(
        r"(?:we(?:'re| are) out of|out of stock:?|mark|make)\s+(.+?)(?:\s+(?:unavailable|available))?",
        str(text).strip(),
        re.I,
    )
    if not match:
        match = re.fullmatch(r"(?:available|in stock)\s+(.+)", str(text).strip(), re.I)
        available = True
    else:
        available = not bool(re.search(r"\b(unavailable|out of stock|out of)\b", text, re.I))
    if not match:
        return None
    label = match.group(1).strip().rstrip(".,!? ")
    products = db.list_products(include_archived=False)
    matches = [product for product in products if product["name"].casefold() == label.casefold()]
    if not matches:
        matches = [product for product in products if label.casefold() in {str(alias).casefold() for alias in product.get("aliases", [])}]
    if len(matches) != 1:
        return {"ambiguous": True, "label": label}
    return {"action": "set_product_availability", "product": matches[0], "available": available}


def _execute_owner_action(chat_id):
    pending = db.get_business_setting("owner_pending_action", {})
    if not isinstance(pending, dict) or pending.get("chat_id") != chat_id:
        return "There is no pending business change for this WhatsApp account."
    if time.time() - float(pending.get("created_at", 0)) > 600:
        _clear_owner_action()
        return "That confirmation expired. Send the business change again if it is still needed."

    if pending.get("action") == "set_shop_status":
        before = {"is_open": bool(db.get_business_setting("shop_open", True))}
        after = db.set_shop_status(
            pending.get("is_open", False), pending.get("customer_message", ""), actor=chat_id
        )
        result = "Shop is now open." if after["is_open"] else "Shop is now closed to new orders."
    elif pending.get("action") == "set_product_availability":
        product = next((item for item in db.list_products() if item["id"] == pending.get("product_id")), None)
        if not product:
            _clear_owner_action()
            return "That product is no longer available in the active menu."
        before = {"available": bool(product["available"])}
        after = {"available": bool(pending["available"])}
        product["available"] = after["available"]
        db.save_product(product, product["id"])
        db.log_business_action(chat_id, "product_availability_changed", product["name"], before, after)
        result = f"{product['name']} is now {'available' if after['available'] else 'unavailable'} for new orders."
    else:
        _clear_owner_action()
        return "That business change is not supported."
    _clear_owner_action()
    return result


def _owner_business_request(chat_id, text):
    normalized = re.sub(r"\s+", " ", str(text).strip()).casefold()
    if re.fullmatch(r"close (?:the )?shop(?: for today)?", normalized):
        _queue_owner_action(chat_id, {
            "action": "set_shop_status", "is_open": False,
            "customer_message": "We are currently closed and not accepting new orders.",
        })
        return "Confirm this change: reply `confirm business change` to close the shop to new orders."
    if re.fullmatch(r"open (?:the )?shop|reopen (?:the )?shop", normalized):
        db.set_shop_status(True, "", actor=chat_id)
        _clear_owner_action()
        return "Shop is open again and can accept new orders."
    if normalized in {"confirm business change", "confirm close shop", "confirm availability"}:
        return _execute_owner_action(chat_id)
    if normalized in {"cancel business change", "cancel pending change"}:
        _clear_owner_action()
        return "Pending business change cancelled."
    availability = _owner_availability_request(text)
    if availability:
        if availability.get("ambiguous"):
            return f"I could not match `{availability['label']}` to one exact active menu product. Please use its exact menu name."
        product = availability["product"]
        if bool(product["available"]) == availability["available"]:
            return f"{product['name']} is already {'available' if product['available'] else 'unavailable'}."
        _queue_owner_action(chat_id, {
            "action": "set_product_availability", "product_id": product["id"],
            "product_name": product["name"], "available": availability["available"],
        })
        state = "available" if availability["available"] else "unavailable"
        return f"Confirm: set {product['name']} to {state} for new orders. Reply `confirm availability` or `cancel business change`."
    return None


async def _notify_complaint_owner(complaint_id):
    complaint = db.get_complaint(complaint_id)
    if not complaint:
        return False
    if complaint["owner_notification_status"] == "sent":
        return True
    if not db.claim_complaint_notification(complaint_id, "owner"):
        return False

    destinations = list(dict.fromkeys(owner_chat_ids()))
    owner_phone = normalize_nepal_phone(SHOP_OWNER_PHONE)
    if owner_phone:
        destinations.append(owner_phone + "@c.us")
    labels = {
        "payment": "Payment issue", "missing_order": "Missing order", "delay": "Delayed order",
        "wrong_product": "Wrong product", "missing_items": "Missing items", "quality": "Product quality",
        "refund": "Refund request", "cancellation": "Cancellation request", "delivery": "Delivery problem",
        "service": "Customer service", "general": "General complaint",
    }
    actions = {
        "payment": "Verify payment records and order status, then contact the customer.",
        "missing_order": "Check the order status and delivery handoff, then contact the customer.",
        "delay": "Check preparation and delivery status, then update the customer.",
        "wrong_product": "Review the order items and delivery handoff, then agree next steps with the customer.",
        "missing_items": "Compare the order items with the handoff and contact the customer.",
        "quality": "Review the food-quality concern promptly and contact the customer.",
        "refund": "Review the request and shop policy; do not assume a refund has been approved.",
        "cancellation": "Check whether the order can still be cancelled and contact the customer.",
        "delivery": "Check the delivery details and contact the customer.",
        "service": "Review the communication concern and contact the customer.",
        "general": "Review the concern and contact the customer.",
    }
    message = (
        f"{'🚨 ' if complaint['priority'] == 'high' else ''}CUSTOMER COMPLAINT\n"
        f"Priority: {complaint['priority'].upper()}\nCategory: {labels.get(complaint['category'], 'General complaint')}\n"
        f"Complaint: {complaint_id}\nCustomer: +{complaint['customer_phone'] or 'unknown'}\n"
        f"Order: #{complaint['order_id'] or 'not linked'}\n\n"
        f"Customer message:\n{complaint['original_message']}\n\n"
        f"{'AI summary' if complaint.get('summary_source') == 'gemini' else 'Customer context summary'}:\n"
        f"{complaint['summary']}\n\nSuggested action:\n{actions.get(complaint['category'], actions['general'])}"
    )
    delivered = False
    error = "No owner WhatsApp destination is configured"
    for destination in destinations:
        try:
            if await send_text(destination, message):
                delivered = True
                error = ""
                break
            error = "WAHA did not confirm delivery"
        except Exception as exc:
            error = type(exc).__name__
    db.finish_complaint_notification(complaint_id, delivered, error, "owner")
    if delivered:
        current = db.get_complaint(complaint_id)
        if current and current["status"] == "OPEN":
            db.update_complaint(complaint_id, status="OWNER_NOTIFIED", actor="system")
    return delivered


async def _notify_complaint_customer(complaint_id):
    complaint = db.get_complaint(complaint_id)
    if not complaint or complaint["status"] not in {"RESOLVED", "CLOSED"}:
        return False
    if complaint["resolution_notification_status"] == "sent":
        return True
    if not db.claim_complaint_notification(complaint_id, "resolution"):
        return False
    destination = complaint["customer_chat_id"]
    if not destination.endswith(("@c.us", "@lid")):
        destination = f"{complaint['customer_phone']}@c.us" if complaint["customer_phone"] else ""
    delivered = False
    error = "Customer WhatsApp destination is unavailable"
    if destination:
        try:
            note = str(complaint.get("resolution_notes", "")).strip()
            text = f"Shop update for complaint {complaint_id}: the owner marked your concern as {complaint['status'].lower()}."
            if note:
                text += f" Owner note: {note[:500]}"
            delivered = await send_text(destination, text)
            error = "" if delivered else "WAHA did not confirm delivery"
        except Exception as exc:
            error = type(exc).__name__
    db.finish_complaint_notification(complaint_id, delivered, error, "resolution")
    return delivered


async def _record_customer_complaint(chat_id, cart, text, plan, notify_owner=True):
    fallback = _fallback_complaint(text) or {}
    category = str(plan.get("complaint_category") or fallback.get("complaint_category") or "general").casefold()
    valid_categories = {category_name for category_name, _pattern in COMPLAINT_PATTERNS}
    if category not in valid_categories:
        category = fallback.get("complaint_category", "general")
    priority = str(plan.get("complaint_priority") or fallback.get("complaint_priority") or "normal").casefold()
    if category in HIGH_PRIORITY_CATEGORIES:
        priority = "high"
    recent_orders = db.list_customer_orders(chat_id, limit=10) if hasattr(db, "list_customer_orders") else []
    requested_order_id = str(plan.get("related_order_id") or "").strip()
    allowed_order_ids = {str(order.get("order_id")) for order in recent_orders}
    order_id = requested_order_id if requested_order_id in allowed_order_ids else ""
    if not order_id and len(recent_orders) == 1 and category != "general":
        order_id = str(recent_orders[0].get("order_id", ""))
    summary = str(plan.get("complaint_summary") or fallback.get("complaint_summary") or text).strip()[:1000]
    summary_source = "gemini" if plan.get("_source") == "gemini" else "fallback"
    mentioned_ids = re.findall(r"\b(?:ISH|ORD|CMP)-[A-Z0-9-]+\b", summary, re.I)
    unverified_claim = re.search(
        r"payment (?:is )?(?:confirmed|verified|received)|refund (?:is |was )?(?:approved|issued|processed)|"
        r"order (?:is |was )?(?:confirmed|delivered|on the way)",
        summary,
        re.I,
    )
    allowed_summary_ids = {requested_order_id} if requested_order_id in allowed_order_ids else set()
    if unverified_claim or any(order_reference not in allowed_summary_ids for order_reference in mentioned_ids):
        summary = str(fallback.get("complaint_summary") or text).strip()[:1000]
        summary_source = "fallback"
    complaint = db.create_complaint(
        customer_chat_id=chat_id,
        customer_phone=cart.customer_phone or _verified_sender_phone(chat_id),
        category=category,
        original_message=text,
        summary=summary,
        priority=priority,
        order_id=order_id,
        conversation=cart.conversation_history[-12:],
        summary_source=summary_source,
    )
    notified = await _notify_complaint_owner(complaint["complaint_id"]) if notify_owner else False
    response = str(plan.get("reply") or "Sorry hai, tapai ko concern bujhe. Maile yo record gareko chhu.").strip()
    unsupported_claim = re.search(
        r"owner.{0,30}(?:notified|contacted)|refund.{0,30}(?:issued|processed|approved)|"
        r"payment.{0,25}(?:confirmed|verified)|order.{0,25}(?:delivered|on the way)",
        response,
        re.I,
    )
    if unsupported_claim:
        response = "Sorry hai, tapai ko concern bujhe. Maile yo record gareko chhu."
    if notified:
        response += f" Complaint {complaint['complaint_id']} record bhayo, ra shop owner lai WhatsApp ma notify gareko chhu. Payment, refund, wa order status chai owner le verify garnu parchha."
    else:
        response += f" Complaint {complaint['complaint_id']} record bhayo, tara ahile owner lai WhatsApp ma reach garna sakina. Yo pending cha; owner dashboard bata retry garna milchha."
    return response, complaint


async def _handle_message(chat_id: str, text: str, customer_name: str, path_tracker):
    pairing_secret = os.getenv("OWNER_PAIRING_SECRET", "")
    owner, owner_reason = await resolved_owner_identity(chat_id)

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
        complaint_command_text = re.sub(r"\s+", " ", str(text).strip())
        raw_clean = re.sub(r"\s+", " ", str(text).strip())
        while raw_clean and unicodedata.category(raw_clean[-1]).startswith("P"):
            raw_clean = raw_clean[:-1].rstrip()
        normalized = raw_clean.casefold()
        complaint_match = re.fullmatch(
            r"(?:(resolve|resolved|close|working|in progress|show|status)\s+(?:complaint\s+)?|complaint\s+)"
            r"(CMP-[A-F0-9]{8})(?:\s+(.+))?",
            complaint_command_text,
            re.I,
        )
        if complaint_match:
            command = (complaint_match.group(1) or "show").casefold()
            complaint_id = complaint_match.group(2).upper()
            notes = str(complaint_match.group(3) or "").strip()
            complaint = db.get_complaint(complaint_id)
            if not complaint:
                await send_text(chat_id, f"Complaint {complaint_id} not found.")
                return
            if command in {"resolve", "resolved", "close", "working", "in progress"}:
                status = "RESOLVED" if command in {"resolve", "resolved"} else "CLOSED" if command == "close" else "IN_PROGRESS"
                db.update_complaint(complaint_id, status=status, resolution_notes=notes if notes else None, actor="owner")
                if status in {"RESOLVED", "CLOSED"}:
                    await _notify_complaint_customer(complaint_id)
                complaint = db.get_complaint(complaint_id)
                update = f" Customer update: {complaint['resolution_notification_status'] or 'not sent'}." if status in {"RESOLVED", "CLOSED"} else ""
                await send_text(chat_id, f"Complaint {complaint_id} marked {status}.{update}")
                return
            await send_text(
                chat_id,
                f"{complaint_id} · {complaint['priority'].upper()} · {complaint['category']} · {complaint['status']}\n"
                f"Order: {complaint['order_id'] or 'not linked'}\nCustomer: {complaint['customer_phone'] or 'unknown'}\n"
                f"Message: {complaint['original_message']}\nSummary: {complaint['summary']}\n"
                f"Owner notification: {complaint['owner_notification_status']}\n"
                "Reply `working CMP-ID`, `resolve CMP-ID <notes>`, or `close CMP-ID <notes>`."
            )
            return
        business_answer = _owner_business_request(chat_id, text)
        if business_answer:
            await send_text(chat_id, business_answer)
            return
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
        profile = db.get_customer_profile(customer_identity(chat_id)) if hasattr(db, "get_customer_profile") else None
        if profile:
            if not cart.customer_name:
                cart.customer_name = profile.get("name", "")
            if not cart.customer_phone:
                cart.customer_phone = profile.get("contact_phone", "")
            if not cart.address and profile.get("location"):
                cart.address = profile["location"]
                cart.address_validated = False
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
    cart_state_before = deepcopy(cart.to_dict())
    shop_open = bool(db.get_business_setting("shop_open", True))
    fallback_complaint = _fallback_complaint(text)
    support_intent = classify_support_intent(text)
    cancellation_complaint = bool(fallback_complaint and fallback_complaint.get("complaint_category") == "cancellation")
    pending_interrupt = bool(
        cart.pending_question
        and support_intent in {"complaint_payment", "human_request"}
    )

    answer = None
    action = None
    if cancellation_complaint:
        support_intent = "complaint_payment"
    if not pending_interrupt and not cancellation_complaint:
        checkout_request = re.search(r"\b(checkout|check out|confirm order|place (?:the )?order)\b", str(text), re.I)
        if not shop_open and checkout_request:
            answer = db.get_business_setting("shop_status_message", "") or "We are currently closed and not accepting new orders."
        else:
            answer, action = process_customer_message(
                cart, text, db, chat_id, classify_items=False,
                defer_support_intents=not bool(cart.pending_question),
            )
        if answer:
            path_tracker["path"] = "rules"
            cart.consecutive_unknown = 0

    if answer is None and action is None:
        if cart.pending_question and support_intent not in {"complaint_payment", "human_request"}:
            support_intent = None
        if support_intent in {"complaint_payment", "order_status", "human_request", "recommendation"}:
            path_tracker["path"] = "support"
            answer = await _handle_support_intent(chat_id, cart, text, support_intent, fallback_complaint)
            cart.consecutive_unknown = 0
            action = None
        elif fallback_complaint:
            path_tracker["path"] = "support"
            answer = await _handle_support_intent(chat_id, cart, text, "complaint_payment", fallback_complaint)
            cart.consecutive_unknown = 0
            action = None
        else:
            classified = classify_customer_intent(text, db)
            if classified["intent"] == "UNAVAILABLE_ITEM":
                products = current_products(db)
                alternatives = ", ".join(item["name"] for item in products)
                answer = f"Maaf garnuhola, {classified['product']} menu ma available chaina. Available items: {alternatives}."
                path_tracker["path"] = "rules"
                cart.consecutive_unknown = 0
            else:
                answer = None

    if answer is None and action is None:
        daily_limit = _daily_gemini_limit()
        customer_key = cart.customer_phone or _verified_sender_phone(chat_id) or chat_id
        try:
            call_allowed = db.claim_ai_call(customer_key, daily_limit=daily_limit) if hasattr(db, "claim_ai_call") else True
        except Exception as error:
            print("Gemini quota check failed:", type(error).__name__)
            call_allowed = False
        if call_allowed:
            try:
                plan = await asyncio.wait_for(asyncio.to_thread(ask_ai, text, cart), timeout=15)
            except asyncio.TimeoutError:
                plan = None
            except Exception as error:
                print("Gemini planning failed:", type(error).__name__)
                plan = None
        else:
            plan = None

        if isinstance(plan, dict) and str(plan.get("intent", "")).casefold() == "complaint":
            path_tracker["path"] = "support"
            plan["_source"] = "gemini"
            answer = await _handle_support_intent(chat_id, cart, text, "complaint_payment", plan)
            cart.consecutive_unknown = 0
            action = None
        elif isinstance(plan, dict) and bool(plan.get("needs_owner")):
            path_tracker["path"] = "support"
            answer = await _handle_support_intent(chat_id, cart, text, "human_request", follow_up_only=True)
            cart.consecutive_unknown = 0
            action = None
        elif isinstance(plan, dict) and str(plan.get("intent", "")).casefold() in {
            "add", "set_quantity", "remove", "replace", "exclude", "order_all", "undo", "clear",
            "cart", "total", "checkout", "customize", "note", "availability", "menu", "order_status", "repeat_order",
        }:
            try:
                answer, action = apply_conversation_plan(cart, plan, db)
                if answer:
                    path_tracker["path"] = "gemini"
                    cart.consecutive_unknown = 0
            except Exception as error:
                print("Gemini plan rejected:", type(error).__name__)
                answer, action = None, None
        elif isinstance(plan, dict) and str(plan.get("intent", "")).casefold() in {"reply", "unknown"} and validate_ai_reply(plan):
            products_by_name = {product["name"].casefold(): product for product in current_products(db)}
            reply = str(plan["reply"]).strip()
            suggestions = [products_by_name[name.casefold()] for name in plan.get("suggested_items", [])]
            if suggestions:
                suggestion_lines = ", ".join(f"{product['name']} (NPR {product['price']})" for product in suggestions)
                reply = f"{reply}\nAvailable menu choices: {suggestion_lines}"
            if len(reply) <= 400:
                answer = reply
                action = None
                path_tracker["path"] = "gemini"
                cart.consecutive_unknown = 0

        if answer is None and action is None:
            if cart.consecutive_unknown >= 2:
                cart.consecutive_unknown = 0
                path_tracker["path"] = "support"
                answer = await _handle_support_intent(chat_id, cart, text, "human_request", follow_up_only=True)
            else:
                cart.consecutive_unknown += 1
                path_tracker["path"] = "fallback"
                if cart.consecutive_unknown == 1:
                    answer = _code_reply(
                        "Sorry, I didn't catch that. You can try '2 buff momo', or type 'menu' to see the choices.",
                        "Maaf, bujhina. '2 buff momo' jasto lekhnuhos, wa menu herna 'menu' type garnuhos.",
                        reply_language(text),
                    )
                else:
                    menu = menu_text(db)
                    answer = _code_reply(
                        f"Here is the available menu:\n{menu}\nType 'owner' to talk to the shop owner.",
                        f"Available menu yo ho:\n{menu}\nShop owner sanga kura garna 'owner' type garnuhos.",
                        reply_language(text),
                    )

    if not shop_open and answer and action != "confirm":
        previous_items = cart_state_before.get("items", {})
        added_items = any(quantity > previous_items.get(name, 0) for name, quantity in cart.items.items())
        if added_items:
            cart = Cart.from_dict(cart_state_before)
            answer = db.get_business_setting("shop_status_message", "") or "We are currently closed and not accepting new orders."
            path_tracker["path"] = "rules"
            action = None

    if answer and path_tracker["path"] == "rules":
        cart.consecutive_unknown = 0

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

            alert_sent = await _notify_new_order_owner(order["order_id"])

            suffix = (
                " Shop owner lai order alert pathaisakeko chhau."
                if alert_sent
                else " Order pending cha, tara shop owner lai alert pugena. Admin order details bata retry garnu parchha."
            )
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
    if hasattr(db, "save_customer_profile"):
        db.save_customer_profile(
            customer_identity(chat_id),
            name=cart.customer_name or None,
            contact_phone=cart.customer_phone or None,
            location=cart.address if cart.address_validated else None,
        )

    if answer:
        await send_text(chat_id, answer)
        return


async def handle(chat_id: str, text: str, customer_name: str = ""):
    path_tracker = {"path": "rules"}
    try:
        await _handle_message(chat_id, text, customer_name, path_tracker)
    finally:
        print(f"message path={path_tracker['path']} sender={mask_chat_id(chat_id)}")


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
            "preparing": "Hajur ko order prepare gardai raheko cha.",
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


app.include_router(create_admin_router(
    lambda: db, _apply_order_status, _deliver_order_notification,
    _notify_complaint_owner, _notify_complaint_customer, _notify_new_order_owner, login_attempts,
    lambda token: verify_session_token(token),
))