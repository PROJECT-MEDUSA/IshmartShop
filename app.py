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

from dotenv import load_dotenv

load_dotenv()

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from google import genai
from google.genai import types

WAHA_URL = "http://localhost:3000"
WAHA_KEY = os.environ["WAHA_API_KEY"]
WAHA_SESSION = os.getenv("WAHA_SESSION", "")
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")  # use a current Flash model

client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
app = FastAPI()

# Add real menu entries here later. Each entry should use name, price, and optional aliases.
MENU: list[dict] = []


def menu_text() -> str:
    if not MENU:
        return "No menu has been configured yet."

    lines = []
    for item in MENU:
        price = item.get("price")
        price_text = f"Rs {price}" if price is not None else "price unavailable"
        lines.append(f"- {item['name']}: {price_text}")
    return "\n".join(lines)


SYSTEM_PROMPT = f"""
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
{menu_text()}

Rules:
- Never invent menu items, variants, prices, stock status, delivery areas, delivery fees,
  opening hours, or other shop information.
- The menu is the only source of truth. If an item or price is not in the menu, say that
  the menu is not available or ask the customer to clarify; do not guess.
- Because the menu is not configured yet, do not claim to know availability or prices.
  Ask what item the customer wants and say it needs to be confirmed if necessary.
- Ask for item, quantity, takeaway or delivery, and the delivery address when delivery
  is chosen. Ask these questions only as needed.
- Repeat the proposed order and total only when item names and prices are available.
- Never assume an order is confirmed. Ask the customer to confirm explicitly.
- After explicit confirmation, say that the shop will confirm it shortly.
- Understand corrections and changes to the existing order, and restate the corrected
  proposal before asking for confirmation.
- If a request is about an unavailable item, a complaint, or a large order, say it will
  be confirmed with the owner.
- Keep replies short and WhatsApp-friendly.
"""

history: dict[str, list] = {}  # chat id -> conversation so far
processed_events: set[str] = set()


def ask_ai(chat_id: str, text: str) -> str:
    msgs = history.setdefault(chat_id, [])
    msgs.append(types.Content(role="user", parts=[types.Part(text=text)]))
    try:
        resp = client.models.generate_content(
            model=MODEL,
            contents=msgs,
            config=types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT),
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
        return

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
    except Exception as e:
        print("WAHA send failed:", repr(e))


async def handle(chat_id: str, text: str):
    answer = await asyncio.to_thread(ask_ai, chat_id, text)
    await send_text(chat_id, answer)


@app.post("/waha")
@app.post("/webhook/waha")
async def waha(req: Request, bg: BackgroundTasks):
    data = await req.json()
    p = data.get("payload") or data

    chat_id = p.get("from") or p.get("chatId") or p.get("chat_id") or ""
    text = p.get("body") or p.get("text") or p.get("caption") or ""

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
        event_key = str(event_id)
        if event_key in processed_events:
            return {"ok": True}
        processed_events.add(event_key)
        if len(processed_events) > 1000:
            processed_events.clear()

    print(f"Incoming WAHA message chat={chat_id} text={text[:200]}")
    bg.add_task(handle, chat_id, text)
    return {"ok": True}
