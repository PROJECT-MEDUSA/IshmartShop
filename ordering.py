"""Legacy JSON ordering prototype; production ordering lives in app.py and commerce.py."""

import json
import re
import uuid
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
MENU_FILE = PROJECT_DIR / "test_menu.json"
ORDERS_FILE = PROJECT_DIR / "data" / "orders.json"


def load_menu():
    with MENU_FILE.open("r", encoding="utf-8") as file:
        data = json.load(file)
    return data


MENU_DATA = load_menu()
ITEMS = MENU_DATA["items"]


def normalize_alias(text: str) -> str:
    text = text.lower()
    replacements = {
        "coke": "cold drink", "coca cola": "cold drink", "soft drink": "cold drink",
        "alu": "french", "fries": "french fries", "chiya": "milk tea",
    }
    for old, new in replacements.items():
        text = re.sub(rf"\b{re.escape(old)}\b", new, text)
    return " ".join(text.split())


def find_item(text: str):
    normalized = normalize_alias(text)
    matches = []
    for item in ITEMS:
        names = [item["name"].lower(), *item.get("aliases", [])]
        for name in names:
            name = normalize_alias(name)
            if re.search(rf"(?:^|[^a-z0-9]){re.escape(name)}(?:[^a-z0-9]|$)", normalized):
                matches.append(item)
                break
    if not matches:
        return None
    return max(matches, key=lambda item: len(item["name"]))


def extract_quantity(text: str) -> int:
    match = re.search(r"\b(\d+)\b", text)
    if match:
        return max(1, int(match.group(1)))
    words = {"euta": 1, "ek": 1, "one": 1, "dui": 2, "two": 2, "tin": 3, "three": 3,
             "char": 4, "chaar": 4, "four": 4}
    normalized = text.lower()
    for word, quantity in words.items():
        if re.search(rf"\b{word}\b", normalized):
            return quantity
    return 1


class Cart:
    def __init__(self):
        self.items = {}
        self.delivery = "Not specified"
        self.address = ""
        self.special_instructions = ""
        self.customer_name = ""
        self.awaiting_confirmation = False

    def add(self, item, quantity=1):
        key = item["name"]
        self.items[key] = self.items.get(key, 0) + quantity

    def set_quantity(self, item, quantity):
        if quantity <= 0:
            self.items.pop(item["name"], None)
        else:
            self.items[item["name"]] = quantity

    def remove(self, item):
        self.items.pop(item["name"], None)

    def clear(self):
        self.items.clear()
        self.delivery = "Not specified"
        self.address = ""
        self.special_instructions = ""
        self.awaiting_confirmation = False

    def total(self):
        prices = {item["name"]: item["price"] for item in ITEMS}
        return sum(prices[name] * quantity for name, quantity in self.items.items())

    def summary(self):
        lines = ["Complete order summary:"]
        if not self.items:
            return "Your cart is empty."
        for name, quantity in self.items.items():
            price = next(item["price"] for item in ITEMS if item["name"] == name)
            lines.append(f"{quantity}x {name} – NPR {price * quantity}")
        lines.append(f"TOTAL: NPR {self.total()}")
        lines.append(f"Delivery/Pickup: {self.delivery}")
        if self.address:
            lines.append(f"Address: {self.address}")
        if self.special_instructions:
            lines.append(f"Special instructions: {self.special_instructions}")
        return "\n".join(lines)


class OrderStore:
    def __init__(self, path=ORDERS_FILE):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.orders = self._load()

    def _load(self):
        if not self.path.exists():
            return {}
        try:
            with self.path.open("r", encoding="utf-8") as file:
                return json.load(file)
        except (json.JSONDecodeError, OSError):
            return {}

    def save(self):
        temporary = self.path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(self.orders, file, ensure_ascii=False, indent=2)
        temporary.replace(self.path)

    def create(self, cart, customer_chat_id, customer_name=""):
        existing_numbers = []
        for order in self.orders.values():
            match = re.search(r"ISH-(\d+)", str(order.get("order_id", "")))
            if match:
                existing_numbers.append(int(match.group(1)))
        number = max(existing_numbers, default=1000) + 1
        order_id = f"ISH-{number}"

        items = []
        prices = {item["name"]: item["price"] for item in ITEMS}
        for name, quantity in cart.items.items():
            items.append({
                "name": name,
                "quantity": quantity,
                "unit_price": prices[name],
                "line_total": prices[name] * quantity,
            })

        order = {
            "order_id": order_id,
            "customer_chat_id": normalize_nepal_phone(customer_chat_id),
            "customer_name": customer_name,
            "items": items,
            "total": cart.total(),
            "delivery": cart.delivery,
            "address": cart.address,
            "special_instructions": cart.special_instructions,
            "status": "pending_customer",
            "notification_sent": False,
            "notification_id": str(uuid.uuid4()),
        }
        self.orders[order_id] = order
        self.save()
        return order


