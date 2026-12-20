import re
from copy import deepcopy
from difflib import SequenceMatcher

from database import db, normalize_phone


WORKFLOW_STATES = {
    "browsing", "adding_items", "collecting_customer_details",
    "awaiting_customer_confirmation", "confirmed", "cancelled",
}
SERVICE_AREA_MESSAGE = (
    "Maaf garnuhola hajur, ahile hami Dharan bhitra matra delivery garna sakchhau."
)
KNOWN_OUTSIDE_AREAS = (
    "Itahari", "Biratnagar", "Inaruwa", "Kathmandu", "Birtamod", "Damak",
    "Urlabari", "Tarahara", "Kakarbhitta", "Lahan", "Rajbiraj", "Ilam", "Bhedetar",
)
LOCATION_SCRIPT_ALIASES = {
    "dharan": ("धरान",), "itahari": ("इटहरी",), "biratnagar": ("विराटनगर",),
    "inaruwa": ("इनरुवा",), "kathmandu": ("काठमाडौं", "काठमाडौँ"),
    "birtamod": ("बिर्तामोड",), "damak": ("दमक",), "urlabari": ("उर्लाबारी",),
    "tarahara": ("तरहरा",), "kakarbhitta": ("काकडभिट्टा",), "lahan": ("लहान",),
    "rajbiraj": ("राजविराज",), "ilam": ("इलाम",), "bhedetar": ("भेडेटार",),
}
NUMBER_WORDS = {
    "euta": 1, "uta": 1, "ek": 1, "one": 1, "a": 1, "an": 1,
    "dui": 2, "duiota": 2, "two": 2, "tin": 3, "teen": 3, "three": 3,
    "char": 4, "chaar": 4, "four": 4, "panch": 5, "paanch": 5, "five": 5,
    "chha": 6, "saat": 7, "aath": 8, "nau": 9, "das": 10,
    "एक": 1, "दुई": 2, "तीन": 3, "चार": 4, "पाँच": 5, "पाच": 5,
}
POSITIVE_PATTERN = re.compile(r"\b(yes|yeah|yep|ho|haan|hajur|thik cha|pakkai|confirm)\b|हुन्छ|हो", re.I)
CANCEL_PATTERN = re.compile(r"\b(cancel|radd|band gara|order cancel)\b|रद्द", re.I)
CHECKOUT_PATTERN = re.compile(r"\b(check ?out|place order|order gara|confirm order|order confirm|finalize)\b|अर्डर गर", re.I)
QUESTION_PATTERN = re.compile(r"\b(available|cha|cha ki|paucha|pauxa|price kati|kasto cha)\b|\?$", re.I)
GREETING_PATTERN = re.compile(
    r"^(?:hi|hello|hey|namaste|namaskar|nmaaste|snamaste|hola|good\s+(?:morning|afternoon|evening))[!,. ]*$",
    re.I,
)
AVAILABILITY_PATTERN = re.compile(
    r"\b(available|cha|chha|chha\?|cha\?|paucha|pauxa|do\s+you\s+have|have\s+you\s+got|is\s+.+\s+available)\b|\?$",
    re.I,
)
ORDER_REQUEST_PATTERN = re.compile(
    r"\b(give|gimme|get|want|need|order|buy|deu|dinus|dinu|chahiyo|chahincha|halko|add|kinnu)\b",
    re.I,
)
STOP_SUBJECT_WORDS = {
    "boy", "girl", "please", "pls", "dai", "didi", "bhai", "sister", "brother",
    "give", "gimme", "get", "me", "want", "need", "order", "buy", "deu", "dinus",
    "dinu", "chahiyo", "chahincha", "halko", "add", "the", "a", "an", "some",
    "to", "for", "now", "today", "momo", "momos", "plate", "plates", "piece", "pieces",
    "packet", "packets", "euta", "dui", "tin", "cha", "chha", "chai", "ani",
}


def current_products(database=None):
    repository = database or db
    return [product for product in repository.list_products() if product["available"] and not product["archived"]]


def customer_identity(chat_id):
    value = str(chat_id or "").strip()
    phone = normalize_phone(value.split("@", 1)[0])
    return f"wa:{phone}" if phone else f"wa:{value}"


class Cart:
    def __init__(self):
        self.items = {}
        self.delivery = "Not specified"
        self.fulfillment_confirmed = False
        self.address = ""
        self.address_candidate = ""
        self.address_validated = False
        self.special_instructions = ""
        self.customer_name = ""
        self.customer_phone = ""
        self.contact_confirmed = False
        self.state = "browsing"
        self.pending_question = ""
        self.pending_quantity = 0
        self.pending_items = []
        self.awaiting_confirmation = False
        self.last_item = ""
        self.item_customizations = {}
        self.general_note = ""
        self.confirmation_key = ""
        self.customer_chat_id = ""
        self.conversation_history = []
        self.consecutive_unknown = 0
        self.profile_edit_return_question = ""
        self.excluded_products = []
        self.last_change_snapshot = None

    @classmethod
    def from_dict(cls, state):
        cart = cls()
        for key, value in (state or {}).items():
            if hasattr(cart, key):
                setattr(cart, key, value)
        cart.items = {str(name): int(quantity) for name, quantity in cart.items.items() if int(quantity) > 0}
        if cart.state not in WORKFLOW_STATES:
            cart.state = "browsing"
        cart.awaiting_confirmation = cart.state == "awaiting_customer_confirmation"
        cart.conversation_history = [
            {"role": str(turn.get("role", "")), "text": str(turn.get("text", ""))[:1000]}
            for turn in (cart.conversation_history or [])[-6:]
            if isinstance(turn, dict) and turn.get("role") in {"user", "assistant"}
        ]
        try:
            cart.consecutive_unknown = max(0, min(2, int(cart.consecutive_unknown)))
        except (TypeError, ValueError):
            cart.consecutive_unknown = 0
        cart.excluded_products = list(dict.fromkeys(
            str(name) for name in (cart.excluded_products or []) if isinstance(name, str)
        ))
        return cart

    def to_dict(self):
        return {
            "items": self.items,
            "delivery": self.delivery,
            "fulfillment_confirmed": self.fulfillment_confirmed,
            "address": self.address,
            "address_candidate": self.address_candidate,
            "address_validated": self.address_validated,
            "special_instructions": self.special_instructions,
            "customer_name": self.customer_name,
            "customer_phone": self.customer_phone,
            "contact_confirmed": self.contact_confirmed,
            "state": self.state,
            "pending_question": self.pending_question,
            "pending_quantity": self.pending_quantity,
            "pending_items": self.pending_items,
            "awaiting_confirmation": self.awaiting_confirmation,
            "last_item": self.last_item,
            "item_customizations": self.item_customizations,
            "general_note": self.general_note,
            "confirmation_key": self.confirmation_key,
            "customer_chat_id": self.customer_chat_id,
            "conversation_history": self.conversation_history[-6:],
            "consecutive_unknown": self.consecutive_unknown,
            "profile_edit_return_question": self.profile_edit_return_question,
            "excluded_products": self.excluded_products,
            "last_change_snapshot": self.last_change_snapshot,
        }

    @classmethod
    def load(cls, repository, chat_id):
        state = repository.load_customer_cart(customer_identity(chat_id))
        return cls.from_dict(state) if state else cls()

    def save(self, repository, chat_id):
        repository.save_customer_cart(customer_identity(chat_id), self.to_dict())

    def remember(self, role, text):
        if role in {"user", "assistant"} and str(text or "").strip():
            self.conversation_history.append({"role": role, "text": str(text).strip()[:1000]})
            self.conversation_history = self.conversation_history[-6:]

    def _snapshot(self):
        self.last_change_snapshot = {
            "items": deepcopy(self.items),
            "item_customizations": deepcopy(self.item_customizations),
            "excluded_products": list(self.excluded_products),
            "general_note": self.general_note,
        }

    def add(self, item, quantity=1):
        self._snapshot()
        name = item["name"]
        self.items[name] = self.items.get(name, 0) + quantity
        self.excluded_products = [name for name in self.excluded_products if name != item["name"]]
        self.last_item = name
        self._changed()

    def set_quantity(self, item, quantity):
        self._snapshot()
        if quantity <= 0:
            self.items.pop(item["name"], None)
            self.item_customizations.pop(item["name"], None)
        else:
            self.items[item["name"]] = quantity
        self.last_item = item["name"]
        self._changed()

    def remove(self, item):
        self._snapshot()
        self.items.pop(item["name"], None)
        self.item_customizations.pop(item["name"], None)
        self.last_item = item["name"]
        self._changed()

    def _changed(self):
        self.state = "adding_items" if self.items else "browsing"
        self.awaiting_confirmation = False
        self.pending_question = ""

    def clear(self, state="cancelled"):
        self._snapshot()
        self.items.clear()
        self.delivery = "Not specified"
        self.fulfillment_confirmed = False
        self.address = ""
        self.address_candidate = ""
        self.address_validated = False
        self.special_instructions = ""
        self.state = state
        self.pending_question = ""
        self.pending_items = []
        self.awaiting_confirmation = False
        self.last_item = ""
        self.item_customizations.clear()
        self.general_note = ""
        self.excluded_products = []

    def undo(self):
        if not isinstance(self.last_change_snapshot, dict):
            return False
        snapshot = self.last_change_snapshot
        self.items = deepcopy(snapshot.get("items", {}))
        self.item_customizations = deepcopy(snapshot.get("item_customizations", {}))
        self.excluded_products = list(snapshot.get("excluded_products", []))
        self.general_note = str(snapshot.get("general_note", ""))
        self.last_change_snapshot = None
        self.state = "adding_items" if self.items else "browsing"
        self.pending_question = ""
        self.pending_items = []
        self.awaiting_confirmation = False
        return True

    def total(self, items=None, database=None):
        products = items if items is not None else current_products(database)
        prices = {item["name"]: item["price"] for item in products}
        customization_total = 0
        option_lookup = {str(option["name"]).casefold(): option for option in database.list_customizations(include_unavailable=False)} if hasattr(database, "list_customizations") else {}
        base_total = sum(prices[name] * quantity for name, quantity in self.items.items() if name in prices)
        for name, quantity in self.items.items():
            custom = self.item_customizations.get(name, {})
            for extra in custom.get("selected_extras", []):
                option = option_lookup.get(str(extra).casefold())
                if option and option.get("price") is not None:
                    customization_total += int(option["price"]) * quantity
        return base_total + customization_total

    def summary(self, items=None, database=None, include_customer=False):
        products = items if items is not None else current_products(database)
        by_name = {item["name"]: item for item in products}
        if not self.items:
            return "Your cart is empty."
        lines = ["Tapai ko current cart:"]
        if include_customer:
            lines = [
                "Thik chha hajur! Hajur ko order confirm garnu agadi details heram hai:",
                f"Naam: {self.customer_name}",
                f"Contact: {self.customer_phone}",
                "Order:",
            ]
            if self.delivery == "Delivery":
                lines.insert(3, f"Address: {self.address}")
        for name, quantity in self.items.items():
            product = by_name.get(name)
            if product:
                lines.append(f"{quantity}x {name} – NPR {product['price'] * quantity} (NPR {product['price']} each)")
                custom = self.item_customizations.get(name, {})
                for extra in custom.get("selected_extras", []):
                    option = next((entry for entry in getattr(database, "list_customizations", lambda **_kwargs: [])(include_unavailable=False)
                                   if str(entry["name"]).casefold() == str(extra).casefold()), None) if database else None
                    charge = int(option["price"]) * quantity if option and option.get("price") is not None else 0
                    suffix = f" (NPR {charge})" if charge else ""
                    lines.append(f"  + Extra: {extra}{suffix}")
                for removed in custom.get("removed_ingredients", []):
                    lines.append(f"  - No: {removed}")
                for pref in custom.get("preparation_preferences", []):
                    lines.append(f"  Preparation: {pref}")
                for pref in custom.get("packaging_preferences", []):
                    lines.append(f"  Packaging: {pref}")
                if custom.get("special_instructions"):
                    lines.append(f"  Instructions: {custom['special_instructions']}")
        lines.extend([f"TOTAL: NPR {self.total(products, database)}", f"Delivery/Pickup: {self.delivery}"])
        if self.address:
            lines.append(f"Address: {self.address}")
        if self.special_instructions:
            lines.append(f"Special instructions: {self.special_instructions}")
        if self.general_note:
            lines.append(f"General note: {self.general_note}")
        return "\n".join(lines)


