import re

from database import db, normalize_phone


def current_products():
    return [product for product in db.list_products() if product["available"]]


def normalize_alias(text: str) -> str:
    text = text.lower()
    replacements = {
        "coke": "cold drink", "coca cola": "cold drink", "soft drink": "cold drink",
        "alu": "french", "fries": "french fries", "chiya": "milk tea",
    }
    for old, new in replacements.items():
        text = re.sub(rf"\b{re.escape(old)}\b", new, text)
    return " ".join(text.split())


def find_item(text: str, items=None):
    items = items if items is not None else current_products()
    normalized = normalize_alias(text)
    matches = []
    for item in items:
        names = [item["name"].lower(), *item.get("aliases", [])]
        for name in names:
            name = normalize_alias(name)
            if re.search(rf"(?:^|[^a-z0-9]){re.escape(name)}(?:[^a-z0-9]|$)", normalized):
                matches.append((len(name), item))
                break
    return max(matches, key=lambda match: match[0])[1] if matches else None


def extract_quantity(text: str) -> int:
    match = re.search(r"\b(\d+)\b", text)
    if match:
        return max(1, int(match.group(1)))
    words = {"euta": 1, "ek": 1, "one": 1, "dui": 2, "two": 2, "tin": 3, "three": 3,
             "char": 4, "chaar": 4, "four": 4}
    for word, quantity in words.items():
        if re.search(rf"\b{word}\b", text.lower()):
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
        self.items[item["name"]] = self.items.get(item["name"], 0) + quantity
        self.awaiting_confirmation = False

    def set_quantity(self, item, quantity):
        if quantity <= 0:
            self.items.pop(item["name"], None)
        else:
            self.items[item["name"]] = quantity
        self.awaiting_confirmation = False

    def remove(self, item):
        self.items.pop(item["name"], None)
        self.awaiting_confirmation = False

    def clear(self):
        self.items.clear()
        self.delivery = "Not specified"
        self.address = ""
        self.special_instructions = ""
        self.awaiting_confirmation = False

    def total(self, items=None):
        items = items if items is not None else current_products()
        prices = {item["name"]: item["price"] for item in items}
        return sum(prices[name] * quantity for name, quantity in self.items.items() if name in prices)

    def summary(self, items=None):
        items = items if items is not None else current_products()
        by_name = {item["name"]: item for item in items}
        if not self.items:
            return "Your cart is empty."
        lines = ["Complete order summary:"]
        for name, quantity in self.items.items():
            product = by_name.get(name)
            if product:
                lines.append(f"{quantity}x {name} – NPR {product['price'] * quantity} (NPR {product['price']} each)")
        lines.extend([f"TOTAL: NPR {self.total(items)}", f"Delivery/Pickup: {self.delivery}"])
        if self.address:
            lines.append(f"Address: {self.address}")
        if self.special_instructions:
            lines.append(f"Special instructions: {self.special_instructions}")
        return "\n".join(lines)


def menu_text():
    products = current_products()
    if not products:
        return "No products are currently available. Ask the shop to confirm the menu."
    lines = ["Current available menu (live from the admin database):"]
    for product in products:
        lines.append(f"- {product['name']} – NPR {product['price']}")
    return "\n".join(lines)


CANCEL_PATTERN = re.compile(r"\b(cancel|radd|hataideu|band gara)\b", re.I)
CONFIRM_PATTERN = re.compile(r"\b(confirm|confirmed|pakkai|yes|haan|thik cha|order gara|confirm gara)\b", re.I)


def process_customer_message(cart: Cart, text: str):
    stripped = text.strip()
    normalized = stripped.lower()
    items = current_products()

    if CANCEL_PATTERN.search(normalized):
        cart.clear()
        return "Order cancel gareko cha. Cart empty bhaisakyo.", None

    if cart.awaiting_confirmation:
        if CONFIRM_PATTERN.search(normalized):
            if not cart.items:
                return "Your cart is empty.", None
            cart.awaiting_confirmation = False
            return None, "confirm"
        if re.search(r"\b(no|nai|chaina|hoina|edit|change|correct)\b", normalized):
            cart.awaiting_confirmation = False
            return "Thek cha, ke change garne?", None

    if re.search(r"\b(total|kati bhayo|kati bho|bill|jamma)\b", normalized):
        return (f"Your current total is NPR {cart.total(items)}." if cart.items else "Your cart is empty."), None

    if re.search(r"\b(menu|available|paucha|pau)\b", normalized):
        return menu_text(), None

    if re.search(r"\b(delivery|deliver|ghar samma|pickup|takeaway|take away|lyau)\b", normalized):
        cart.delivery = "Delivery" if re.search(r"delivery|deliver|ghar samma|lyau", normalized) else "Pickup"
        return f"Delivery/Pickup set: {cart.delivery}. Address xa bhane pathaunu na.", None

    address_match = re.search(r"(?:address|location|thau|ghar)\s*(?:[:=-]|ho)?\s*(.+)", stripped, re.I)
    if address_match:
        cart.address = address_match.group(1).strip()
        cart.delivery = "Delivery"
        return "Address add gare hai.", None

    instructions_match = re.search(r"(?:special instructions?|note|khas)\s*(?:[:=-]|bhan)?\s*(.+)", stripped, re.I)
    if instructions_match:
        cart.special_instructions = instructions_match.group(1).strip()
        return "Special instructions add gare.", None

    name_match = re.search(r"(?:mero naam|my name is|name is|naam)\s*(?:ho)?\s*[:=-]?\s*(.+)", stripped, re.I)
    if name_match:
        cart.customer_name = name_match.group(1).strip()
        return f"Thik cha, naam {cart.customer_name} save gare.", None

    item = find_item(stripped, items)
    if item:
        quantity = extract_quantity(stripped)
        if re.search(r"\b(remove|hata|delete|minus)\b", normalized):
            cart.remove(item)
            return f"{item['name']} cart bata hataiyo.", None
        if re.search(r"\b(set|change|parivartan)\b", normalized):
            cart.set_quantity(item, quantity)
            return f"Huss! {item['name']} quantity {quantity} set gare.", None
        cart.add(item, quantity)
        return f"Huss dai 😄 {quantity} x {item['name']} add gare hai.", None

    if re.search(r"\b(summary|cart|order dekha|ready|confirm|complete|checkout)\b", normalized):
        if not cart.items:
            return "Your cart is empty.", None
        cart.awaiting_confirmation = True
        return cart.summary(items) + "\n\nConfirm garna 'confirm' lekhnu na, wa change bhaye bhannuhos.", None

    return None, None


def format_owner_notification(order: dict) -> str:
    item_lines = [
        f"{item['quantity']}x {item['name']} – NPR {item['line_total']} (NPR {item['unit_price']} each)"
        for item in order["items"]
    ]
    return "\n".join([
        "NEW ORDER – ISHMARTSHOP", "", f"Order ID: {order['order_id']}", "",
        f"Customer: {order.get('customer_name') or 'Not provided'}",
        f"WhatsApp: {order.get('customer_phone') or order.get('customer_chat_id', '')}", "",
        "Items:", *item_lines, "", f"TOTAL: NPR {order['total']}", "",
        f"Delivery/Pickup: {order.get('fulfillment', order.get('delivery', 'Not specified'))}",
        f"Address: {order.get('address') or 'Not applicable'}",
        f"Special instructions: {order.get('special_instructions') or 'None'}",
    ])


def normalize_nepal_phone(phone: str) -> str:
    return normalize_phone(phone)