def normalize_nepal_phone(phone: str) -> str:
    digits = re.sub(r"[^0-9]", "", str(phone))
    if digits.startswith("977"):
        return digits
    if len(digits) == 10:
        return "977" + digits
    return digits


def format_owner_notification(order: dict) -> str:
    item_lines = []
    for item in order["items"]:
        item_lines.append(
            f"{item['quantity']}x {item['name']} – NPR {item['line_total']} "
            f"(NPR {item['unit_price']} each)"
        )

    customer = order["customer_name"] or "Not provided"
    address = order["address"] or "Not applicable"
    instructions = order["special_instructions"] or "None"
    return "\n".join([
        "NEW ORDER – ISHMARTSHOP",
        "",
        f"Order ID: {order['order_id']}",
        "",
        f"Customer: {customer}",
        f"WhatsApp: {order['customer_chat_id']}",
        "",
        "Items:",
        *item_lines,
        "",
        f"TOTAL: NPR {order['total']}",
        "",
        f"Delivery/Pickup: {order['delivery']}",
        f"Address: {address}",
        f"Special instructions: {instructions}",
        "",
        "Reply 1 to accept, 2 to reject (or: accept <id> / reject <id> reason).",
    ])


CANCEL_PATTERNS = re.compile(r"\b(cancel|radd|cancel gara|order radd|hataideu|band gara)\b", re.I)
CONFIRM_PATTERNS = re.compile(r"\b(confirm|confirmed|pakkai|ho|haan|yes|thik cha|order gara|confirm gara)\b", re.I)


def process_customer_message(cart: Cart, text: str):
    stripped = text.strip()
    normalized = stripped.lower()

    if CANCEL_PATTERNS.search(normalized):
        cart.clear()
        return "Order cancel gareko cha. Cart empty bhaisakyo.", None

    if cart.awaiting_confirmation:
        if CONFIRM_PATTERNS.search(normalized):
            cart.awaiting_confirmation = False
            return None, "confirm"
        if re.search(r"\b(no|nai|chaina|hoina|edit|change|correct)\b", normalized):
            cart.awaiting_confirmation = False
            return "Thek cha, ke change garne?", None

    if re.search(r"\b(total|kati bhayo|kati bho|bill|jamma)\b", normalized):
        if not cart.items:
            return "Your cart is empty.", None
        return f"Your current total is NPR {cart.total()}.", None

    if re.search(r"\b(menu|k cha|ke chha|available|paucha|pau)\b", normalized):
        return menu_text(), None

    if re.search(r"\b(pickup|takeaway|lyau|lyau na|take away)\b", normalized):
        cart.delivery = "Pickup"
        if re.search(r"lyau|delivery", normalized):
            cart.delivery = "Delivery"
        return f"Delivery/Pickup set: {cart.delivery}. Address or special instructions xa bhane lekhnu na.", None

    address_match = re.search(r"(?:address|address ho|ghar|location|thau)\s*(?:[:=-]|ho)?\s*(.+)", stripped, re.I)
    if address_match:
        cart.address = address_match.group(1).strip()
        return "Address add gare. Delivery preference pani set gareko chaina bhane lekhnu na.", None

    instructions_match = re.search(r"(?:special|instructions|instruction|note|khas)\s*(?:[:=-]|bhan)?\s*(.+)", stripped, re.I)
    if instructions_match:
        cart.special_instructions = instructions_match.group(1).strip()
        return "Special instructions add gare.", None

    name_match = re.search(r"(?:mero naam|my name is|name is|naam)\s*(?:ho)?\s*[:=-]?\s*(.+)", stripped, re.I)
    if name_match:
        cart.customer_name = name_match.group(1).strip()
        return f"Thik cha, naam {cart.customer_name} save gare.", None

    item = find_item(stripped)
    if item:
        quantity = extract_quantity(stripped)
        if re.search(r"\b(remove|hata|hataideu|delete|minus)\b", normalized):
            cart.remove(item)
            return f"{item['name']} cart bata hataiyo.", None
        if re.search(r"\b(set|change|parivartan|bancha|gara|gar)\b", normalized) and re.search(r"\b(plate|piece|pcs|quantity|qty|ota|euta|dui|tin|\d+)\b", normalized):
            cart.set_quantity(item, quantity)
            return f"Huss! {item['name']} quantity {quantity} set gare.", None

        cart.add(item, quantity)
        return f"Huss dai 😄 {quantity} x {item['name']} add gare hai.", None

    if re.search(r"\b(summary|cart|order dekha|k bhayo|ready|confirm|complete)\b", normalized):
        if not cart.items:
            return "Your cart is empty.", None
        cart.awaiting_confirmation = True
        return cart.summary() + "\n\nConfirm garna 'confirm' lekhnu na.", None

    return None, None


def menu_text():
    lines = ["TEST DATA menu:"]
    for item in ITEMS:
        lines.append(f"- {item['name']} – NPR {item['price']}")
    return "\n".join(lines)