def _alias_variants(alias):
    alias = str(alias).strip().lower()
    variants = {alias}
    replacements = {
        "chicken": ("chiken", "chickn"),
        "chowmein": ("chow mein", "chowmin"),
        "momo": ("momos",),
        "cold drinks": ("cold drink", "coke", "coca cola", "soft drink"),
        "cold drink": ("cold drinks", "coke", "coca cola", "soft drink"),
        "french fries": ("fries", "alu fries"),
        "milk tea": ("chiya", "tea"),
    }
    for source, choices in replacements.items():
        if source in alias:
            variants.update(alias.replace(source, choice) for choice in choices)
    return variants


def _product_mentions(text, items):
    candidates = []
    for item in items:
        aliases = {item["name"], *item.get("aliases", [])}
        for alias in aliases:
            for variant in _alias_variants(alias):
                phrase = r"\s+".join(re.escape(part) for part in variant.split())
                for match in re.finditer(rf"(?<!\w){phrase}(?!\w)", text, re.I):
                    candidates.append((match.start(), match.end(), item))
    candidates.sort(key=lambda hit: (hit[0], -(hit[1] - hit[0])))
    selected = []
    for candidate in candidates:
        if any(candidate[0] < current[1] and candidate[1] > current[0] for current in selected):
            continue
        selected.append(candidate)
    return selected


def find_item(text: str, items=None, database=None):
    products = items if items is not None else current_products(database)
    mentions = _product_mentions(text, products)
    return max(mentions, key=lambda hit: hit[1] - hit[0])[2] if mentions else None


def _quantity_tokens(text):
    translated = text.translate(str.maketrans("०१२३४५६७८९", "0123456789"))
    matches = [(int(match.group(1)), match.start(), match.end()) for match in re.finditer(r"(?<!\w)(\d+)(?!\w)", translated)]
    words_pattern = "|".join(re.escape(word) for word in sorted(NUMBER_WORDS, key=len, reverse=True))
    matches.extend((quantity, match.start(), match.end()) for match in re.finditer(rf"(?<!\w)({words_pattern})(?!\w)", translated, re.I)
                   for word, quantity in NUMBER_WORDS.items() if match.group(1).lower() == word.lower())
    return sorted(matches, key=lambda token: token[1])


def extract_quantity(text: str) -> int:
    tokens = _quantity_tokens(text)
    return tokens[-1][0] if tokens else 1


def _quantities_for_mentions(text, mentions):
    return [quantity for quantity, _explicit in _quantity_details_for_mentions(text, mentions)]


def _quantity_details_for_mentions(text, mentions):
    quantities = []
    previous_end = 0
    for index, (start, end, _item) in enumerate(mentions):
        before = text[previous_end:start]
        quantity_tokens = _quantity_tokens(before)
        if not quantity_tokens:
            next_start = mentions[index + 1][0] if index + 1 < len(mentions) else len(text)
            quantity_tokens = _quantity_tokens(text[end:next_start])
        quantities.append((quantity_tokens[-1][0] if quantity_tokens else 1, bool(quantity_tokens)))
        previous_end = end
    return quantities


def menu_text(database=None):
    products = current_products(database)
    if not products:
        return "No products are currently available. Ask the shop to confirm the menu."
    return "\n".join(["Current available menu (live from the admin database):"] + [
        f"- {product['name']} – NPR {product['price']}" for product in products
    ])


def _matches(pattern, text):
    return re.search(pattern, text, re.I) is not None


def _verified_sender_phone(sender_id):
    value = str(sender_id or "").strip()
    if not value.endswith("@c.us"):
        return ""
    digits = re.sub(r"\D", "", value.rsplit("@", 1)[0])
    if len(digits) == 10 and digits.startswith(("97", "98")):
        return "977" + digits
    if len(digits) == 13 and digits.startswith(("97797", "97798")):
        return digits
    return ""


def _normalize_customer_phone(value):
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 10 and digits.startswith(("97", "98")):
        return "977" + digits
    if len(digits) == 13 and digits.startswith(("97797", "97798")):
        return digits
    return ""


def _is_full_name(value):
    parts = re.findall(r"[A-Za-z\u0900-\u097f]+", str(value or ""))
    return len(parts) >= 2


def _has_specific_address(address):
    detail_patterns = (
        r"\b(?:ward|wada)\s*[0-9०-९]+\b", r"\b(?:house|ghar)\s*(?:no\.?|number|#)?\s*[0-9०-९]+\b",
        r"\b(?:tole|tol|chowk|chok|road|marg|street|galli|near|beside|opposite|landmark)\b",
        r"(?:वडा\s*[0-9०-९]+|टोल|चोक|मार्ग|सडक|गल्ली|घर\s*(?:नं|नम्बर))",
    )
    return any(re.search(pattern, address, re.I) for pattern in detail_patterns)


def _service_area_status(address, repository):
    configured_areas = repository.get_business_setting("service_areas", ["Dharan"])
    areas = [str(area).strip() for area in configured_areas if str(area).strip()] if isinstance(configured_areas, list) else ["Dharan"]
    if not areas:
        areas = ["Dharan"]
    folded = address.casefold()
    def contains_location(area):
        names = [area, *LOCATION_SCRIPT_ALIASES.get(area.casefold(), ())]
        return any(re.search(rf"(?<!\w){re.escape(name.casefold())}(?!\w)", folded) for name in names)

    configured = {area.casefold() for area in areas}
    if any(contains_location(area) for area in KNOWN_OUTSIDE_AREAS if area.casefold() not in configured):
        return "outside"
    if any(contains_location(area) for area in areas):
        return "inside"
    explicit = re.search(r"(?:city|municipality|nagarpalika|municipality ho|city ho)\s*[:=-]?\s*([\w\u0900-\u097f -]+)", address, re.I)
    if explicit:
        location = explicit.group(1).strip().split(",", 1)[0].split(" ward", 1)[0].strip()
        if location:
            return "inside" if any(area.casefold() == location.casefold() for area in areas) else "outside"
    return "ambiguous"


