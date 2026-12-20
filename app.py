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
    format_owner_notification,
    normalize_nepal_phone,
    process_customer_message,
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
            "enum": ["greeting", "small_talk", "menu", "availability", "add", "set_quantity", "remove", "replace", "exclude", "order_all", "undo", "clear", "cart", "total", "checkout", "customize", "note", "order_status", "complaint", "clarify", "reply", "unknown"],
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
        "complaint_category": {
            "type": "STRING",
            "enum": ["payment", "missing_order", "delay", "wrong_product", "missing_items", "quality", "refund", "cancellation", "delivery", "service", "general"],
        },
        "complaint_priority": {"type": "STRING", "enum": ["normal", "high"]},
        "complaint_summary": {"type": "STRING"},
        "related_order_id": {"type": "STRING"},
    },
    "required": ["intent", "operations", "reply", "clarification", "complaint_category", "complaint_priority", "complaint_summary", "related_order_id"],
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
    business_context = {
        "service_areas": db.get_business_setting("service_areas", ["Dharan"]),
        "shop_open": db.get_business_setting("shop_open", None),
        "shop_status_message": db.get_business_setting("shop_status_message", ""),
        "customer_policies": db.get_business_setting("customer_policies", {}),
    }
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
- Recognize complaints, emotional distress, payment uncertainty, delays, missing/wrong/damaged items, refunds, delivery/staff issues, and cancellation requests in context and in English, Nepali, or Romanized Nepali.
- For complaints, set intent=complaint, choose one complaint_category, use high priority for safety/quality, payment loss, long delay, or strongly distressed customers, and provide a concise factual summary.
- related_order_id must be copied exactly from this sender's recent orders, or empty. Never infer or invent an order ID.
- Never claim payment is verified, an order is delivered, a refund is approved, or the owner has been contacted. Python records the complaint and reports the actual notification result.
- A cancellation request is not permission to clear the draft cart or update an order. Record it for owner review.
- Use business_context for shop-open status, delivery areas, and configured policies; if the shop is closed, do not imply that a new order can be accepted.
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
Business context: {json.dumps(business_context, ensure_ascii=False)}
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
        print("WAHA send failed:", type(e).__name__)
        return False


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


async def _record_customer_complaint(chat_id, cart, text, plan):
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
    notified = await _notify_complaint_owner(complaint["complaint_id"])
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
    complaint_plan = None
    fallback_complaint = _fallback_complaint(text)
    if fallback_complaint:
        try:
            proposed = await asyncio.wait_for(asyncio.to_thread(ask_ai, text, cart), timeout=12)
            if isinstance(proposed, dict) and proposed.get("intent") == "complaint":
                proposed["_source"] = "gemini"
            complaint_plan = proposed if str(proposed.get("intent", "")).casefold() == "complaint" else fallback_complaint
        except Exception as error:
            print("Complaint triage fallback:", type(error).__name__)
            complaint_plan = fallback_complaint

    if complaint_plan:
        answer, _complaint = await _record_customer_complaint(chat_id, cart, text, complaint_plan)
        action = None
    else:
        checkout_request = re.search(r"\b(checkout|check out|confirm order|place (?:the )?order)\b", str(text), re.I)
        if not shop_open and checkout_request:
            answer = db.get_business_setting("shop_status_message", "") or "We are currently closed and not accepting new orders."
            action = None
        else:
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

        if not shop_open:
            previous_items = cart_state_before.get("items", {})
            added_items = any(quantity > previous_items.get(name, 0) for name, quantity in cart.items.items())
            if action == "confirm" or added_items:
                cart = Cart.from_dict(cart_state_before)
                answer = db.get_business_setting("shop_status_message", "") or "We are currently closed and not accepting new orders."
                action = None
            elif answer and re.search(r"\b(menu|are you open|open now|accept new orders)\b", str(text), re.I):
                closed_message = db.get_business_setting("shop_status_message", "") or "We are currently closed and not accepting new orders."
                answer = f"{answer}\n{closed_message}"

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
    _notify_complaint_owner, _notify_complaint_customer, login_attempts,
    lambda token: verify_session_token(token),
))