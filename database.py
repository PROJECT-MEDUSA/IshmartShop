import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from database_migrations import ensure_column, migrate_customizations, migrate_support_requests

ROOT = Path(__file__).resolve().parent


def configured_db_path(environ=None, root=ROOT):
    settings = os.environ if environ is None else environ
    configured_path = str(settings.get("SHOP_DB_PATH", "")).strip()
    return Path(configured_path) if configured_path else Path(root) / "data" / "ishmartshop.sqlite3"


DB_PATH = configured_db_path()
LEGACY_ORDERS = ROOT / "data" / "orders.json"
MENU_FILE = ROOT / "test_menu.json"


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_phone(phone):
    digits = re.sub(r"\D", "", str(phone or ""))
    if digits.startswith("977"):
        return digits
    if len(digits) == 10:
        return "977" + digits
    return digits


class Database:
    def __init__(self, path=DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def connect(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    @contextmanager
    def connection(self):
        connection = self.connect()
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self):
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    description TEXT NOT NULL DEFAULT '',
                    price INTEGER NOT NULL CHECK(price >= 0),
                    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                    aliases TEXT NOT NULL DEFAULT '[]',
                    available INTEGER NOT NULL DEFAULT 1,
                    archived INTEGER NOT NULL DEFAULT 0,
                    is_test_data INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS customers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    phone TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL UNIQUE,
                    customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
                    customer_phone TEXT NOT NULL,
                    customer_name TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    total INTEGER NOT NULL DEFAULT 0,
                    fulfillment TEXT NOT NULL DEFAULT 'Not specified',
                    address TEXT NOT NULL DEFAULT '',
                    special_instructions TEXT NOT NULL DEFAULT '',
                    notification_sent INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    accepted_at TEXT,
                    rejected_at TEXT,
                    prepared_at TEXT,
                    ready_at TEXT,
                    out_for_delivery_at TEXT,
                    delivered_at TEXT,
                    cancelled_at TEXT,
                    rejection_reason TEXT
                );
                CREATE TABLE IF NOT EXISTS order_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
                    product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
                    product_name TEXT NOT NULL,
                    quantity INTEGER NOT NULL CHECK(quantity > 0),
                    unit_price INTEGER NOT NULL CHECK(unit_price >= 0),
                    line_total INTEGER NOT NULL CHECK(line_total >= 0)
                );
                CREATE TABLE IF NOT EXISTS order_status_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
                    old_status TEXT,
                    new_status TEXT NOT NULL,
                    changed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS processed_webhook_events (
                    event_key TEXT PRIMARY KEY,
                    processed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS customer_carts (
                    customer_key TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS customer_profiles (
                    customer_key TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    contact_phone TEXT NOT NULL DEFAULT '',
                    location TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS business_settings (
                    setting_key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    name TEXT PRIMARY KEY,
                    completed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS complaints (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    complaint_id TEXT NOT NULL UNIQUE,
                    customer_chat_id TEXT NOT NULL,
                    customer_phone TEXT NOT NULL DEFAULT '',
                    order_id TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL,
                    original_message TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    summary_source TEXT NOT NULL DEFAULT 'fallback',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    conversation_json TEXT NOT NULL DEFAULT '[]',
                    owner_notification_status TEXT NOT NULL DEFAULT 'pending',
                    owner_notification_attempts INTEGER NOT NULL DEFAULT 0,
                    owner_notification_error TEXT NOT NULL DEFAULT '',
                    resolution_notes TEXT NOT NULL DEFAULT '',
                    resolution_notification_status TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS complaint_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    complaint_id TEXT NOT NULL REFERENCES complaints(complaint_id) ON DELETE CASCADE,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS business_action_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    entity TEXT NOT NULL DEFAULT '',
                    before_json TEXT NOT NULL DEFAULT 'null',
                    after_json TEXT NOT NULL DEFAULT 'null',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_orders_created_at ON orders(created_at);
                CREATE INDEX IF NOT EXISTS idx_orders_status_created ON orders(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders(customer_id);
                CREATE INDEX IF NOT EXISTS idx_orders_phone ON orders(customer_phone);
                CREATE INDEX IF NOT EXISTS idx_order_items_product ON order_items(product_id);
                CREATE INDEX IF NOT EXISTS idx_products_category ON products(category_id, archived, available);
                CREATE INDEX IF NOT EXISTS idx_complaints_status_priority ON complaints(status, priority, created_at);
                CREATE INDEX IF NOT EXISTS idx_complaints_customer ON complaints(customer_phone, created_at);
                CREATE INDEX IF NOT EXISTS idx_complaint_events_complaint ON complaint_events(complaint_id, created_at);
            """)
            ensure_column(db, "complaints", "summary_source", "TEXT NOT NULL DEFAULT 'fallback'")
            db.execute(
                "INSERT OR IGNORE INTO business_settings(setting_key, value_json, updated_at) VALUES (?, ?, ?)",
                ("service_areas", json.dumps(["Dharan"]), utc_now()),
            )
            self._seed_test_menu(db)
            self._migrate_legacy_orders(db)
            migrate_support_requests(db)
            migrate_customizations(db, utc_now)  # Run custom migrations

    def load_customer_cart(self, customer_key):
        with self.connection() as db:
            row = db.execute("SELECT state_json FROM customer_carts WHERE customer_key=?", (str(customer_key),)).fetchone()
            if not row:
                return None
            try:
                return json.loads(row["state_json"])
            except json.JSONDecodeError:
                return None

    def save_customer_cart(self, customer_key, state):
        with self.connection() as db:
            db.execute("""
                INSERT INTO customer_carts(customer_key, state_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(customer_key) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at
            """, (str(customer_key), json.dumps(state, ensure_ascii=False), utc_now()))

    def get_customer_profile(self, customer_key):
        with self.connection() as connection:
            row = connection.execute(
                "SELECT customer_key, name, contact_phone, location, updated_at "
                "FROM customer_profiles WHERE customer_key=?",
                (str(customer_key),),
            ).fetchone()
            return dict(row) if row else None

    def save_customer_profile(self, customer_key, name=None, contact_phone=None, location=None):
        key = str(customer_key or "").strip()
        if not key:
            raise ValueError("Customer identity is required")
        existing = self.get_customer_profile(key) or {"name": "", "contact_phone": "", "location": ""}
        values = {
            "name": existing["name"] if name is None else str(name).strip()[:120],
            "contact_phone": existing["contact_phone"] if contact_phone is None else normalize_phone(contact_phone),
            "location": existing["location"] if location is None else str(location).strip()[:500],
        }
        with self.connection() as connection:
            connection.execute("""
                INSERT INTO customer_profiles(customer_key, name, contact_phone, location, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(customer_key) DO UPDATE SET
                    name=excluded.name,
                    contact_phone=excluded.contact_phone,
                    location=excluded.location,
                    updated_at=excluded.updated_at
            """, (key, values["name"], values["contact_phone"], values["location"], utc_now()))
        return self.get_customer_profile(key)

    def get_business_setting(self, setting_key, default=None):
        with self.connection() as db:
            row = db.execute("SELECT value_json FROM business_settings WHERE setting_key=?", (setting_key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value_json"])
            except json.JSONDecodeError:
                return default

    def set_business_setting(self, setting_key, value):
        with self.connection() as db:
            db.execute("""
                INSERT INTO business_settings(setting_key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(setting_key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
            """, (setting_key, json.dumps(value, ensure_ascii=False), utc_now()))

    def set_shop_status(self, is_open, customer_message="", actor="owner"):
        before = {
            "is_open": bool(self.get_business_setting("shop_open", True)),
            "customer_message": self.get_business_setting("shop_status_message", ""),
        }
        after = {"is_open": bool(is_open), "customer_message": str(customer_message or "").strip()[:300]}
        if before != after:
            now = utc_now()
            with self.connection() as connection:
                for key, value in (("shop_open", after["is_open"]), ("shop_status_message", after["customer_message"])):
                    connection.execute("""
                        INSERT INTO business_settings(setting_key, value_json, updated_at) VALUES (?, ?, ?)
                        ON CONFLICT(setting_key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                    """, (key, json.dumps(value, ensure_ascii=False), now))
                connection.execute(
                    "INSERT INTO business_action_events(actor, action, entity, before_json, after_json, created_at) "
                    "VALUES (?, 'shop_status_changed', 'shop', ?, ?, ?)",
                    (str(actor)[:120], json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False), now),
                )
        return after

    def log_business_action(self, actor, action, entity="", before=None, after=None):
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO business_action_events(actor, action, entity, before_json, after_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (str(actor)[:120], str(action)[:120], str(entity)[:160],
                 json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False), utc_now()),
            )

    def list_business_action_events(self, limit=50):
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT actor, action, entity, before_json, after_json, created_at "
                "FROM business_action_events ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
            events = []
            for row in rows:
                event = dict(row)
                for field in ("before_json", "after_json"):
                    try:
                        event[field.removesuffix("_json")] = json.loads(event.pop(field))
                    except json.JSONDecodeError:
                        event[field.removesuffix("_json")] = None
                events.append(event)
            return events

    def _seed_test_menu(self, db):
        if db.execute("SELECT 1 FROM products LIMIT 1").fetchone():
            return
        if not MENU_FILE.exists():
            return
        with MENU_FILE.open("r", encoding="utf-8") as file:
            menu = json.load(file)
        now = utc_now()
        for item in menu.get("items", []):
            self._insert_product(db, {
                "name": item["name"],
                "description": item.get("description", ""),
                "price": int(item["price"]),
                "category": item.get("category", "Uncategorized"),
                "aliases": item.get("aliases", []),
                "available": item.get("available", True),
                "archived": False,
                "is_test_data": bool(menu.get("test_data", False)),
            }, now)

    def _category_id(self, db, name):
        name = (name or "Uncategorized").strip() or "Uncategorized"
        db.execute("INSERT OR IGNORE INTO categories(name, created_at) VALUES (?, ?)", (name, utc_now()))
        return db.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()[0]

    def _insert_product(self, db, product, now=None):
        now = now or utc_now()
        category_id = self._category_id(db, product.get("category", "Uncategorized"))
        db.execute("""
            INSERT OR IGNORE INTO products
                (name, description, price, category_id, aliases, available, archived, is_test_data, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            product["name"].strip(), product.get("description", ""), int(product["price"]), category_id,
            json.dumps(product.get("aliases", []), ensure_ascii=False), int(bool(product.get("available", True))),
            int(bool(product.get("archived", False))), int(bool(product.get("is_test_data", False))), now, now,
        ))

    def _migrate_legacy_orders(self, db):
        marker = db.execute("SELECT 1 FROM schema_migrations WHERE name='legacy_orders_json' LIMIT 1").fetchone()
        if marker or not LEGACY_ORDERS.exists():
            return
        try:
            legacy = json.loads(LEGACY_ORDERS.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for key, old in legacy.items():
            customer_phone = normalize_phone(old.get("customer_chat_id", "")) or f"legacy-{key}"
            now = old.get("created_at") or utc_now()
            old_status = old.get("status", "pending")
            status = "pending" if old_status in {"confirmed", "pending_customer", "pending_owner"} else old_status
            db.execute("INSERT OR IGNORE INTO customers(phone, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                       (customer_phone, old.get("customer_name", ""), now, now))
            customer_id = db.execute("SELECT id FROM customers WHERE phone = ?", (customer_phone,)).fetchone()[0]
            order_id = old.get("order_id") or str(key)
            inserted = db.execute("""
                INSERT OR IGNORE INTO orders
                    (order_id, customer_id, customer_phone, customer_name, status, total, fulfillment, address,
                     special_instructions, notification_sent, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                order_id, customer_id, customer_phone, old.get("customer_name", ""),
                status, int(old.get("total", 0)), old.get("delivery", "Not specified"),
                old.get("address", ""), old.get("special_instructions", ""), int(bool(old.get("notification_sent"))), now, now,
            ))
            row = db.execute("SELECT id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if row and inserted.rowcount == 1:
                for item in old.get("items", []):
                    db.execute("""
                        INSERT INTO order_items(order_id, product_name, quantity, unit_price, line_total)
                        VALUES (?, ?, ?, ?, ?)
                    """, (row[0], item.get("name", "Unknown"), int(item.get("quantity", 1)),
                          int(item.get("unit_price", 0)), int(item.get("line_total", 0))))
                db.execute("INSERT INTO order_status_history(order_id, old_status, new_status, changed_at) VALUES (?, NULL, ?, ?)", (row[0], status, now))
            db.execute("INSERT OR IGNORE INTO schema_migrations(name, completed_at) VALUES ('legacy_orders_json', ?)", (utc_now(),))

    def list_products(self, include_archived=False):
        query = """
            SELECT p.*, c.name AS category FROM products p
            LEFT JOIN categories c ON c.id = p.category_id
        """
        if not include_archived:
            query += " WHERE p.archived = 0"
        query += " ORDER BY c.name, p.name"
        with self.connection() as db:
            return [self._product_dict(row) for row in db.execute(query)]

    def list_categories(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT id, name FROM categories ORDER BY name COLLATE NOCASE")]

    def save_category(self, payload, category_id=None):
        name = str(payload.get("name", "")).strip()
        if not name or len(name) > 80:
            raise ValueError("Category name must contain 1-80 characters")
        with self.connection() as db:
            if category_id is None:
                cursor = db.execute("INSERT INTO categories(name, created_at) VALUES (?, ?)", (name, utc_now()))
                category_id = cursor.lastrowid
            else:
                cursor = db.execute("UPDATE categories SET name=? WHERE id=?", (name, int(category_id)))
                if cursor.rowcount == 0:
                    raise KeyError("Category not found")
            return dict(db.execute("SELECT id, name FROM categories WHERE id=?", (category_id,)).fetchone())

    def delete_category(self, category_id):
        with self.connection() as db:
            used = db.execute("SELECT 1 FROM products WHERE category_id=? LIMIT 1", (int(category_id),)).fetchone()
            if used:
                raise ValueError("Move or reassign products before deleting this category")
            cursor = db.execute("DELETE FROM categories WHERE id=?", (int(category_id),))
            return cursor.rowcount > 0

    @staticmethod
    def _product_dict(row):
        data = dict(row)
        data["aliases"] = json.loads(data["aliases"] or "[]")
        data["available"] = bool(data["available"])
        data["archived"] = bool(data["archived"])
        data["is_test_data"] = bool(data["is_test_data"])
        return data

    def save_product(self, product, product_id=None):
        name = str(product.get("name", "")).strip()
        if not name:
            raise ValueError("Product name is required")
        price = int(product.get("price", -1))
        if price < 0:
            raise ValueError("Price must be zero or greater")
        now = utc_now()
        with self.connection() as db:
            category_id = self._category_id(db, product.get("category", "Uncategorized"))
            aliases = json.dumps(product.get("aliases", []), ensure_ascii=False)
            if product_id is None:
                cursor = db.execute("""
                    INSERT INTO products(name, description, price, category_id, aliases, available, is_test_data, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                """, (name, product.get("description", ""), price, category_id, aliases,
                      int(bool(product.get("available", True))), now, now))
                product_id = cursor.lastrowid
            else:
                cursor = db.execute("""
                    UPDATE products SET name=?, description=?, price=?, category_id=?, aliases=?, available=?, updated_at=?
                    WHERE id=? AND archived=0
                """, (name, product.get("description", ""), price, category_id, aliases,
                      int(bool(product.get("available", True))), now, product_id))
                if cursor.rowcount == 0:
                    raise KeyError("Product not found")
            row = db.execute("""
                SELECT p.*, c.name AS category FROM products p LEFT JOIN categories c ON c.id=p.category_id WHERE p.id=?
            """, (product_id,)).fetchone()
            return self._product_dict(row)

    def archive_product(self, product_id):
        with self.connection() as db:
            cursor = db.execute("UPDATE products SET archived=1, updated_at=? WHERE id=? AND archived=0", (utc_now(), product_id))
            return cursor.rowcount > 0

    def restore_product(self, product_id):
        with self.connection() as db:
            cursor = db.execute("UPDATE products SET archived=0, updated_at=? WHERE id=? AND archived=1", (utc_now(), product_id))
            return cursor.rowcount > 0

    def delete_product(self, product_id):
        with self.connection() as db:
            cursor = db.execute("DELETE FROM products WHERE id=?", (int(product_id),))
            return cursor.rowcount > 0

    def create_order(self, cart, customer_phone, customer_name=""):
        phone = normalize_phone(customer_phone)
        if not cart.items:
            raise ValueError("Cannot confirm an empty cart")
        name_parts = re.findall(r"[A-Za-z\u0900-\u097f]+", str(customer_name or ""))
        if len(name_parts) < 2 or not cart.customer_name or len(re.findall(r"[A-Za-z\u0900-\u097f]+", cart.customer_name)) < 2:
            raise ValueError("Customer full name is required")
        if (not re.fullmatch(r"977(?:97|98)\d{8}", phone)
            or phone != normalize_phone(cart.customer_phone) or not cart.contact_confirmed):
            raise ValueError("A customer-provided or verified and confirmed contact number is required")
        if not cart.fulfillment_confirmed:
            raise ValueError("Delivery or pickup preference is required")
        if cart.delivery not in {"Delivery", "Pickup"}:
            raise ValueError("Choose delivery or pickup before confirming")
        if cart.delivery == "Delivery":
            if not cart.address.strip() or not cart.address_validated:
                raise ValueError("A specific delivery address is required")
            if not re.search(
                r"\b(?:ward|wada)\s*[0-9०-९]+\b|\b(?:house|ghar)\s*(?:no\.?|number|#)?\s*[0-9०-९]+\b|\b(?:tole|tol|chowk|chok|road|marg|street|galli|near|beside|opposite|landmark)\b|(?:वडा\s*[0-9०-९]+|टोल|चोक|मार्ग|सडक|गल्ली|घर\s*(?:नं|नम्बर))",
                cart.address,
                re.I,
            ):
                raise ValueError("A specific delivery address is required")
            areas = self.get_business_setting("service_areas", ["Dharan"])
            areas = [str(area).strip() for area in areas if str(area).strip()] if isinstance(areas, list) else ["Dharan"]
            if not any(re.search(rf"(?<!\w){re.escape(area)}(?!\w)", cart.address, re.I) for area in areas):
                raise ValueError(f"Delivery is currently available only within {', '.join(areas or ['Dharan'])}")
        now = utc_now()
        confirmation_key = getattr(cart, "confirmation_key", "")
        with self.connection() as db:
            if confirmation_key:
                existing = db.execute("SELECT order_id FROM orders WHERE confirmation_key=?", (confirmation_key,)).fetchone()
                if existing:
                    return self.get_order(existing["order_id"], db=db)
            db.execute("INSERT INTO customers(phone, name, created_at, updated_at) VALUES (?, ?, ?, ?) ON CONFLICT(phone) DO UPDATE SET name=CASE WHEN excluded.name!='' THEN excluded.name ELSE customers.name END, updated_at=excluded.updated_at",
                       (phone, customer_name, now, now))
            customer_id = db.execute("SELECT id FROM customers WHERE phone=?", (phone,)).fetchone()[0]
            item_customizations = getattr(cart, "item_customizations", {})
            configured_extras = {
                row["name"].casefold(): row
                for row in db.execute("SELECT name, price FROM customization_options WHERE available=1 AND price IS NOT NULL")
            }
            valid_item_customizations = {}
            general_notes = [str(getattr(cart, "general_note", "") or "").strip()]
            for item_name, custom in item_customizations.items():
                valid_extras = []
                for extra_name in custom.get("selected_extras", []):
                    extra = configured_extras.get(str(extra_name).strip().casefold())
                    if extra:
                        valid_extras.append(extra["name"])
                    else:
                        general_notes.append(f"Unpriced add-on request (shopkeeper to confirm): {str(extra_name).strip()}")
                valid_item_customizations[item_name] = {**custom, "selected_extras": valid_extras}
            general_note = "; ".join(dict.fromkeys(note for note in general_notes if note))[:1000]
            cursor = db.execute("""
                                INSERT INTO orders(order_id, customer_id, customer_phone, customer_name, customer_chat_id, status, total, fulfillment, address,
                                              special_instructions, general_note, confirmation_key, notification_pending, created_at, updated_at)
                                          VALUES ('PENDING-' || lower(hex(randomblob(8))), ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?, 1, ?, ?)
            """, (customer_id, phone, customer_name, getattr(cart, "customer_chat_id", ""),
                cart.delivery, cart.address if cart.delivery == "Delivery" else "",
                                    getattr(cart, "special_instructions", ""), general_note,
                  confirmation_key or None, now, now))
            order_row_id = cursor.lastrowid
            order_id = f"ISH-{uuid.uuid4().hex[:8].upper()}"
            total = 0
            for name, quantity in cart.items.items():
                product = db.execute("SELECT id, name, price FROM products WHERE name=? COLLATE NOCASE AND archived=0 AND available=1", (name,)).fetchone()
                if not product:
                    raise ValueError(f"Product is unavailable: {name}")
                custom = valid_item_customizations.get(name, {}) if isinstance(valid_item_customizations, dict) else {}
                selected_extras = list(dict.fromkeys(str(x).strip() for x in custom.get("selected_extras", []) if str(x).strip()))
                removed = list(dict.fromkeys(str(x).strip() for x in custom.get("removed_ingredients", []) if str(x).strip()))
                preparation = list(dict.fromkeys(str(x).strip() for x in custom.get("preparation_preferences", []) if str(x).strip()))
                packaging = list(dict.fromkeys(str(x).strip() for x in custom.get("packaging_preferences", []) if str(x).strip()))
                instructions = str(custom.get("special_instructions", "")).strip()[:1000]
                customization_charge = 0
                uncertain = 0
                for extra_name in selected_extras:
                    option = configured_extras.get(extra_name.casefold())
                    customization_charge += int(option["price"]) if option else 0
                line_total = int(product["price"] + customization_charge) * int(quantity)
                total += line_total
                cursor_item = db.execute("""
                    INSERT INTO order_items(order_id, product_id, product_name, quantity, unit_price, line_total,
                        selected_extras_json, removed_ingredients_json, preparation_preferences_json,
                        packaging_preferences_json, special_instructions, customization_charge, customization_uncertain)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (order_row_id, product["id"], product["name"], quantity, product["price"], line_total,
                      json.dumps(selected_extras, ensure_ascii=False), json.dumps(removed, ensure_ascii=False),
                      json.dumps(preparation, ensure_ascii=False), json.dumps(packaging, ensure_ascii=False),
                      instructions, customization_charge, uncertain))
                item_id = cursor_item.lastrowid
                for extra_name in selected_extras:
                    option = db.execute("SELECT name, category, price FROM customization_options WHERE name=? COLLATE NOCASE AND available=1 AND price IS NOT NULL", (extra_name,)).fetchone()
                    if option:
                        charge = int(option["price"] or 0)
                        db.execute("""
                            INSERT INTO order_item_customizations(order_item_id, option_name, category, unit_price, quantity, line_charge, uncertain_pricing)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                        """, (item_id, option["name"], option["category"], option["price"], quantity,
                              charge * quantity, int(option["price"] is None)))
            db.execute("UPDATE orders SET order_id=?, total=?, updated_at=? WHERE id=?", (order_id, total, now, order_row_id))
            db.execute("INSERT INTO order_status_history(order_id, old_status, new_status, changed_at) VALUES (?, NULL, 'pending', ?)", (order_row_id, now))
            return self.get_order(order_id, db=db)

    def get_order(self, order_id, db=None):
        own = db is None
        db = db or self.connect()
        try:
            order = db.execute("""
                SELECT o.*, c.name AS customer_name, c.phone AS customer_phone FROM orders o
                LEFT JOIN customers c ON c.id=o.customer_id WHERE o.order_id=?
            """, (order_id,)).fetchone()
            if not order:
                return None
            data = dict(order)
            data["notification_sent"] = bool(data["notification_sent"])
            data["items"] = []
            item_rows = db.execute("""
                SELECT id, product_name AS name, quantity, unit_price, line_total,
                       selected_extras_json, removed_ingredients_json, preparation_preferences_json,
                       packaging_preferences_json, special_instructions, customization_charge, customization_uncertain
                FROM order_items WHERE order_id=? ORDER BY id
            """, (data["id"],)).fetchall()
            for row in item_rows:
                item = dict(row)
                for json_field in ("selected_extras_json", "removed_ingredients_json", "preparation_preferences_json", "packaging_preferences_json"):
                    try:
                        item[json_field] = json.loads(item[json_field] or "[]")
                    except json.JSONDecodeError:
                        item[json_field] = []
                item["selected_extras"] = item.pop("selected_extras_json")
                item["removed_ingredients"] = item.pop("removed_ingredients_json")
                item["preparation_preferences"] = item.pop("preparation_preferences_json")
                item["packaging_preferences"] = item.pop("packaging_preferences_json")
                data["items"].append(item)
            return data
        finally:
            if own:
                db.close()

    def list_customer_orders(self, chat_id, limit=10):
        value = str(chat_id or "").strip()
        phone = "" if value.endswith("@lid") else normalize_phone(value.split("@", 1)[0])
        with self.connection() as connection:
            if phone:
                rows = connection.execute(
                    "SELECT order_id FROM orders WHERE customer_chat_id=? OR customer_phone=? ORDER BY created_at DESC LIMIT ?",
                    (value, phone, max(1, min(int(limit), 20))),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT order_id FROM orders WHERE customer_chat_id=? ORDER BY created_at DESC LIMIT ?",
                    (value, max(1, min(int(limit), 20))),
                ).fetchall()
        return [order for row in rows if (order := self.get_order(row["order_id"]))]

    def create_support_request(self, chat_id, message, now=None, customer_key=None):
        chat_id = str(chat_id or "").strip()
        customer_key = str(customer_key or chat_id).strip()
        message = str(message or "").strip()[:300]
        if not chat_id or not customer_key or not message:
            raise ValueError("Customer chat and support message are required")
        created_at = now or utc_now()
        cutoff = (datetime.fromisoformat(created_at) - timedelta(minutes=10)).isoformat(timespec="seconds")
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            recent = connection.execute(
                "SELECT notification_status FROM support_requests WHERE customer_key=? AND "
                "((notification_status='sending' AND created_at>=?) OR "
                "(notification_status='sent' AND notified_at>=?)) ORDER BY id DESC LIMIT 1",
                (customer_key, cutoff, cutoff),
            ).fetchone()
            cursor = connection.execute(
                "INSERT INTO support_requests(chat_id, customer_key, message, created_at, notification_status) VALUES (?, ?, ?, ?, ?)",
                (chat_id, customer_key, message, created_at, "rate_limited" if recent else "sending"),
            )
            return {
                "id": cursor.lastrowid,
                "should_notify": recent is None,
                "already_notified": bool(recent and recent["notification_status"] == "sent"),
                "created_at": created_at,
            }

    def finish_support_request(self, request_id, delivered, now=None):
        timestamp = now or utc_now()
        with self.connection() as connection:
            connection.execute(
                "UPDATE support_requests SET notification_status=?, notified_at=? WHERE id=? AND notification_status='sending'",
                ("sent" if delivered else "failed", timestamp if delivered else None, int(request_id)),
            )

    def support_request_count(self, chat_id):
        with self.connection() as connection:
            return connection.execute(
                "SELECT COUNT(*) FROM support_requests WHERE chat_id=?", (str(chat_id),)
            ).fetchone()[0]

    def claim_ai_call(self, customer_key, daily_limit=300, now=None):
        customer_key = str(customer_key or "").strip()
        if not customer_key or int(daily_limit) <= 0:
            return False
        timestamp = now or utc_now()
        instant = datetime.fromisoformat(timestamp)
        hour_cutoff = (instant - timedelta(hours=1)).isoformat(timespec="seconds")
        day_start = instant.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            per_customer = connection.execute(
                "SELECT COUNT(*) FROM ai_call_events WHERE customer_key=? AND created_at>=?",
                (customer_key, hour_cutoff),
            ).fetchone()[0]
            daily_total = connection.execute(
                "SELECT COUNT(*) FROM ai_call_events WHERE created_at>=?",
                (day_start,),
            ).fetchone()[0]
            if per_customer >= 20 or daily_total >= int(daily_limit):
                return False
            connection.execute(
                "INSERT INTO ai_call_events(customer_key, created_at) VALUES (?, ?)",
                (customer_key, timestamp),
            )
            connection.execute("DELETE FROM ai_call_events WHERE created_at<?", ((instant - timedelta(days=2)).isoformat(timespec="seconds"),))
            return True

    def recommended_products(self, limit=4):
        products = [item for item in self.list_products(include_archived=False) if item["available"] and not item["archived"]]
        if not products:
            return []
        with self.connection() as connection:
            rows = connection.execute("""
                SELECT oi.product_name, SUM(oi.quantity) AS quantity
                FROM order_items oi JOIN orders o ON o.id=oi.order_id
                WHERE o.created_at >= datetime('now', '-30 days')
                    AND o.status NOT IN ('rejected', 'cancelled')
                GROUP BY oi.product_name ORDER BY quantity DESC, oi.product_name
            """).fetchall()
        rank = {row["product_name"]: index for index, row in enumerate(rows)}
        products.sort(key=lambda product: (rank.get(product["name"], len(rank)), product["name"].casefold()))
        return products[:max(0, min(int(limit), 4))]

    def create_complaint(self, customer_chat_id, customer_phone, category, original_message,
                         summary, priority="normal", order_id="", conversation=None, summary_source="fallback"):
        allowed_categories = {
            "payment", "missing_order", "delay", "wrong_product", "missing_items",
            "quality", "refund", "cancellation", "delivery", "service", "general",
        }
        category = str(category or "general").casefold()
        priority = str(priority or "normal").casefold()
        if category not in allowed_categories:
            category = "general"
        if priority not in {"normal", "high"}:
            priority = "normal"
        chat_id = str(customer_chat_id or "").strip()
        message = str(original_message or "").strip()[:2000]
        if not chat_id or not message:
            raise ValueError("Customer WhatsApp and original message are required")
        now = utc_now()
        complaint_id = f"CMP-{uuid.uuid4().hex[:8].upper()}"
        with self.connection() as connection:
            connection.execute("""
                INSERT INTO complaints (
                    complaint_id, customer_chat_id, customer_phone, order_id, category,
                    original_message, summary, summary_source, priority, status, conversation_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)
            """, (
                complaint_id, chat_id, normalize_phone(customer_phone), str(order_id or "")[:80],
                category, message, str(summary or message)[:1000],
                "gemini" if summary_source == "gemini" else "fallback", priority,
                json.dumps(conversation or [], ensure_ascii=False), now, now,
            ))
            connection.execute(
                "INSERT INTO complaint_events(complaint_id, actor, action, details, created_at) VALUES (?, ?, 'created', ?, ?)",
                (complaint_id, "customer", category, now),
            )
        return self.get_complaint(complaint_id)

    def get_complaint(self, complaint_id):
        with self.connection() as connection:
            row = connection.execute("SELECT * FROM complaints WHERE complaint_id=?", (str(complaint_id),)).fetchone()
            if not row:
                return None
            data = dict(row)
            try:
                data["conversation"] = json.loads(data.pop("conversation_json") or "[]")
            except json.JSONDecodeError:
                data["conversation"] = []
            data["events"] = [dict(event) for event in connection.execute(
                "SELECT actor, action, details, created_at FROM complaint_events WHERE complaint_id=? ORDER BY id",
                (str(complaint_id),),
            )]
            return data

    def list_complaints(self, status=None, priority=None):
        clauses, params = [], []
        if status:
            clauses.append("status=?")
            params.append(str(status).upper())
        if priority:
            clauses.append("priority=?")
            params.append(str(priority).lower())
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connection() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT complaint_id, customer_phone, order_id, category, summary, summary_source, priority, status, "
                "owner_notification_status, owner_notification_attempts, owner_notification_error, "
                "created_at, updated_at FROM complaints" + where + " ORDER BY "
                "CASE priority WHEN 'high' THEN 0 ELSE 1 END, created_at DESC",
                params,
            )]

    def complaint_summary(self):
        with self.connection() as connection:
            row = connection.execute("""
                SELECT
                    SUM(CASE WHEN status IN ('OPEN', 'OWNER_NOTIFIED', 'IN_PROGRESS') THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN priority='high' AND status IN ('OPEN', 'OWNER_NOTIFIED', 'IN_PROGRESS') THEN 1 ELSE 0 END) AS high_priority,
                    SUM(CASE WHEN status='OPEN' OR owner_notification_status IN ('pending', 'failed') THEN 1 ELSE 0 END) AS pending_owner,
                    SUM(CASE WHEN owner_notification_status IN ('pending', 'failed') OR resolution_notification_status='failed' THEN 1 ELSE 0 END) AS failed_notifications,
                    SUM(CASE WHEN status IN ('RESOLVED', 'CLOSED') THEN 1 ELSE 0 END) AS resolved
                FROM complaints
            """).fetchone()
            return {key: int(row[key] or 0) for key in row.keys()}

    def update_complaint(self, complaint_id, status=None, resolution_notes=None, actor="owner"):
        allowed = {"OPEN", "OWNER_NOTIFIED", "IN_PROGRESS", "RESOLVED", "CLOSED"}
        if status is not None and str(status).upper() not in allowed:
            raise ValueError("Invalid complaint status")
        assignments, params = ["updated_at=?"], [utc_now()]
        if status is not None:
            assignments.append("status=?")
            params.append(str(status).upper())
        if resolution_notes is not None:
            assignments.append("resolution_notes=?")
            params.append(str(resolution_notes).strip()[:2000])
        params.append(str(complaint_id))
        with self.connection() as connection:
            before = connection.execute("SELECT status FROM complaints WHERE complaint_id=?", (str(complaint_id),)).fetchone()
            if not before:
                return None
            changed = connection.execute(
                "UPDATE complaints SET " + ", ".join(assignments) + " WHERE complaint_id=?", params
            ).rowcount
            if changed and (status is not None or resolution_notes is not None):
                action = "status_changed" if status is not None and str(status).upper() != before["status"] else "notes_updated"
                details = str(status).upper() if action == "status_changed" else str(resolution_notes or "")[:500]
                connection.execute(
                    "INSERT INTO complaint_events(complaint_id, actor, action, details, created_at) VALUES (?, ?, ?, ?, ?)",
                    (str(complaint_id), str(actor)[:40], action, details, utc_now()),
                )
        return self.get_complaint(complaint_id) if changed else None

    def claim_complaint_notification(self, complaint_id, kind="owner"):
        if kind not in {"owner", "resolution"}:
            raise ValueError("Invalid complaint notification kind")
        column = "owner_notification_status" if kind == "owner" else "resolution_notification_status"
        with self.connection() as connection:
            cursor = connection.execute(
                f"UPDATE complaints SET {column}='sending', updated_at=?, "
                "owner_notification_attempts=owner_notification_attempts+? "
                f"WHERE complaint_id=? AND ({column} IN ('pending', 'failed', '') OR "
                f"({column}='sending' AND julianday(updated_at) < julianday('now', '-5 minutes'))) ",
                (utc_now(), 1 if kind == "owner" else 0, str(complaint_id)),
            )
            return cursor.rowcount == 1

    def finish_complaint_notification(self, complaint_id, delivered, error="", kind="owner"):
        if kind not in {"owner", "resolution"}:
            raise ValueError("Invalid complaint notification kind")
        column = "owner_notification_status" if kind == "owner" else "resolution_notification_status"
        error_column = "owner_notification_error" if kind == "owner" else None
        if error_column:
            with self.connection() as connection:
                connection.execute(
                    f"UPDATE complaints SET {column}=?, {error_column}=?, updated_at=? WHERE complaint_id=?",
                    ("sent" if delivered else "failed", "" if delivered else str(error)[:500], utc_now(), str(complaint_id)),
                )
                connection.execute(
                    "INSERT INTO complaint_events(complaint_id, actor, action, details, created_at) VALUES (?, 'system', ?, ?, ?)",
                    (str(complaint_id), f"{kind}_notification_" + ("sent" if delivered else "failed"), str(error)[:500], utc_now()),
                )
        else:
            with self.connection() as connection:
                connection.execute(
                    f"UPDATE complaints SET {column}=?, updated_at=? WHERE complaint_id=?",
                    ("sent" if delivered else "failed", utc_now(), str(complaint_id)),
                )
                connection.execute(
                    "INSERT INTO complaint_events(complaint_id, actor, action, details, created_at) VALUES (?, 'system', ?, ?, ?)",
                    (str(complaint_id), f"{kind}_notification_" + ("sent" if delivered else "failed"), str(error)[:500], utc_now()),
                )

    def mark_notification_sent(self, order_id, sent, error=""):
        with self.connection() as db:
            db.execute(
                "UPDATE orders SET notification_sent=?, notification_pending=?, "
                "notification_error=?, updated_at=? WHERE order_id=?",
                (int(bool(sent)), int(not sent), "" if sent else str(error or "WAHA did not confirm delivery")[:500], utc_now(), order_id),
            )

    def claim_new_order_notification(self, order_id):
        with self.connection() as db:
            cursor = db.execute(
                "UPDATE orders SET notification_error='sending', notification_attempts=notification_attempts+1, updated_at=? "
                "WHERE order_id=? AND notification_sent=0 AND (notification_error!='sending' "
                "OR julianday(updated_at)<julianday('now','-5 minutes'))",
                (utc_now(), order_id),
            )
            return cursor.rowcount == 1

    def claim_webhook(self, event_key):
        with self.connection() as db:
            cursor = db.execute("INSERT OR IGNORE INTO processed_webhook_events(event_key, processed_at) VALUES (?, ?)", (str(event_key), utc_now()))
            db.execute("DELETE FROM processed_webhook_events WHERE processed_at < datetime('now', '-7 days')")
            return cursor.rowcount == 1

    def release_webhook(self, event_key):
        with self.connection() as db:
            db.execute("DELETE FROM processed_webhook_events WHERE event_key=?", (str(event_key),))

    def dashboard(self, date_from=None, date_to=None):
        clauses, params = [], []
        if date_from:
            clauses.append("date(created_at) >= date(?)")
            params.append(date_from)
        if date_to:
            clauses.append("date(created_at) <= date(?)")
            params.append(date_to)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connection() as db:
            totals = db.execute(f"""
                SELECT COUNT(*) AS orders,
                    SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status='completed' THEN total ELSE 0 END) AS revenue
                FROM orders{where}
            """, params).fetchone()
            customers = db.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
            revenue_rows = db.execute(f"""
                SELECT date(created_at) AS day, SUM(total) AS amount FROM orders
                {where + (' AND' if where else ' WHERE')} status='completed'
                GROUP BY date(created_at) ORDER BY day
            """, params).fetchall()
            recent_where = where.replace("created_at", "o.created_at") if where else ""
            recent = self._order_rows(db, recent_where, params, limit=8)
            best = db.execute(f"""
                SELECT oi.product_name, SUM(oi.quantity) AS quantity, SUM(oi.line_total) AS revenue
                FROM order_items oi JOIN orders o ON o.id=oi.order_id
                {where + (' AND' if where else ' WHERE')} o.status='completed'
                GROUP BY oi.product_name ORDER BY quantity DESC LIMIT 5
            """, params).fetchall()
            statuses = db.execute(f"SELECT status, COUNT(*) AS count FROM orders{where} GROUP BY status", params).fetchall()
            return {
                "revenue": totals["revenue"] or 0,
                "orders": totals["orders"] or 0,
                "completed": totals["completed"] or 0,
                "pending": totals["pending"] or 0,
                "customers": customers,
                "revenue_by_day": [dict(row) for row in revenue_rows],
                "recent_orders": recent,
                "best_sellers": [dict(row) for row in best],
                "statuses": [dict(row) for row in statuses],
            }

    def _order_rows(self, db, where="", params=(), limit=None, query=None, status=None):
        clauses, values = [], []
        if where:
            clauses.append(where.removeprefix(" WHERE "))
            values.extend(params)
        if query:
            clauses.append("(o.order_id LIKE ? OR c.name LIKE ? OR c.phone LIKE ? OR EXISTS (SELECT 1 FROM order_items oi WHERE oi.order_id=o.id AND oi.product_name LIKE ?))")
            values.extend([f"%{query}%"] * 4)
        if status:
            clauses.append("o.status=?")
            values.append(status)
        condition = " WHERE " + " AND ".join(clauses) if clauses else ""
        sql = f"""
            SELECT o.order_id, o.status, o.total, o.created_at, o.fulfillment,
                   c.name AS customer_name, c.phone AS customer_phone,
                   (SELECT group_concat(quantity || 'x ' || product_name, ', ') FROM order_items WHERE order_id=o.id) AS items_summary
            FROM orders o LEFT JOIN customers c ON c.id=o.customer_id{condition}
            ORDER BY o.created_at DESC
        """
        if limit:
            sql += " LIMIT ?"
            values.append(limit)
        return [dict(row) for row in db.execute(sql, values)]

    def list_orders(self, query=None, status=None, date_from=None, date_to=None):
        clauses, params = [], []
        if date_from:
            clauses.append("date(o.created_at) >= date(?)")
            params.append(date_from)
        if date_to:
            clauses.append("date(o.created_at) <= date(?)")
            params.append(date_to)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connection() as db:
            return self._order_rows(db, where, params, query=query, status=status)

    def update_status(self, order_id, status, rejection_reason="", admin_identity="admin", return_change=False):
        allowed = {"pending", "accepted", "rejected", "preparing", "ready", "out_for_delivery", "delivered", "cancelled", "completed"}
        if status not in allowed:
            raise ValueError("Invalid order status")
        now = utc_now()
        timestamp_columns = {
            "accepted": "accepted_at", "rejected": "rejected_at", "preparing": "prepared_at",
            "ready": "ready_at", "out_for_delivery": "out_for_delivery_at",
            "delivered": "delivered_at", "completed": "delivered_at", "cancelled": "cancelled_at",
        }
        with self.connection() as db:
            row = db.execute("SELECT id, status, customer_phone, customer_name FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if not row:
                return (None, False) if return_change else None
            if row["status"] == status:
                order = self.get_order(order_id, db)
                return (order, False) if return_change else order
            updates = ["status=?, updated_at=?"]
            params = [status, now]
            if status in timestamp_columns:
                updates.append(timestamp_columns[status] + "=?")
                params.append(now)
            if status == "rejected":
                updates.append("rejection_reason=?")
                params.append(str(rejection_reason or "").strip()[:500])
                updates.append("rejected_by=?")
                params.append(str(admin_identity or "admin")[:120])
            if status == "accepted":
                updates.append("accepted_by=?")
                params.append(str(admin_identity or "admin")[:120])
            params.append(row["id"])
            changed = db.execute("UPDATE orders SET " + ", ".join(updates) + " WHERE id=? AND status=?", [*params, row["status"]]).rowcount == 1
            if not changed:
                order = self.get_order(order_id, db)
                return (order, False) if return_change else order
            db.execute("INSERT INTO order_status_history(order_id, old_status, new_status, changed_at) VALUES (?, ?, ?, ?)", (row["id"], row["status"], status, now))
            order = self.get_order(order_id, db)
            return (order, True) if return_change else order

    def claim_order_notification(self, order_id, kind):
        if kind not in {"acceptance", "rejection"}:
            raise ValueError("Invalid order notification kind")
        status_column = f"{kind}_notification_status"
        attempts_column = f"{kind}_notification_attempts"
        with self.connection() as db:
            cursor = db.execute(
                f"UPDATE orders SET {status_column}='sending', {attempts_column}={attempts_column}+1, updated_at=? "
                f"WHERE order_id=? AND {status_column} IN ('', 'failed')",
                (utc_now(), order_id),
            )
            return cursor.rowcount == 1

    def finish_order_notification(self, order_id, kind, delivered, error=""):
        if kind not in {"acceptance", "rejection"}:
            raise ValueError("Invalid order notification kind")
        status_column = f"{kind}_notification_status"
        error_column = f"{kind}_notification_error"
        with self.connection() as db:
            db.execute(
                f"UPDATE orders SET {status_column}=?, {error_column}=?, notification_sent=?, updated_at=? WHERE order_id=?",
                ("sent" if delivered else "failed", "" if delivered else str(error)[:500], int(bool(delivered)), utc_now(), order_id),
            )

    def list_customers(self, query=None):
        params = []
        condition = ""
        if query:
            condition = "WHERE c.name LIKE ? OR c.phone LIKE ?"
            params = [f"%{query}%", f"%{query}%"]
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT c.id, c.name, c.phone, COUNT(o.id) AS total_orders,
                    COALESCE(SUM(CASE WHEN o.status='completed' THEN o.total ELSE 0 END), 0) AS completed_spending,
                    MAX(o.created_at) AS last_order
                FROM customers c LEFT JOIN orders o ON o.customer_id=c.id
                {condition} GROUP BY c.id ORDER BY last_order DESC
            """, params)]

    def customer_detail(self, customer_id):
        with self.connection() as db:
            row = db.execute("SELECT id, name, phone, created_at FROM customers WHERE id=?", (customer_id,)).fetchone()
            if not row:
                return None
            return {"customer": dict(row), "orders": self._order_rows(db, " WHERE c.id=?", [customer_id])}

    def list_customizations(self, include_unavailable=True, product_id=None):
        clauses, params = [], []
        if not include_unavailable:
            clauses.append("co.available=1")
        if product_id:
            clauses.append("co.id IN (SELECT option_id FROM product_customizations WHERE product_id=? )")
            params.append(product_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connection() as db:
            rows = db.execute("SELECT * FROM customization_options co" + where + " ORDER BY category, name", params).fetchall()
            return [dict(row) for row in rows]

    def save_customization(self, payload, option_id=None):
        name = str(payload.get("name", "")).strip()
        category = str(payload.get("category", "extra")).strip().casefold()
        if not name:
            raise ValueError("Customization name is required")
        if category not in {"extra", "removal", "preparation", "spice", "packaging", "instruction"}:
            raise ValueError("Invalid customization category")
        price = payload.get("price")
        if price is not None:
            try:
                price = int(price)
            except (TypeError, ValueError):
                raise ValueError("Customization price must be a whole number or null")
            if price < 0:
                raise ValueError("Customization price must be zero or greater")
        now = utc_now()
        with self.connection() as db:
            if option_id is None:
                cursor = db.execute("""
                    INSERT INTO customization_options(name, category, price, available, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (name, category, price, int(bool(payload.get("available", True))), now, now))
                option_id = cursor.lastrowid
            else:
                cursor = db.execute("""
                    UPDATE customization_options SET name=?, category=?, price=?, available=?, updated_at=? WHERE id=?
                """, (name, category, price, int(bool(payload.get("available", True))), now, option_id))
                if cursor.rowcount == 0:
                    raise KeyError("Customization not found")
            product_ids = payload.get("product_ids")
            if isinstance(product_ids, list):
                db.execute("DELETE FROM product_customizations WHERE option_id=?", (option_id,))
                for product_id in product_ids:
                    db.execute("INSERT OR IGNORE INTO product_customizations(product_id, option_id) VALUES (?, ?)", (int(product_id), option_id))
            row = db.execute("SELECT * FROM customization_options WHERE id=?", (option_id,)).fetchone()
            return dict(row)

    def delete_customization(self, option_id):
        with self.connection() as db:
            cursor = db.execute("DELETE FROM customization_options WHERE id=?", (option_id,))
            return cursor.rowcount > 0


# Shared app repository. SQLite remains the active backend.
db = Database(DB_PATH)