def _area_rejection(repository):
    configured_areas = repository.get_business_setting("service_areas", ["Dharan"])
    areas = [str(area).strip() for area in configured_areas if str(area).strip()] if isinstance(configured_areas, list) else ["Dharan"]
    if areas == ["Dharan"]:
        return SERVICE_AREA_MESSAGE
    return f"Maaf garnuhola hajur, ahile hami {', '.join(areas)} bhitra matra delivery garna sakchhau."


def _next_checkout_question(cart, repository):
    cart.state = "collecting_customer_details"
    cart.awaiting_confirmation = False
    if cart.customer_phone:
        normalized_phone = _normalize_customer_phone(cart.customer_phone)
        cart.customer_phone = normalized_phone
        if not normalized_phone:
            cart.contact_confirmed = False
    if not cart.fulfillment_confirmed:
        cart.pending_question = "fulfillment"
        return "Would you like delivery or takeaway/pickup? (Delivery ki pickup garnuhunchha?)"
    if cart.delivery == "Delivery" and not cart.address_validated:
        cart.pending_question = "address"
        areas = repository.get_business_setting("service_areas", ["Dharan"])
        area_label = ", ".join(str(area).strip() for area in areas if str(area).strip()) or "Dharan"
        return f"Please share your delivery address in {area_label}, including your ward number and tole name. For example: Ward 5, Bijaypur, Dharan."
    if not _is_full_name(cart.customer_name):
        cart.pending_question = "name"
        return "May I have your full name for the order? (Order ko lagi hajur ko pura naam dinu hola.)"
    if not cart.customer_phone:
        cart.pending_question = "contact"
        return "Please share your contact phone number so the shop can contact you about your order. (Shop le samparka garna milne phone number dinu hola.)"
    if not cart.contact_confirmed:
        cart.pending_question = "contact"
        return f"You shared {cart.customer_phone}. Is this number correct for the order? (Yo number thik chha?)"
    cart.pending_question = ""
    cart.state = "awaiting_customer_confirmation"
    cart.awaiting_confirmation = True
    return cart.summary(database=repository, include_customer=True) + "\n\nKe yo details sabai thik chha hajur? Confirm garnu hola, wa kehi change bhaye bhannuhos."


def _save_address(cart, address, repository, city_reply=False):
    candidate = f"{cart.address_candidate}, {address}".strip(", ") if (city_reply or cart.pending_question == "address") and cart.address_candidate else address.strip()
    status = _service_area_status(candidate, repository)
    if status == "outside":
        cart.address = ""
        cart.address_validated = False
        cart.address_candidate = ""
        cart.pending_question = "address"
        return _area_rejection(repository)
    if status == "ambiguous" and cart.delivery == "Delivery":
        cart.address_candidate = candidate
        cart.pending_question = "city"
        areas = repository.get_business_setting("service_areas", ["Dharan"])
        area_label = ", ".join(str(area).strip() for area in areas if str(area).strip()) or "Dharan"
        return f"Hajur ko delivery location kun city/municipality ma parcha? Hami ahile {area_label} bhitra matra delivery garchhau."
    if not _has_specific_address(candidate):
        cart.address_candidate = candidate
        cart.pending_question = "address"
        return "Yo area ali general bhayo hajur. Ward/house number, tole, chowk, wa najik ko landmark dinu hola."
    cart.address = candidate
    cart.address_candidate = ""
    cart.address_validated = True
    cart.pending_question = ""
    return _next_checkout_question(cart, repository)


def _handle_pending_answer(cart, text, repository):
    answer = text.strip()
    pending = cart.pending_question
    edit_fields = {
        "profile_edit_name": "name",
        "profile_edit_contact": "contact",
        "profile_edit_location": "location",
    }
    if pending in edit_fields:
        field = edit_fields[pending]
        if field == "name":
            if not _is_full_name(answer):
                return "Hajur ko full name dinu hola, first ra last name sahit."
            cart.customer_name = answer[:120]
            repository.save_customer_profile(customer_identity(cart.customer_chat_id), name=cart.customer_name)
            confirmation = f"Name update gare: {cart.customer_name}."
        elif field == "contact":
            phone = _normalize_customer_phone(answer)
            if not phone:
                return "Valid Nepal mobile number pathaunuhos."
            cart.customer_phone = phone
            cart.contact_confirmed = True
            repository.save_customer_profile(customer_identity(cart.customer_chat_id), contact_phone=phone)
            confirmation = f"Contact number update gare: {phone}."
        else:
            status = _service_area_status(answer, repository)
            if status == "outside":
                return _area_rejection(repository)
            if cart.delivery == "Delivery" and status != "inside":
                return "Location kun city/municipality ma ho? Delivery area bhitra ko city ra exact address dinu hola."
            if not _has_specific_address(answer):
                return "Exact address dinu hola: ward/house number, tole, chowk, wa najik ko landmark."
            cart.address = answer[:500]
            cart.address_candidate = ""
            cart.address_validated = True
            repository.save_customer_profile(customer_identity(cart.customer_chat_id), location=cart.address)
            confirmation = f"Location update gare: {cart.address}."
        return_question = cart.profile_edit_return_question
        cart.profile_edit_return_question = ""
        cart.pending_question = return_question
        if return_question:
            return f"{confirmation} { _next_checkout_question(cart, repository) }"
        return confirmation

    if pending in {"name", "contact", "address", "city"}:
        if _matches(r"\b(pickup|takeaway|take away)\b", answer):
            cart.delivery = "Pickup"
            cart.fulfillment_confirmed = True
            cart.address = ""
            cart.address_candidate = ""
            cart.address_validated = False
            return _next_checkout_question(cart, repository)
        if _matches(r"\b(delivery|deliver|ghar samma)\b", answer):
            if cart.delivery != "Delivery":
                cart.address = ""
                cart.address_candidate = ""
                cart.address_validated = False
            cart.delivery = "Delivery"
            cart.fulfillment_confirmed = True
            return _next_checkout_question(cart, repository)

    if pending == "name":
        name = re.sub(r"^(?:my name is|mero naam|naam)\s*[:=-]?\s*", "", answer, flags=re.I).strip()
        if not _is_full_name(name):
            return "Hajur ko full name dinu hola, first ra last name sahit."
        cart.customer_name = name
        cart.pending_question = ""
        return _next_checkout_question(cart, repository)
    if pending == "contact":
        if POSITIVE_PATTERN.search(answer):
            cart.contact_confirmed = bool(cart.customer_phone)
            if not cart.contact_confirmed:
                cart.pending_question = "contact"
                return "Contact number pathaunu na."
        else:
            phone = _normalize_customer_phone(answer)
            if not phone:
                cart.pending_question = "contact"
                return "Hajur ko valid Nepal mobile number (+977 sahit) dinu hola, wa WhatsApp number nai use garna 'yes' lekhnu."
            cart.customer_phone = phone
            cart.contact_confirmed = False
            return f"You shared {phone}. Is this number correct for the order? (Yo number thik chha?)"
        cart.pending_question = ""
        return _next_checkout_question(cart, repository)
    if pending == "item_quantity":
        quantity_tokens = _quantity_tokens(answer)
        if not quantity_tokens or not 1 <= quantity_tokens[-1][0] <= 99:
            return "Kati ota chahinchha hajur? 1 dekhi 99 samma quantity dinu hola."
        missing = next((entry for entry in cart.pending_items if entry["quantity"] is None), None)
        if not missing:
            cart.pending_question = ""
            cart.pending_items = []
            return "Kun item ko quantity sodheko ho bhanera clear bhayena. Item ra quantity feri pathaunu hola."
        missing["quantity"] = quantity_tokens[-1][0]
        next_missing = next((entry for entry in cart.pending_items if entry["quantity"] is None), None)
        if next_missing:
            return f"{next_missing['name']} kati ota chahinchha hajur?"
        pending_items = cart.pending_items
        cart.pending_items = []
        cart.pending_question = ""
        for entry in pending_items:
            product = next((item for item in current_products(repository) if item["name"] == entry["name"]), None)
            if not product:
                continue
            if entry["action"] == "set_quantity":
                cart.set_quantity(product, entry["quantity"])
            else:
                cart.add(product, entry["quantity"])
        return "Huss, cart update bhayo:\n" + cart.summary(database=repository)
    if pending == "fulfillment":
        if _matches(r"\b(pickup|takeaway|take away)\b", answer):
            cart.delivery = "Pickup"
            cart.fulfillment_confirmed = True
            cart.address = ""
            cart.address_candidate = ""
            cart.address_validated = False
        elif _matches(r"\b(delivery|deliver|ghar samma)\b", answer):
            cart.delivery = "Delivery"
            cart.fulfillment_confirmed = True
        else:
            return "Delivery ki pickup? Euta choose garnuhos."
        cart.pending_question = ""
        return _next_checkout_question(cart, repository)
    if pending == "city":
        return _save_address(cart, answer, repository, city_reply=True)
    if pending == "address":
        return _save_address(cart, answer, repository)
    return None


def _customization_target(cart):
    if cart.last_item in cart.items:
        return cart.last_item
    if len(cart.items) == 1:
        return next(iter(cart.items))
    return ""


def _ensure_item_customization(cart, name):
    if not name:
        return None
    return cart.item_customizations.setdefault(name, {
        "selected_extras": [],
        "removed_ingredients": [],
        "preparation_preferences": [],
        "packaging_preferences": [],
        "special_instructions": "",
    })


def _append_general_note(cart, note):
    note = str(note or "").strip()[:1000]
    if note and note.casefold() not in cart.general_note.casefold():
        cart.general_note = "; ".join(part for part in (cart.general_note, note) if part)[:1000]


def process_customer_message(cart: Cart, text: str, database=None, sender_phone="", classify_items=True, defer_support_intents=False):
    repository = database or db
    stripped = text.strip()
    normalized = stripped.casefold()
    items = current_products(repository)
    if sender_phone:
        cart.customer_chat_id = str(sender_phone)
    if sender_phone and not cart.customer_phone:
        cart.customer_phone = _verified_sender_phone(sender_phone)

    edit_pending = {
        "profile_edit_name", "profile_edit_contact", "profile_edit_location",
    }
    if cart.pending_question in edit_pending:
        response = _handle_pending_answer(cart, stripped, repository)
        if response:
            return response, None

    contact_terms = r"(?:contact\s+number|phone\s+number|mobile\s+number|contact|phone|mobile|number)"
    edit_patterns = (
        ("name", re.compile(r"\b(?:change|update|edit|correct)\s+(?:my\s+)?(?:full\s+)?name\s+(?:to|as)\s+(.+)$|\bmy name is\s+(.+)$", re.I)),
        ("contact", re.compile(rf"\b(?:change|update|edit|correct)\s+(?:my\s+)?{contact_terms}\s+(?:to|as)\s+(.+)$|\bmy new {contact_terms}\s+(?:is\s+)?(.+)$", re.I)),
        ("location", re.compile(r"\b(?:change|update|edit|correct)\s+(?:my\s+)?(?:location|address)\s+(?:to|as)\s+(.+)$|\bmy (?:new )?(?:location|address) is\s+(.+)$", re.I)),
    )
    request_pattern = re.compile(rf"\b(?:change|update|edit|correct)\s+(?:my\s+)?(full name|name|{contact_terms}|location|address)\s*[.!?]*$", re.I)
    request = request_pattern.search(stripped)
    if request:
        target = request.group(1).casefold()
        field = "name" if "name" in target else "contact" if any(term in target for term in ("contact", "phone", "mobile", "number")) else "location"
        cart.profile_edit_return_question = cart.pending_question
        cart.pending_question = {"name": "profile_edit_name", "contact": "profile_edit_contact", "location": "profile_edit_location"}[field]
        prompts = {
            "name": "Sure, what full name should I use?",
            "contact": "Sure, what Nepal mobile number should I use?",
            "location": "Sure, what location or address should I save?",
        }
        return prompts[field], None

    for field, pattern in edit_patterns:
        match = pattern.search(stripped)
        if not match:
            continue
        value = next((group.strip().rstrip(".!?") for group in match.groups() if group and group.strip()), "")
        cart.profile_edit_return_question = cart.pending_question
        cart.pending_question = {"name": "profile_edit_name", "contact": "profile_edit_contact", "location": "profile_edit_location"}[field]
        response = _handle_pending_answer(cart, value, repository)
        if response:
            return response, None

    if CANCEL_PATTERN.search(normalized):
        cart.clear("cancelled")
        return "Order cancel gareko cha. Cart empty bhaisakyo.", None

    if cart.state == "awaiting_customer_confirmation":
        if POSITIVE_PATTERN.search(normalized):
            if (cart.items and _is_full_name(cart.customer_name) and cart.customer_phone
                    and cart.contact_confirmed and cart.fulfillment_confirmed
                    and (cart.delivery == "Pickup" or cart.delivery == "Delivery" and cart.address_validated)):
                return None, "confirm"
        if _matches(r"\b(no|nai|hoina|edit|change|correct)\b|होइन", normalized):
            cart.state = "adding_items"
            cart.awaiting_confirmation = False
            cart.pending_question = ""
            return "Thek cha, ke change garne?", None

    if _matches(r"\b(total|kati bhayo|kati bho|kati cha|bill|jamma)\b|जम्मा|कति", normalized):
        return (f"Tapai ko current total NPR {cart.total(items, repository)} ho." if cart.items else "Your cart is empty."), None

    status_question = _matches(r"\b(order status|status of (?:my )?order|order.*(?:confirm|status)|(?:confirm|confirmed).*order|mero order.*(?:confirm|status))\b|मेरो अर्डर.*(?:पुष्टि|स्थिति)", normalized)
    if status_question and not (defer_support_intents and classify_support_intent(stripped) == "order_status"):
        orders = repository.list_customer_orders(cart.customer_chat_id) if cart.customer_chat_id and hasattr(repository, "list_customer_orders") else []
        if not orders:
            return "Yo WhatsApp bata purano order bhetiyena hajur.", None
        latest = orders[0]
        return f"Tapai ko latest order {latest['order_id']} ko status: {latest['status']}.", None

    cart_question = _matches(r"\b(what have i ordered|what is in my cart|my cart|cart|mero order|order ma|order dekha|k k bhayo|k k cha|summary)\b|मेरो अर्डर|के के", normalized)
    if cart_question and (cart.pending_question or classify_support_intent(stripped) != "order_status"):
        return cart.summary(items, repository), None

    if _matches(r"\b(menu|available|paucha|pauxa|menu dekha)\b", normalized):
        return menu_text(repository), None

    if cart.state == "collecting_customer_details" and cart.pending_question:
        detail_answer = _handle_pending_answer(cart, stripped, repository)
        if detail_answer:
            return detail_answer, None

    if cart.pending_question == "item_quantity":
        quantity_answer = _handle_pending_answer(cart, stripped, repository)
        if quantity_answer:
            return quantity_answer, None

    if cart.pending_question in {"momo_variant", "chowmein_variant"}:
        family = "momo" if cart.pending_question == "momo_variant" else "chowmein"
        variant = re.search(r"\b(buff|chicken|veg|vegetable)\b", normalized)
        product = next((item for item in items if family in item["name"].casefold() and variant and
                        (variant.group(1) in item["name"].casefold() or
                         variant.group(1) == "vegetable" and "veg" in item["name"].casefold())), None)
        if product:
            cart.pending_question = ""
            if cart.pending_quantity:
                quantity = cart.pending_quantity
                cart.pending_quantity = 0
                cart.add(product, quantity)
                return f"Huss, {quantity}x {product['name']} cart ma add bhayo.\n{cart.summary(items, repository)}", None
            cart.last_item = product["name"]
            cart.pending_question = "momo_quantity"
            return f"Huss, {product['name']}. Kati plate?", None
    if cart.pending_question == "momo_quantity":
        quantity = extract_quantity(normalized)
        if not _quantity_tokens(normalized) or not 1 <= quantity <= 99:
            return "Kati plate chahinchha? 1 dekhi 99 samma quantity pathaunu na.", None
        product = next((item for item in items if item["name"] == cart.last_item), None)
        cart.pending_question = ""
        if product:
            cart.add(product, quantity)
            return f"Huss, {quantity}x {product['name']} cart ma add bhayo.\n{cart.summary(items, repository)}", None

    if re.search(r"\b(actually|instead|rather|except|excluding|bahek|order all|everything|undo|replace|only|paila ko order|arko item)\b|बाहेक|अर्को", normalized):
        return None, None

    if _matches(r"\b(pickup|takeaway|take away)\b", normalized):
        changed = cart.delivery != "Pickup" or not cart.fulfillment_confirmed
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = ""
        cart.address_candidate = ""
        cart.address_validated = False
        if cart.state in {"collecting_customer_details", "awaiting_customer_confirmation"}:
            cart.state = "collecting_customer_details"
            if changed:
                cart.pending_question = ""
            return _next_checkout_question(cart, repository), None
        return "Pickup set gare. Aru kehi add garne ki order checkout garne?", None
    if _matches(r"\b(delivery|deliver|ghar samma|lyau)\b", normalized):
        changed_from_pickup = cart.delivery != "Delivery"
        cart.delivery = "Delivery"
        cart.fulfillment_confirmed = True
        if changed_from_pickup:
            cart.address = ""
            cart.address_candidate = ""
            cart.address_validated = False
        if cart.state in {"collecting_customer_details", "awaiting_customer_confirmation"}:
            cart.state = "collecting_customer_details"
            return _next_checkout_question(cart, repository), None
        return "Delivery set gare. Dharan ko delivery address checkout bela magchhu.", None

    instructions_match = re.search(r"(?:special instructions?|khas)\s*[:=-]?\s*(.+)", stripped, re.I)
    if instructions_match:
        cart.special_instructions = instructions_match.group(1).strip()
        return "Special instructions save gare.", None

    name_match = re.search(r"(?:mero नाम|my name is|name is|naam)\s*(?:ho)?\s*[:=-]?\s*(.+)", stripped, re.I)
    if name_match:
        cart.customer_name = name_match.group(1).strip()
        if cart.state == "collecting_customer_details":
            return _next_checkout_question(cart, repository), None
        return f"Thik cha, {cart.customer_name} नाम save gare.", None

    phone = re.search(r"(?<!\d)(?:\+?977[- ]?)?\d[\d -]{6,13}\d(?!\d)", stripped)
    if phone and not _product_mentions(stripped, items):
        digits = re.sub(r"\D", "", phone.group(0))
        normalized_phone = _normalize_customer_phone(digits)
        if normalized_phone:
            cart.customer_phone = normalized_phone
            cart.contact_confirmed = False
            if cart.state == "collecting_customer_details":
                return _next_checkout_question(cart, repository), None

    mentions = _product_mentions(stripped, items)
    if re.search(r"general note|order note", stripped, re.I):
        note_match = re.search(r"(?:general note|order note)\s*[:=-]?\s*(.+)", stripped, re.I)
        if note_match:
            _append_general_note(cart, note_match.group(1))
            return "General order note save gare.", None
    custom_target = _customization_target(cart)
    custom = _ensure_item_customization(cart, custom_target) if custom_target else None

    if re.search(r"\b(extra|thap|more)\b", normalized) and re.search(r"sauce|cheese|chutney|ingredient|extra", stripped, re.I):
        known = repository.list_customizations(include_unavailable=False) if hasattr(repository, "list_customizations") else []
        option = next((entry for entry in known if re.search(rf"(?<!\w){re.escape(entry['name'])}(?!\w)", stripped, re.I)), None)
        if not option:
            for common_name in ("extra sauce", "extra cheese", "extra chutney"):
                if re.search(common_name, stripped, re.I):
                    option = next((entry for entry in known if common_name.split("extra ", 1)[1] in entry["name"].casefold()), None)
        if option and option.get("price") is not None and custom:
            custom["selected_extras"] = list(dict.fromkeys([*custom["selected_extras"], option["name"]]))
            return f"Huss hajur, {option['name']} add gare hai.", None
        _append_general_note(cart, stripped)
        return "Huss hajur, yo request order note ma save gare. Shopkeeper le fulfill garna milchha ki confirm garnuhunchha; extra charge add gareko chaina.", None

    if re.search(r"\b(no|without|nahalnu|nahalne|remove|hata)\b", normalized) and custom:
        remove_match = re.search(r"(?:no|without|nahalnu|nahalne|remove|hata)\s+([a-zA-Z\u0900-\u097f ]+)", stripped, re.I)
        if remove_match:
            removed = re.split(r"\b(hai|haina|pani|please)\b", remove_match.group(1), maxsplit=1, flags=re.I)[0].strip()
            if removed:
                custom["removed_ingredients"] = list(dict.fromkeys([*custom["removed_ingredients"], removed]))
                return f"Huss, {removed} nahalne bhanera note gare.", None
    if re.search(r"([a-zA-Z\u0900-\u097f]+)\s+(nahalnu|nahalne|hataideu|hata)\b", stripped, re.I) and custom and not mentions:
        remove_before = re.search(r"([a-zA-Z\u0900-\u097f]+)\s+(nahalnu|nahalne|hataideu|hata)\b", stripped, re.I)
        removed = remove_before.group(1).strip()
        if removed:
            custom["removed_ingredients"] = list(dict.fromkeys([*custom["removed_ingredients"], removed]))
            return f"Huss, {removed} nahalne bhanera note gare.", None

    if re.search(r"less spicy|mild|kam piro|piro kam|piro nahal|not spicy|ali spicy|extra spicy|piro|spicy|tikha", stripped, re.I):
        less_spicy = bool(re.search(r"less spicy|mild|kam piro|piro kam|piro nahal|not spicy", stripped, re.I))
        preference = "Less spicy" if less_spicy else "Extra spicy"
        if custom:
            custom["preparation_preferences"] = list(dict.fromkeys([*custom["preparation_preferences"], preference]))
        else:
            _append_general_note(cart, stripped)
        return f"Huss hajur, {preference.lower()} request save gare. Shopkeeper le fulfill garna milchha ki confirm garnuhunchha.", None

    if re.search(r"separate|alag|alagai|pack.*separate", stripped, re.I) and custom:
        custom["packaging_preferences"] = list(dict.fromkeys([*custom["packaging_preferences"], "Pack separately"]))
        return "Huss, separate rakhne bhanera note gare.", None

    if re.search(r"separate|alag|alagai|pack.*separate", stripped, re.I):
        _append_general_note(cart, stripped)
        return "Huss hajur, separate packaging request order note ma save gare. Shopkeeper le fulfill garna milchha ki confirm garnuhunchha.", None

    if not mentions and re.search(r"(please|pls|kindly|haldinus|haldinu|rakhnu|rakhidinu|garidinu|garera)", normalized, re.I):
        _append_general_note(cart, stripped)
        return "Huss hajur, request order note ma save gare. Shopkeeper le fulfill garna milchha ki confirm garnuhunchha.", None

    if re.search(r"general note|order note", stripped, re.I):
        note_match = re.search(r"(?:general note|order note)\s*[:=-]?\s*(.+)", stripped, re.I)
        if note_match:
            _append_general_note(cart, note_match.group(1))
            return "General order note save gare.", None

    instructions_match = re.search(r"(?:special instructions?|khas)\s*[:=-]?\s*(.+)", stripped, re.I)
    if instructions_match:
        cart.special_instructions = instructions_match.group(1).strip()
        return "Special instructions save gare.", None
    if cart.pending_question == "momo_quantity":
        quantity = extract_quantity(normalized)
        if not _quantity_tokens(normalized) or not 1 <= quantity <= 99:
            return "Kati plate chahinchha? 1 dekhi 99 samma quantity pathaunu na.", None
        product = next((item for item in items if item["name"] == cart.last_item), None)
        cart.pending_question = ""
        if product:
            cart.add(product, quantity)
            return f"Huss, {quantity}x {product['name']} cart ma add bhayo.\n{cart.summary(items, repository)}", None

    momo_variant_question = re.search(r"\b(pork|buff|chicken|veg|vegetable|jhol)\s+momos?\b|\bmomos?\s+(pork|buff|chicken|veg|vegetable|jhol)\b", normalized)
    if momo_variant_question:
        variant = next(group for group in momo_variant_question.groups() if group)
        variant = "veg" if variant == "vegetable" else variant
        matching = [item for item in items if "momo" in item["name"].casefold() and variant in item["name"].casefold()]
        if matching and QUESTION_PATTERN.search(stripped):
            product = matching[0]
            return f"Ho, {product['name']} available cha. NPR {product['price']} ho. Order garnu huncha?", None
        if not matching:
            alternatives = [item["name"] for item in items if "momo" in item["name"].casefold()]
            if alternatives:
                return f"Maaf garnuhola, {variant.title()} Momo ahile available chaina. Available momo: {', '.join(alternatives)}.", None
            return f"Maaf garnuhola, {variant.title()} Momo menu ma chaina.\n{menu_text(repository)}", None

    if re.search(r"\b(extra sauce|extra cheese|less spicy|more spicy|separate packaging|separate pack)\b", normalized):
        _append_general_note(cart, stripped)
        return "Huss hajur, yo request order note ma save gare. Shopkeeper le fulfill garna milchha ki confirm garnuhunchha; extra charge add gareko chaina.", None

    generic_family = None
    generic_match = None
    for family, pattern in (("momo", r"(?<!\w)momo(?:s)?(?!\w)"), ("chowmein", r"(?<!\w)chow\s*mein|chowmin(?!\w)")):
        match = re.search(pattern, normalized)
        if match and not any(match.start() >= start and match.end() <= end for start, end, _ in mentions):
            generic_family, generic_match = family, match
            break
    if generic_family:
        family_items = [item for item in items if generic_family in item["name"].casefold()]
        in_cart = [item for item in family_items if item["name"] in cart.items]
        if len(in_cart) == 1:
            mentions.append((generic_match.start(), generic_match.end(), in_cart[0]))
            mentions.sort(key=lambda hit: hit[0])
        elif family_items:
            quantity_region_start = max((end for _start, end, _item in mentions if end <= generic_match.start()), default=0)
            quantity = extract_quantity(normalized[quantity_region_start:generic_match.start()])
            if not _quantity_tokens(normalized[quantity_region_start:generic_match.start()]):
                next_start = min((start for start, _end, _item in mentions if start > generic_match.end()), default=len(normalized))
                quantity = extract_quantity(normalized[generic_match.end():next_start]) if _quantity_tokens(normalized[generic_match.end():next_start]) else 0
            if mentions and not QUESTION_PATTERN.search(stripped):
                known_quantities = _quantities_for_mentions(stripped, mentions)
                if all(1 <= value <= 99 for value in known_quantities):
                    for (_start, _end, product), value in zip(mentions, known_quantities):
                        if _matches(r"\b(remove|delete|minus|hata|hataideu|nikal)\b|हटाउ", normalized):
                            cart.remove(product)
                        elif _matches(r"\b(set|change|quantity|qty|parivartan|banaideu|make it|to)\b", normalized) and product["name"] in cart.items:
                            cart.set_quantity(product, value)
                        else:
                            cart.add(product, value)
            cart.pending_question = f"{generic_family}_variant"
            cart.pending_quantity = quantity if 1 <= quantity <= 99 else 0
            choices = ", ".join(item["name"] for item in family_items)
            prefix = f"Cart update bhayo:\n{cart.summary(items, repository)}\n" if mentions else ""
            return f"{prefix}Kun {generic_family} chahiyeko ho: {choices}?", None
    if mentions and QUESTION_PATTERN.search(stripped):
        unique_products = list({hit[2]["name"]: hit[2] for hit in mentions}.values())
        available = "\n".join(f"{product['name']}: NPR {product['price']}" for product in unique_products)
        if len(unique_products) > 1:
            return f"Yi items available chan:\n{available}\nKun chahiyeko ho?", None
        product = unique_products[0]
        return f"Ho, {product['name']} available cha. NPR {product['price']} ho. Order garnu huncha?", None

    if mentions:
        quantity_details = _quantity_details_for_mentions(stripped, mentions)
        quantities = [quantity for quantity, _explicit in quantity_details]
        set_quantity = _matches(r"\b(set|change|quantity|qty|parivartan|banaideu|make it|to)\b", normalized)
        removing = _matches(r"\b(remove|delete|minus|hata|hataideu|nikal)\b|हटाउ", normalized)
        missing_quantity = not removing and any(not explicit for _quantity, explicit in quantity_details)
        if missing_quantity:
            action = "set_quantity" if set_quantity else "add"
            cart.pending_items = [
                {"name": product["name"], "quantity": quantity if explicit else None, "action": action}
                for (_start, _end, product), (quantity, explicit) in zip(mentions, quantity_details)
            ]
            cart.pending_question = "item_quantity"
            cart.state = "adding_items"
            first_missing = next(entry for entry in cart.pending_items if entry["quantity"] is None)
            return f"{first_missing['name']} ko quantity kati chahinchha hajur?", None
        if any(quantity <= 0 or quantity > 99 for quantity in quantities):
            return "Quantity 1 dekhi 99 samma hunuparcha. Kati ota chahinchha?", None
        if removing:
            removed = []
            for _start, _end, product in mentions:
                cart.remove(product)
                removed.append(product["name"])
            return f"{', '.join(removed)} cart bata hataiyo.\n{cart.summary(items, repository)}", None
        changed = []
        for (_start, _end, product), quantity in zip(mentions, quantities):
            if set_quantity and product["name"] in cart.items:
                cart.set_quantity(product, quantity)
                changed.append(f"{quantity}x {product['name']}")
            else:
                cart.add(product, quantity)
                changed.append(f"{quantity}x {product['name']}")
        if len(changed) == 1:
            return f"Huss, {changed[0]} cart ma add/update bhayo.\n{cart.summary(items, repository)}", None
        return "Huss, cart update bhayo:\n" + "\n".join(changed) + f"\nTOTAL: NPR {cart.total(items, repository)}", None

    if _matches(r"\b(another|one more|arko|ajhai euta|add gara|add gar)\b", normalized) and cart.last_item:
        product = next((item for item in items if item["name"] == cart.last_item), None)
        if product:
            cart.add(product, 1)
            return f"Huss, 1x {product['name']} थपियो.\n{cart.summary(items, repository)}", None

    if CHECKOUT_PATTERN.search(normalized) or _matches(r"\b(confirm|checkout|complete order)\b", normalized):
        if not cart.items:
            return "Your cart is empty. Ke order garnu huncha?", None
        if cart.state not in {"collecting_customer_details", "awaiting_customer_confirmation"}:
            cart.delivery = "Not specified"
            cart.fulfillment_confirmed = False
            cart.address = ""
            cart.address_candidate = ""
            cart.address_validated = False
            cart.contact_confirmed = False
        return _next_checkout_question(cart, repository), None

    if _matches(r"\b(confirm|pakkai|yes|haan|ho)\b", normalized) and cart.items and cart.state != "awaiting_customer_confirmation":
        return _next_checkout_question(cart, repository), None

    if not classify_items:
        return None, None

    classified = classify_customer_intent(stripped, repository)
    if classified["intent"] == "UNAVAILABLE_ITEM":
        alternatives = ", ".join(item["name"] for item in items)
        return f"Maaf garnuhola, {classified['product']} menu ma available chaina. Available items: {alternatives}.", None
    return None, None


def format_owner_notification(order: dict) -> str:
    item_lines = []
    for item in order["items"]:
        item_lines.append(f"{item['quantity']}x {item['name']} – NPR {item['line_total']} (NPR {item['unit_price']} each)")
        for extra in item.get("selected_extras", []):
            item_lines.append(f"  Extra: {extra}")
        for removed in item.get("removed_ingredients", []):
            item_lines.append(f"  No: {removed}")
        for pref in item.get("preparation_preferences", []):
            item_lines.append(f"  Preparation: {pref}")
        for pref in item.get("packaging_preferences", []):
            item_lines.append(f"  Packaging: {pref}")
        if item.get("special_instructions"):
            item_lines.append(f"  Instructions: {item['special_instructions']}")
    return "\n".join([
        "NEW ORDER – ISHMARTSHOP", "", f"Order ID: {order['order_id']}", "",
        f"Customer: {order.get('customer_name') or 'Not provided'}",
        f"WhatsApp: {order.get('customer_phone') or order.get('customer_chat_id', '')}", "",
        "Items:", *item_lines, "", f"TOTAL: NPR {order['total']}", "",
        f"Delivery/Pickup: {order.get('fulfillment', order.get('delivery', 'Not specified'))}",
        f"Address: {order.get('address') or 'Not applicable'}",
        f"Special instructions: {order.get('special_instructions') or 'None'}",
        f"General note: {order.get('general_note') or 'None'}",
        "",
        "Reply 1 to accept, 2 to reject (or: accept <id> / reject <id> reason).",
    ])


def _resolve_plan_product(label, products):
    candidate = re.sub(r"[^\w\u0900-\u097f]+", " ", str(label or "").casefold()).strip()
    if not candidate:
        return None, []
    exact = []
    scored = []
    for product in products:
        names = [product["name"], *product.get("aliases", [])]
        normalized_names = [re.sub(r"[^\w\u0900-\u097f]+", " ", str(name).casefold()).strip() for name in names]
        if candidate in normalized_names:
            exact.append(product)
            continue
        score = max((SequenceMatcher(None, candidate, name).ratio() for name in normalized_names), default=0)
        scored.append((score, product))
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, exact
    scored.sort(key=lambda result: result[0], reverse=True)
    if scored and scored[0][0] >= 0.82:
        if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.06:
            return None, [item for score, item in scored[:3] if scored[0][0] - score < 0.06]
        return scored[0][1], []
    return None, [item for score, item in scored[:3] if score >= 0.5]


def apply_conversation_plan(cart, plan, database=None):
    """Validate model-proposed actions against live commerce data before changing a cart."""
    repository = database or db
    products = current_products(repository)
    catalog = [product for product in repository.list_products(include_archived=False) if not product.get("archived")]
    if not isinstance(plan, dict):
        return "Ali clear bhayena hajur. Menu bata item ko naam ra quantity pathaunu hola.", None

    intent = str(plan.get("intent", "unknown")).strip().casefold()
    operations = plan.get("operations", [])
    if not isinstance(operations, list):
        operations = []
    if not operations and isinstance(plan.get("items"), list):
        legacy_action = {"add": "add", "set_quantity": "set_quantity", "remove": "remove"}.get(intent, "")
        operations = [
            {"action": legacy_action, "product": entry.get("product", ""), "quantity": entry.get("quantity")}
            for entry in plan["items"] if isinstance(entry, dict)
        ]

    if intent in {"menu", "menu_request"}:
        return menu_text(repository), None
    if intent in {"cart", "show_cart"}:
        return cart.summary(products, repository), None
    if intent in {"total", "price_total"}:
        return (f"Tapai ko current total NPR {cart.total(products, repository)} ho." if cart.items else "Your cart is empty."), None
    if intent in {"checkout", "place_order"}:
        return process_customer_message(cart, "checkout", repository)
    if intent in {"order_status", "repeat_order"}:
        orders = repository.list_customer_orders(cart.customer_chat_id) if cart.customer_chat_id and hasattr(repository, "list_customer_orders") else []
        if not orders:
            return "Yo WhatsApp bata purano order bhetiyena hajur. Current menu bata order suru garna saknuhunchha.", None
        latest = orders[0]
        if intent == "order_status":
            return f"Tapai ko latest order {latest['order_id']} ko status: {latest['status']}.", None
        if cart.items:
            return "Pahila current cart confirm garne wa clear garne? Purano order aile replace gareko chaina.", None
        restored = {}
        restored_customizations = {}
        for entry in latest.get("items", []):
            name = entry.get("name") or entry.get("product_name")
            product = next((item for item in products if item["name"] == name), None)
            if product:
                restored[name] = min(99, max(1, int(entry.get("quantity", 1))))
                restored_customizations[name] = {
                    "selected_extras": list(entry.get("selected_extras", [])),
                    "removed_ingredients": list(entry.get("removed_ingredients", [])),
                    "preparation_preferences": list(entry.get("preparation_preferences", [])),
                    "packaging_preferences": list(entry.get("packaging_preferences", [])),
                    "special_instructions": str(entry.get("special_instructions", "")),
                }
        if not restored:
            return "Purano order ka item aile available chainan. Current menu herera naya order banauna saknuhunchha.", None
        cart._snapshot()
        cart.items = restored
        cart.item_customizations = restored_customizations
        cart.general_note = str(latest.get("general_note", ""))
        cart.special_instructions = str(latest.get("special_instructions", ""))
        cart.last_item = next(reversed(restored))
        cart.state = "adding_items"
        cart.pending_question = ""
        cart.awaiting_confirmation = False
        cart.excluded_products = []
        return "Purano order ko available items cart ma haleko chhu. Check garnuhos:\n" + cart.summary(products, repository), None
    if intent in {"clear", "clear_cart"}:
        cart.clear("browsing")
        return "Cart empty gare. Aru kehi chahinchha hajur?", None
    if intent == "undo" or any(isinstance(op, dict) and op.get("action") == "undo" for op in operations):
        if not cart.undo():
            return "Undo garna agadi ko cart change bhetiyena hajur.", None
        return "Agadi ko cart change undo gare:\n" + cart.summary(products, repository), None

    allowed = {"add", "set_quantity", "remove", "exclude", "replace", "order_all", "note", "customize", "add_extra", "availability"}
    validated = []
    unresolved = []
    has_unresolved = False
    unavailable = []
    for operation in operations:
        if not isinstance(operation, dict):
            return "Request bujhina hajur. Ferि ekchoti bhannuhola.", None
        action = str(operation.get("action", "")).casefold()
        if action not in allowed:
            return str(plan.get("clarification") or plan.get("reply") or "Ke change garnu parne ho, ali clear bhannuhola?"), None
        if action in {"note", "clear"}:
            validated.append((action, operation, None, None))
            continue
        if action == "order_all":
            try:
                quantity = int(operation.get("quantity") or 1)
            except (TypeError, ValueError):
                return "Quantity kati ho bhanera bujhina hajur. 1 dekhi 99 samma bhannuhola.", None
            if not 1 <= quantity <= 99:
                return "Quantity 1 dekhi 99 samma hunuparcha.", None
            validated.append((action, operation, None, quantity))
            continue
        if action == "customize":
            label = str(operation.get("product", "")).strip()
            if not label:
                validated.append((action, operation, None, None))
                continue
            product, alternatives = _resolve_plan_product(label, products)
            if not product:
                has_unresolved = True
                unresolved.extend(alternatives)
                continue
            validated.append((action, operation, product, None))
            continue
        if action == "availability":
            product, alternatives = _resolve_plan_product(operation.get("product", ""), catalog)
            if not product:
                has_unresolved = True
                unresolved.extend(alternatives)
                continue
            validated.append((action, operation, product, None))
            continue
        if action == "add_extra":
            validated.append((action, operation, None, None))
            continue

        product, alternatives = _resolve_plan_product(operation.get("product", ""), products)
        if not product and not operation.get("product") and cart.last_item in cart.items and action in {"set_quantity", "remove"}:
            product = next((item for item in products if item["name"] == cart.last_item), None)
        if not product:
            catalog_match, _ = _resolve_plan_product(operation.get("product", ""), catalog)
            if catalog_match and not catalog_match.get("available", True):
                unavailable.append(catalog_match)
                continue
            has_unresolved = True
            unresolved.extend(alternatives)
            continue
        quantity = operation.get("quantity")
        if action == "replace":
            target, target_alternatives = _resolve_plan_product(operation.get("target", ""), products)
            if not target:
                has_unresolved = True
                unresolved.extend(target_alternatives)
                continue
            if quantity is None:
                quantity = cart.items.get(target["name"], 1)
        if action in {"add", "set_quantity", "replace", "order_all"}:
            if quantity is None:
                validated.append((action, operation, product, None))
                continue
            try:
                quantity = int(quantity)
            except (TypeError, ValueError):
                return "Quantity kati ho bhanera bujhina hajur. 1 dekhi 99 samma bhannuhola.", None
            if not 1 <= quantity <= 99:
                return "Quantity 1 dekhi 99 samma hunuparcha.", None
        validated.append((action, operation, product, quantity))

    if unavailable:
        names = ", ".join(dict.fromkeys(item["name"] for item in unavailable))
        alternatives = ", ".join(item["name"] for item in products[:5])
        return f"Maaf garnuhola, {names} ahile available chaina. Available items: {alternatives}.", None
    if has_unresolved:
        choices = ", ".join(dict.fromkeys(item["name"] for item in unresolved))
        if choices:
            return f"Kun menu item bhannubhayeko? {choices} madhye kun ho hajur?", None
        return "Yo menu item bhetiyena hajur. Menu bata exact item choose garnuhola.", None

    availability_ops = [row for row in validated if row[0] == "availability"]
    if availability_ops:
        if len(validated) != len(availability_ops):
            return "Availability ko question ra cart change eutai message ma aayo. Kun item pahila herne?", None
        answers = []
        for _action, _operation, product, _quantity in availability_ops:
            if product.get("available", True):
                answers.append(f"Ho, {product['name']} available cha. NPR {product['price']} ho.")
            else:
                answers.append(f"Maaf garnuhola, {product['name']} ahile available chaina.")
        return " ".join(answers), None

    missing = [
        {"name": product["name"], "quantity": None, "action": action}
        for action, _operation, product, quantity in validated
        if action in {"add", "set_quantity", "replace"} and quantity is None and product
    ]
    if missing:
        for entry, (action, operation, product, quantity) in zip(missing, [row for row in validated if row[0] in {"add", "set_quantity", "replace"} and row[3] is None]):
            entry["action"] = action
            entry["target"] = operation.get("target", "")
        cart.pending_items = missing
        cart.pending_question = "item_quantity"
        cart.state = "adding_items"
        return f"{missing[0]['name']} kati plate chahinchha hajur?", None

    # Stage mutations so an execution-time failure cannot persist a partial plan.
    live_cart = cart
    cart = Cart.from_dict(deepcopy(cart.to_dict()))
    cart._snapshot()
    plan_snapshot = deepcopy(cart.last_change_snapshot)
    for action, operation, product, quantity in validated:
        if action == "note":
            note = str(operation.get("note", "")).strip()
            if note:
                _append_general_note(cart, note)
        elif action == "order_all":
            cart._snapshot()
            quantity = int(operation.get("quantity") or 1)
            if not 1 <= quantity <= 99:
                return "Quantity 1 dekhi 99 samma hunuparcha.", None
            cart.items = {item["name"]: quantity for item in products if item["name"] not in cart.excluded_products}
            cart.item_customizations = {name: data for name, data in cart.item_customizations.items() if name in cart.items}
            cart.state = "adding_items" if cart.items else "browsing"
            cart.awaiting_confirmation = False
        elif action == "exclude":
            if product["name"] not in cart.excluded_products:
                cart.excluded_products.append(product["name"])
            cart.items.pop(product["name"], None)
            cart.item_customizations.pop(product["name"], None)
            cart.last_item = product["name"]
            cart._changed()
        elif action == "replace":
            target, _ = _resolve_plan_product(operation.get("target", ""), products)
            cart.remove(target)
            cart.add(product, quantity)
        elif action == "add":
            cart.add(product, quantity)
        elif action == "set_quantity":
            cart.set_quantity(product, quantity)
        elif action == "remove":
            cart.remove(product)
        elif action in {"customize", "add_extra"}:
            label = str(operation.get("note", operation.get("product", ""))).strip()
            option = next((entry for entry in repository.list_customizations(include_unavailable=False)
                           if label.casefold() == str(entry["name"]).casefold()), None) if hasattr(repository, "list_customizations") else None
            target = product if action == "customize" and product else next((item for item in products if item["name"] == cart.last_item), None)
            if action == "add_extra" and option and option.get("price") is not None and target and target["name"] in cart.items:
                custom = _ensure_item_customization(cart, target["name"])
                custom["selected_extras"] = list(dict.fromkeys([*custom["selected_extras"], option["name"]]))
            elif action == "customize" and target and target["name"] in cart.items:
                custom = _ensure_item_customization(cart, target["name"])
                existing = str(custom.get("special_instructions", "")).strip()
                custom["special_instructions"] = "; ".join(part for part in (existing, label) if part)[:1000]
            else:
                _append_general_note(cart, label or str(plan.get("reply", "")).strip())

    if validated:
        cart.last_change_snapshot = plan_snapshot
        live_cart.__dict__.clear()
        live_cart.__dict__.update(cart.__dict__)
    if validated:
        return "Huss hajur, cart update bhayo:\n" + cart.summary(products, repository), None
    clarification = str(plan.get("clarification", "")).strip()
    if clarification:
        return clarification[:500], None
    reply = str(plan.get("reply", "")).strip()
    if intent in {"greeting", "small_talk", "availability", "question", "reply", "order_status"} and reply:
        return reply[:500], None
    return "Ali clear bhayena hajur. Kun item chahiyo, ke sodhna chahanu bhayo?", None


def normalize_nepal_phone(phone: str) -> str:
    return normalize_phone(phone)


def apply_extracted_intent(cart, intent, database=None):
    """Apply only structured menu choices that Python can validate against live products."""
    repository = database or db
    items = current_products(repository)
    action = str(intent.get("intent", "unknown")).lower()
    if action in {"cart", "total", "checkout"}:
        prompts = {"cart": "mero order ma k k cha", "total": "total kati bho", "checkout": "checkout"}
        return process_customer_message(cart, prompts[action], repository)
    if action not in {"add", "set_quantity", "remove"}:
        return "Ali clear bhayena, kun item ra kati quantity chahiyeko ho?", None
    entries = intent.get("items")
    if not isinstance(entries, list) or not entries:
        return "Kun menu item chahiyeko ho? Menu bata naam pathaunu na.", None
    resolved = []
    for entry in entries:
        if not isinstance(entry, dict):
            return "Item bujhina. Menu ko exact item name pathaunu na.", None
        label = str(entry.get("product", "")).strip().casefold()
        product = next((item for item in items if label == item["name"].casefold() or any(label == str(alias).casefold() for alias in item.get("aliases", []))), None)
        if not product:
            return f"{entry.get('product', 'Yo item')} menu ma bhetiyena. Kun item bhannubhayeko?", None
        if "quantity" not in entry:
            cart.pending_items = [{"name": product["name"], "quantity": None, "action": action}]
            cart.pending_question = "item_quantity"
            cart.state = "adding_items"
            return f"{product['name']} ko quantity kati chahinchha hajur?", None
        try:
            quantity = int(entry.get("quantity", 1))
        except (TypeError, ValueError):
            return "Quantity bujhina. Kati ota chahinchha?", None
        if not 1 <= quantity <= 99:
            return "Quantity 1 dekhi 99 samma hunuparcha.", None
        resolved.append((product, quantity))
    for product, quantity in resolved:
        if action == "remove":
            cart.remove(product)
        elif action == "set_quantity":
            cart.set_quantity(product, quantity)
        else:
            cart.add(product, quantity)
    if action == "remove":
        return cart.summary(items), None
    return "Cart update bhayo:\n" + cart.summary(items), None


def classify_customer_intent(text: str, database=None):
    """Classify a customer message into menu-safe ordering intents."""
    repository = database or db
    normalized = str(text or "").strip().casefold()
    if not normalized:
        return {"intent": "UNCLEAR_ITEM", "product": ""}

    if _matches(r"\b(show|see|send|dekha|dekhau|patha|herna|menu|hamro menu)\b|मेनु", normalized):
        return {"intent": "MENU_REQUEST", "product": ""}

    items = current_products(repository)
    known_mentions = _product_mentions(normalized, items)
    if known_mentions:
        if re.search(r"\b(extra|thap|pineapple|jalapeno|jalapeño|topping|sauce|cheese|chutney|spicy)\b", normalized):
            return {"intent": "CUSTOMIZATION_REQUEST", "product": known_mentions[0][2]["name"]}
        return {"intent": "AVAILABLE_ITEM", "product": known_mentions[0][2]["name"]}

    unclear_markers = (
        r"\b(something|kehi|kek|ek chiz|ek kura|anything|that|yo|tyo|konai|thaha chaina)\b",
        r"(केहि|कुनै|के हो|बुझेन|मालुम|थाहा)",
    )
    if any(re.search(marker, normalized) for marker in unclear_markers):
        return {"intent": "UNCLEAR_ITEM", "product": ""}

    request_context = (
        ORDER_REQUEST_PATTERN.search(normalized)
        or re.search(r"\b(cha|chha|pauxa|paucha|available|chahiyo|chahincha)\b", normalized)
    )
    if not request_context:
        return {"intent": "UNCLEAR_ITEM", "product": ""}

    candidate_patterns = (
        r"\b([a-zA-Z][a-zA-Z0-9 -]{2,35})\s+(?:order|chahiyo|chahincha|dinus|deu|cha|chha)\b",
        r"(?:want|need|gimme|get|order|khannu|khana|chahiyo)\s+(?:[a-zA-Z]+\s+)?([a-zA-Z][a-zA-Z0-9 -]{2,35})",
        r"\b(?:dai|didi|mam|sir|hajur)\b\s+([a-zA-Z][a-zA-Z0-9 -]{2,30})\s+(?:cha|chha)",
    )
    invalid_product_words = {
        "i", "my", "me", "we", "you", "paid", "already", "did", "didn't", "didnt",
        "get", "got", "where", "when", "why", "not", "is", "are", "was", "order",
    }

    def valid_candidate(candidate):
        words = candidate.casefold().split()
        letter_count = sum(character.isalpha() for character in candidate)
        return (
            1 <= len(words) <= 4
            and letter_count >= 3
            and not any(word in invalid_product_words for word in words)
        )

    for pattern in candidate_patterns:
        match = re.search(pattern, normalized, re.I)
        if match:
            candidate = re.sub(r"\b(?:please|pls|dai|didi|sir|mam|hajur|euta|dui|tin|plate|piece|packet)\b", " ", match.group(1), flags=re.I)
            candidate = re.sub(r"\s+", " ", candidate).strip(" -")
            if re.search(r"\b(help|something|anything|advice|idea|story|joke|deciding|earlier|tonight)\b", candidate, re.I):
                return {"intent": "UNCLEAR_ITEM", "product": ""}
            if valid_candidate(candidate):
                return {"intent": "UNAVAILABLE_ITEM", "product": candidate[:50]}
            return {"intent": "UNCLEAR_ITEM", "product": ""}

    words = re.findall(r"[a-zA-Z]+", normalized)
    subject_words = [word for word in words if word.casefold() not in STOP_SUBJECT_WORDS]
    if subject_words:
        candidate = " ".join(subject_words[:4])
        if valid_candidate(candidate):
            return {"intent": "UNAVAILABLE_ITEM", "product": candidate[:50]}

    return {"intent": "UNCLEAR_ITEM", "product": ""}


def classify_support_intent(text: str):
    """Return the highest-priority non-order support intent, if any."""
    normalized = str(text or "").casefold()
    if re.search(
        r"\b(paid|payment|esewa|khalti|fonepay|refund|money|charged|wrong order|cold|late|complaint|problem)\b"
        r"|पैसा|तिरे|भुक्तानी|समस्या|गुनासो|फिर्ता|ढिला|चिसो",
        normalized,
    ):
        return "complaint_payment"
    if re.search(
        r"\b(where is my order|order status|track(?:ing)?|order kata|kahile aaucha|order aayena|mero order aako chaina|"
        r"didn['’]?t get|didnt get|not received|still waiting)\b|"
        r"मेरो अर्डर कहाँ|अर्डर आएन|कहिले आउँछ|अर्डर आएको छैन",
        normalized,
    ):
        return "order_status"
    if re.search(
        r"\b(owner|manager|human|shopkeeper|talk to someone|call me|speak to someone|real person)\b"
        r"|मालिक|सञ्चालक|मान्छेसँग कुरा|फोन गर्नु",
        normalized,
    ):
        return "human_request"
    if re.search(
        r"\b(recommend|recommendation|suggest|popular|best seller|what should i (?:eat|order)|"
        r"i want to eat|what to eat|what do you recommend)\b"
        r"|bhok lagyo|k khane|kei khana|ke khau|kun khane|के खाने|के खाऊँ|भोक लाग्यो",
        normalized,
    ):
        return "recommendation"
    return None
