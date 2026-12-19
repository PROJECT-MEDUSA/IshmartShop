"""Optional SQLite-to-MongoDB migration adapter; the primary runtime uses database.py and SQLite."""

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone

from pymongo.errors import DuplicateKeyError, PyMongoError

from mongodb_connection import get_mongo_database, MongoUnavailableError


ROOT = Path(__file__).resolve().parent


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_phone(phone):
    digits = re.sub(r"\D", "", str(phone or ""))
    if digits.startswith("977"):
        return digits
    if len(digits) == 10:
        return "977" + digits
    return digits


class MongoDatabase:
    def __init__(self, path=None):
        self.path = Path(path or os.getenv("SHOP_DB_PATH", ROOT / "data" / "ishmartshop.sqlite3"))
        self.db = get_mongo_database()
        self.initialize()

    def collection(self, name):
        return self.db[name]

    def initialize(self):
        self._migrate_sqlite()

    def _next_id(self, collection_name):
        doc = self.collection("counters").find_one_and_update(
            {"_id": collection_name}, {"$inc": {"seq": 1}}, upsert=True, return_document=True
        )
        return int(doc["seq"])

    def _migrate_sqlite(self):
        if not self.path.exists():
            return
        if self.collection("migration_state").find_one({"_id": "sqlite_import_v1"}):
            self._migrate_missing_sqlite_orders()
            return

        connection = sqlite3.connect(str(self.path), timeout=15)
        connection.row_factory = sqlite3.Row
        try:
            table_names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}

            if "categories" in table_names:
                for row in connection.execute("SELECT * FROM categories"):
                    data = dict(row)
                    data.pop("_id", None)
                    self.collection("categories").replace_one({"id": data["id"]}, data, upsert=True)

            if "customers" in table_names:
                for row in connection.execute("SELECT * FROM customers"):
                    data = dict(row)
                    self.collection("customers").replace_one({"id": data["id"]}, data, upsert=True)

            if "products" in table_names:
                categories = {r["id"]: r["name"] for r in connection.execute("SELECT id,name FROM categories")}
                for row in connection.execute("SELECT * FROM products"):
                    data = dict(row)
                    data["aliases"] = json.loads(data.get("aliases") or "[]")
                    data["available"] = bool(data.get("available", 1))
                    data["archived"] = bool(data.get("archived", 0))
                    data["is_test_data"] = bool(data.get("is_test_data", 0))
                    data["category"] = categories.get(data.pop("category_id", None), "Uncategorized")
                    self.collection("products").replace_one({"id": data["id"]}, data, upsert=True)

            if "customization_options" in table_names:
                for row in connection.execute("SELECT * FROM customization_options"):
                    data = dict(row)
                    data["available"] = bool(data.get("available", 1))
                    data["is_test_data"] = bool(data.get("is_test_data", 0))
                    self.collection("customization_options").replace_one({"id": data["id"]}, data, upsert=True)

            if "product_customizations" in table_names:
                for row in connection.execute("SELECT * FROM product_customizations"):
                    data = dict(row)
                    self.collection("product_customizations").replace_one(
                        {"product_id": data["product_id"], "option_id": data["option_id"]}, data, upsert=True
                    )

            if "orders" in table_names:
                customers = {r["id"]: dict(r) for r in connection.execute("SELECT * FROM customers")}
                for row in connection.execute("SELECT * FROM orders"):
                    data = dict(row)
                    if not data.get("confirmation_key"):
                        data.pop("confirmation_key", None)
                    customer = customers.get(data.get("customer_id")) or {}
                    data["customer_name"] = customer.get("name") or data.get("customer_name", "")
                    data["customer_phone"] = customer.get("phone") or data.get("customer_phone", "")
                    data["notification_sent"] = bool(data.get("notification_sent", 0))
                    for key in ("selected_extras_json",):
                        data.pop(key, None)
                    self.collection("orders").replace_one({"id": data["id"]}, data, upsert=True)

                if "order_items" in table_names:
                    for row in connection.execute("SELECT * FROM order_items"):
                        data = dict(row)
                        for field in (
                            "selected_extras_json", "removed_ingredients_json",
                            "preparation_preferences_json", "packaging_preferences_json",
                        ):
                            try:
                                data[field] = json.loads(data.get(field) or "[]")
                            except json.JSONDecodeError:
                                data[field] = []
                        data["customization_charge"] = int(data.get("customization_charge") or 0)
                        data["customization_uncertain"] = bool(data.get("customization_uncertain", 0))
                        self.collection("order_items").replace_one({"id": data["id"]}, data, upsert=True)

            if "order_status_history" in table_names:
                for row in connection.execute("SELECT * FROM order_status_history"):
                    data = dict(row)
                    self.collection("order_status_history").replace_one(
                        {"id": data["id"]}, data, upsert=True
                    )

            if "customer_carts" in table_names:
                for row in connection.execute("SELECT * FROM customer_carts"):
                    data = dict(row)
                    try:
                        data["state"] = json.loads(data.pop("state_json") or "{}")
                    except json.JSONDecodeError:
                        data["state"] = {}
                    self.collection("customer_carts").replace_one({"customer_key": data["customer_key"]}, data, upsert=True)

            if "business_settings" in table_names:
                for row in connection.execute("SELECT * FROM business_settings"):
                    data = dict(row)
                    try:
                        data["value"] = json.loads(data.pop("value_json") or "null")
                    except json.JSONDecodeError:
                        data["value"] = None
                    self.collection("business_settings").replace_one({"setting_key": data["setting_key"]}, data, upsert=True)

            if "processed_webhook_events" in table_names:
                for row in connection.execute("SELECT * FROM processed_webhook_events"):
                    data = dict(row)
                    self.collection("processed_webhook_events").replace_one({"event_key": data["event_key"]}, data, upsert=True)

            for name in ("categories", "customers", "products", "orders", "order_items", "order_status_history", "customization_options"):
                docs = self.collection(name).find({}, {"id": 1})
                max_id = max((int(d["id"]) for d in docs if d.get("id") is not None), default=0)
                self.collection("counters").update_one({"_id": name}, {"$max": {"seq": max_id}}, upsert=True)

            self.collection("migration_state").replace_one(
                {"_id": "sqlite_import_v1"},
                {"_id": "sqlite_import_v1", "completed_at": utc_now(), "source": str(self.path)},
                upsert=True,
            )
        finally:
            connection.close()

    def _migrate_missing_sqlite_orders(self):
        connection = sqlite3.connect(str(self.path), timeout=15)
        connection.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "orders" not in tables:
                return
            customers = {}
            if "customers" in tables:
                customers = {row["id"]: dict(row) for row in connection.execute("SELECT * FROM customers")}
            for source_row in connection.execute("SELECT * FROM orders"):
                source = dict(source_row)
                if self.collection("orders").find_one({"order_id": source["order_id"]}):
                    continue
                customer = customers.get(source.get("customer_id"), {})
                phone = str(customer.get("phone") or source.get("customer_phone") or "")
                mongo_customer = self.collection("customers").find_one({"phone": phone}) if phone else None
                if mongo_customer:
                    customer_id = mongo_customer["id"]
                else:
                    customer_id = self._next_id("customers")
                    self.collection("customers").insert_one({
                        "id": customer_id, "phone": phone,
                        "name": customer.get("name") or source.get("customer_name", ""),
                        "created_at": customer.get("created_at") or source.get("created_at") or utc_now(),
                        "updated_at": customer.get("updated_at") or source.get("updated_at") or utc_now(),
                    })

                order_id = self._next_id("orders")
                order = dict(source)
                order.update({
                    "id": order_id, "customer_id": customer_id, "customer_phone": phone,
                    "customer_name": customer.get("name") or source.get("customer_name", ""),
                    "customer_chat_id": source.get("customer_chat_id", "") or "",
                    "notification_sent": bool(source.get("notification_sent", 0)),
                    "created_at": source.get("created_at") or utc_now(),
                    "updated_at": source.get("updated_at") or source.get("created_at") or utc_now(),
                    "accepted_by": source.get("accepted_by", "") or "",
                    "rejected_by": source.get("rejected_by", "") or "",
                })
                order.pop("_id", None)
                if not order.get("confirmation_key"):
                    order.pop("confirmation_key", None)

                items = []
                if "order_items" in tables:
                    for source_item in connection.execute("SELECT * FROM order_items WHERE order_id=?", (source["id"],)):
                        item = dict(source_item)
                        item["id"] = self._next_id("order_items")
                        item["order_id"] = order_id
                        for field in ("selected_extras_json", "removed_ingredients_json", "preparation_preferences_json", "packaging_preferences_json"):
                            try:
                                item[field] = json.loads(item.get(field) or "[]")
                            except (json.JSONDecodeError, TypeError):
                                item[field] = []
                        item["customization_charge"] = int(item.get("customization_charge") or 0)
                        item["customization_uncertain"] = bool(item.get("customization_uncertain", 0))
                        items.append(item)

                history = []
                if "order_status_history" in tables:
                    for source_history in connection.execute("SELECT * FROM order_status_history WHERE order_id=? ORDER BY id", (source["id"],)):
                        entry = dict(source_history)
                        entry["id"] = self._next_id("order_status_history")
                        entry["order_id"] = order_id
                        history.append(entry)
                if not history:
                    history.append({
                        "id": self._next_id("order_status_history"), "order_id": order_id,
                        "old_status": None, "new_status": order.get("status", "pending"),
                        "changed_at": order["created_at"],
                    })

                try:
                    self.collection("orders").insert_one(order)
                    if items:
                        self.collection("order_items").insert_many(items)
                    self.collection("order_status_history").insert_many(history)
                except Exception:
                    self.collection("order_items").delete_many({"order_id": order_id})
                    self.collection("order_status_history").delete_many({"order_id": order_id})
                    self.collection("orders").delete_one({"id": order_id})
                    raise
        finally:
            connection.close()

    def load_customer_cart(self, customer_key):
        row = self.collection("customer_carts").find_one({"customer_key": str(customer_key)})
        return row.get("state") if row else None

    def save_customer_cart(self, customer_key, state):
        self.collection("customer_carts").replace_one(
            {"customer_key": str(customer_key)},
            {"customer_key": str(customer_key), "state": state, "updated_at": utc_now()},
            upsert=True,
        )

    def get_business_setting(self, setting_key, default=None):
        row = self.collection("business_settings").find_one({"setting_key": setting_key})
        return row["value"] if row else default

    def set_business_setting(self, setting_key, value):
        self.collection("business_settings").replace_one(
            {"setting_key": setting_key},
            {"setting_key": setting_key, "value": value, "updated_at": utc_now()},
            upsert=True,
        )

    def list_products(self, include_archived=False):
        query = {} if include_archived else {"archived": False}
        rows = list(self.collection("products").find(query).sort([("category", 1), ("name", 1)]))
        return [self._clean_doc(row) for row in rows]

    def list_categories(self):
        return [self._clean_doc(row) for row in self.collection("categories").find({}).sort("name", 1)]

    def save_category(self, payload, category_id=None):
        name = str(payload.get("name", "")).strip()
        if not name or len(name) > 80:
            raise ValueError("Category name must contain 1-80 characters")
        now = utc_now()
        if category_id is None:
            category_id = self._next_id("categories")
            data = {"id": category_id, "created_at": now}
            old_name = ""
        else:
            data = self.collection("categories").find_one({"id": int(category_id)})
            if not data:
                raise KeyError("Category not found")
            old_name = data.get("name", "")
        data.update({"name": name, "updated_at": now})
        try:
            self.collection("categories").replace_one({"id": int(category_id)}, data, upsert=True)
        except DuplicateKeyError as exc:
            raise ValueError("Category name already exists") from exc
        if old_name and old_name != name:
            self.collection("products").update_many(
                {"category": old_name}, {"$set": {"category": name, "updated_at": now}}
            )
        return self._clean_doc(data)

    def delete_category(self, category_id):
        category = self.collection("categories").find_one({"id": int(category_id)})
        if not category:
            return False
        if self.collection("products").count_documents({"category": category["name"]}):
            raise ValueError("Move or reassign products before deleting this category")
        return self.collection("categories").delete_one({"id": int(category_id)}).deleted_count > 0

    def _clean_doc(self, row):
        data = dict(row)
        data.pop("_id", None)
        data.setdefault("aliases", [])
        data["available"] = bool(data.get("available", True))
        data["archived"] = bool(data.get("archived", False))
        data["is_test_data"] = bool(data.get("is_test_data", False))
        return data

    def save_product(self, product, product_id=None):
        name = str(product.get("name", "")).strip()
        if not name:
            raise ValueError("Product name is required")
        price = int(product.get("price", -1))
        if price < 0:
            raise ValueError("Price must be zero or greater")
        now = utc_now()
        category_name = str(product.get("category", "Uncategorized")).strip() or "Uncategorized"
        category = self.collection("categories").find_one({"name": re.compile("^" + re.escape(category_name) + "$", re.I)})
        if category:
            category_name = category["name"]
        else:
            try:
                category_id = self._next_id("categories")
                self.collection("categories").insert_one({"id": category_id, "name": category_name, "created_at": now, "updated_at": now})
            except DuplicateKeyError:
                category = self.collection("categories").find_one({"name": re.compile("^" + re.escape(category_name) + "$", re.I)})
                if category:
                    category_name = category["name"]
        if product_id is None:
            product_id = self._next_id("products")
            data = {"id": product_id, "created_at": now, "is_test_data": False}
        else:
            current = self.collection("products").find_one({"id": int(product_id), "archived": False})
            if not current:
                raise KeyError("Product not found")
            data = current
        data.update({
            "name": name,
            "description": str(product.get("description", "")),
            "price": price,
            "category": category_name,
            "aliases": list(product.get("aliases", [])),
            "available": bool(product.get("available", True)),
            "archived": bool(data.get("archived", False)),
            "updated_at": now,
        })
        try:
            self.collection("products").replace_one({"id": int(product_id)}, data, upsert=True)
        except DuplicateKeyError as exc:
            raise ValueError("Product name already exists") from exc
        return self._clean_doc(data)

    def archive_product(self, product_id):
        result = self.collection("products").update_one(
            {"id": int(product_id), "archived": False}, {"$set": {"archived": True, "updated_at": utc_now()}}
        )
        return result.matched_count > 0

    def restore_product(self, product_id):
        result = self.collection("products").update_one(
            {"id": int(product_id), "archived": True}, {"$set": {"archived": False, "updated_at": utc_now()}}
        )
        return result.matched_count > 0

    def delete_product(self, product_id):
        product_id = int(product_id)
        self.collection("product_customizations").delete_many({"product_id": product_id})
        return self.collection("products").delete_one({"id": product_id}).deleted_count > 0

    def create_order(self, cart, customer_phone, customer_name=""):
        phone = normalize_phone(customer_phone)
        if not getattr(cart, "items", None):
            raise ValueError("Cannot confirm an empty cart")
        name_parts = re.findall(r"[A-Za-z\u0900-\u097f]+", str(customer_name or ""))
        if len(name_parts) < 2 or not getattr(cart, "customer_name", ""):
            raise ValueError("Customer full name is required")
        if not phone or phone != normalize_phone(getattr(cart, "customer_phone", "")) or not getattr(cart, "contact_confirmed", False):
            raise ValueError("A customer-provided or verified and confirmed contact number is required")
        if not getattr(cart, "fulfillment_confirmed", False):
            raise ValueError("Delivery or pickup preference is required")
        if cart.delivery not in {"Delivery", "Pickup"}:
            raise ValueError("Choose delivery or pickup before confirming")
        if not cart.address.strip() or not getattr(cart, "address_validated", False):
            raise ValueError("A specific customer location or address is required")
        areas = self.get_business_setting("service_areas", ["Dharan"])
        areas = [str(area).strip() for area in areas if str(area).strip()] if isinstance(areas, list) else ["Dharan"]
        if cart.delivery == "Delivery" and not any(re.search(rf"(?<!\w){re.escape(area)}(?!\w)", cart.address, re.I) for area in areas):
            raise ValueError(f"Delivery is currently available only within {', '.join(areas or ['Dharan'])}")

        now = utc_now()
        confirmation_key = getattr(cart, "confirmation_key", "")
        if confirmation_key:
            existing = self.collection("orders").find_one({"confirmation_key": confirmation_key})
            if existing:
                return self.get_order(existing["order_id"])

        customer = self.collection("customers").find_one({"phone": phone})
        if customer:
            customer_id = customer["id"]
            self.collection("customers").update_one({"id": customer_id}, {"$set": {"name": customer_name or customer.get("name", ""), "updated_at": now}})
        else:
            customer_id = self._next_id("customers")
            self.collection("customers").insert_one({"id": customer_id, "phone": phone, "name": customer_name, "created_at": now, "updated_at": now})

        order_id = f"ISH-{uuid.uuid4().hex[:8].upper()}"
        order_row_id = self._next_id("orders")
        total = 0
        items = []
        item_customizations = getattr(cart, "item_customizations", {})
        for name, quantity in cart.items.items():
            product = self.collection("products").find_one({"name": re.compile("^" + re.escape(name) + "$", re.I), "archived": False, "available": True})
            if not product:
                raise ValueError(f"Product is unavailable: {name}")
            custom = item_customizations.get(name, {}) if isinstance(item_customizations, dict) else {}
            selected_extras = list(dict.fromkeys(str(x).strip() for x in custom.get("selected_extras", []) if str(x).strip()))
            removed = list(dict.fromkeys(str(x).strip() for x in custom.get("removed_ingredients", []) if str(x).strip()))
            preparation = list(dict.fromkeys(str(x).strip() for x in custom.get("preparation_preferences", []) if str(x).strip()))
            packaging = list(dict.fromkeys(str(x).strip() for x in custom.get("packaging_preferences", []) if str(x).strip()))
            charge = 0
            uncertain = False
            for extra_name in selected_extras:
                option = self.collection("customization_options").find_one({"name": re.compile("^" + re.escape(extra_name) + "$", re.I), "available": True})
                if not option or option.get("price") is None:
                    uncertain = True
                else:
                    charge += int(option["price"])
            quantity = int(quantity)
            line_total = (int(product["price"]) + charge) * quantity
            total += line_total
            item_row_id = self._next_id("order_items")
            items.append({
                "id": item_row_id, "order_id": order_row_id, "product_id": product["id"],
                "name": product["name"], "product_name": product["name"], "quantity": quantity,
                "unit_price": int(product["price"]), "line_total": line_total,
                "selected_extras_json": selected_extras, "removed_ingredients_json": removed,
                "preparation_preferences_json": preparation, "packaging_preferences_json": packaging,
                "special_instructions": str(custom.get("special_instructions", "")).strip()[:1000],
                "customization_charge": charge, "customization_uncertain": uncertain,
            })

        order = {
            "id": order_row_id, "order_id": order_id, "customer_id": customer_id,
            "customer_phone": phone, "customer_name": customer_name,
            "customer_chat_id": str(getattr(cart, "customer_chat_id", "") or ""), "status": "pending",
            "total": total, "fulfillment": cart.delivery, "address": cart.address,
            "special_instructions": getattr(cart, "special_instructions", ""),
            "general_note": getattr(cart, "general_note", ""),
            "notification_sent": False, "notification_pending": False, "notification_attempts": 0,
            "notification_error": "", "created_at": now, "updated_at": now,
            "accepted_by": "", "rejected_by": "",
            "acceptance_notification_status": "", "acceptance_notification_attempts": 0,
            "acceptance_notification_error": "", "rejection_notification_status": "",
            "rejection_notification_attempts": 0, "rejection_notification_error": "",
        }
        if confirmation_key:
            order["confirmation_key"] = confirmation_key
        try:
            self.collection("orders").insert_one(order)
            try:
                if items:
                    self.collection("order_items").insert_many(items)
                self.collection("order_status_history").insert_one({
                    "id": self._next_id("order_status_history"), "order_id": order_row_id,
                    "old_status": None, "new_status": "pending", "changed_at": now,
                })
            except Exception:
                self.collection("order_items").delete_many({"order_id": order_row_id})
                self.collection("order_status_history").delete_many({"order_id": order_row_id})
                self.collection("orders").delete_one({"id": order_row_id})
                raise
        except DuplicateKeyError:
            if confirmation_key:
                existing = self.collection("orders").find_one({"confirmation_key": confirmation_key})
                if existing:
                    return self.get_order(existing["order_id"])
            raise
        return self.get_order(order_id)

    def get_order(self, order_id, db=None):
        order = self.collection("orders").find_one({"order_id": order_id})
        if not order:
            return None
        data = self._clean_doc(order)
        data["notification_sent"] = bool(data.get("notification_sent", False))
        data["items"] = []
        for row in self.collection("order_items").find({"order_id": data["id"]}).sort("id", 1):
            item = self._clean_doc(row)
            item["name"] = item.get("product_name") or item.get("name")
            item["selected_extras"] = item.pop("selected_extras_json", [])
            item["removed_ingredients"] = item.pop("removed_ingredients_json", [])
            item["preparation_preferences"] = item.pop("preparation_preferences_json", [])
            item["packaging_preferences"] = item.pop("packaging_preferences_json", [])
            data["items"].append(item)
        return data

    def list_customer_orders(self, chat_id, limit=10):
        value = str(chat_id or "").strip()
        phone = normalize_phone(value.split("@", 1)[0])
        rows = self.collection("orders").find({
            "$or": [{"customer_chat_id": value}, {"customer_phone": phone}],
        }).sort("created_at", -1).limit(max(1, min(int(limit), 20)))
        return [order for row in rows if (order := self.get_order(row["order_id"]))]

    def get_status_history(self, order_id):
        order = self.collection("orders").find_one({"order_id": order_id})
        if not order:
            return []
        rows = self.collection("order_status_history").find({"order_id": order["id"]}).sort("id", 1)
        return [{"old_status": r.get("old_status"), "new_status": r.get("new_status"), "changed_at": r.get("changed_at")} for r in rows]

    def mark_notification_sent(self, order_id, sent):
        self.collection("orders").update_one({"order_id": order_id}, {"$set": {"notification_sent": bool(sent), "updated_at": utc_now()}})

    def claim_webhook(self, event_key):
        result = self.collection("processed_webhook_events").update_one(
            {"event_key": str(event_key)}, {"$setOnInsert": {"processed_at": utc_now()}}, upsert=True
        )
        return result.upserted_id is not None

    def release_webhook(self, event_key):
        self.collection("processed_webhook_events").delete_one({"event_key": str(event_key)})

    def dashboard(self, date_from=None, date_to=None):
        query = {}
        if date_from:
            query["created_at"] = {"$gte": date_from}
        if date_to:
            if "created_at" in query:
                query["created_at"]["$lte"] = date_to + "T23:59:59"
            else:
                query["created_at"] = {"$lte": date_to + "T23:59:59"}
        orders = list(self.collection("orders").find(query))
        completed = [o for o in orders if o.get("status") == "completed"]
        pending = [o for o in orders if o.get("status") == "pending"]
        revenue_by_day = {}
        for order in completed:
            day = str(order.get("created_at", ""))[:10]
            revenue_by_day[day] = revenue_by_day.get(day, 0) + int(order.get("total", 0))
        recent = []
        for order in sorted(orders, key=lambda o: o.get("created_at", ""), reverse=True)[:8]:
            recent.append(self._order_summary(order))
        best = {}
        completed_ids = {o["id"] for o in completed}
        for item in self.collection("order_items").find({"order_id": {"$in": list(completed_ids)}}):
            name = item.get("product_name") or item.get("name") or "Unknown"
            row = best.setdefault(name, {"product_name": name, "quantity": 0, "revenue": 0})
            row["quantity"] += int(item.get("quantity", 0))
            row["revenue"] += int(item.get("line_total", 0))
        statuses = {}
        for order in orders:
            status = order.get("status", "pending")
            statuses[status] = statuses.get(status, 0) + 1
        return {
            "revenue": sum(int(o.get("total", 0)) for o in completed),
            "orders": len(orders), "completed": len(completed), "pending": len(pending),
            "customers": self.collection("customers").count_documents({}),
            "revenue_by_day": [{"day": day, "amount": amount} for day, amount in sorted(revenue_by_day.items())],
            "recent_orders": recent,
            "best_sellers": sorted(best.values(), key=lambda r: r["quantity"], reverse=True)[:5],
            "statuses": [{"status": key, "count": value} for key, value in statuses.items()],
        }

    def _order_summary(self, order):
        items = list(self.collection("order_items").find({"order_id": order["id"]}).sort("id", 1))
        items_summary = ", ".join(f"{i.get('quantity', 0)}x {i.get('product_name') or i.get('name', '')}" for i in items)
        return {
            "order_id": order["order_id"], "status": order.get("status", "pending"), "total": order.get("total", 0),
            "created_at": order.get("created_at", ""), "fulfillment": order.get("fulfillment", ""),
            "customer_name": order.get("customer_name", ""), "customer_phone": order.get("customer_phone", ""),
            "items_summary": items_summary,
        }

    def list_orders(self, query=None, status=None, date_from=None, date_to=None):
        mongo_query = {}
        if status:
            mongo_query["status"] = status
        if date_from:
            mongo_query.setdefault("created_at", {})["$gte"] = date_from
        if date_to:
            mongo_query.setdefault("created_at", {})["$lte"] = date_to + "T23:59:59"
        orders = list(self.collection("orders").find(mongo_query))
        if query:
            needle = query.casefold()
            filtered = []
            for order in orders:
                item_names = [str(i.get("product_name") or i.get("name", "")) for i in self.collection("order_items").find({"order_id": order["id"]})]
                haystack = " ".join([order.get("order_id", ""), order.get("customer_name", ""), order.get("customer_phone", ""), *item_names]).casefold()
                if needle in haystack:
                    filtered.append(order)
            orders = filtered
        return [self._order_summary(order) for order in sorted(orders, key=lambda o: o.get("created_at", ""), reverse=True)]

    def update_status(self, order_id, status, rejection_reason="", admin_identity="admin", return_change=False):
        allowed = {"pending", "accepted", "rejected", "preparing", "ready", "out_for_delivery", "delivered", "cancelled", "completed"}
        if status not in allowed:
            raise ValueError("Invalid order status")
        order = self.collection("orders").find_one({"order_id": order_id})
        if not order:
            return (None, False) if return_change else None
        if order.get("status") == status:
            result = self.get_order(order_id)
            return (result, False) if return_change else result
        now = utc_now()
        updates = {"status": status, "updated_at": now}
        timestamp_columns = {
            "accepted": "accepted_at", "rejected": "rejected_at", "preparing": "prepared_at",
            "ready": "ready_at", "out_for_delivery": "out_for_delivery_at",
            "delivered": "delivered_at", "completed": "delivered_at", "cancelled": "cancelled_at",
        }
        if status in timestamp_columns:
            updates[timestamp_columns[status]] = now
        if status == "rejected":
            updates["rejection_reason"] = str(rejection_reason or "").strip()[:500]
            updates["rejected_by"] = str(admin_identity or "admin")[:120]
        if status == "accepted":
            updates["accepted_by"] = str(admin_identity or "admin")[:120]
        changed = self.collection("orders").update_one(
            {"id": order["id"], "status": order.get("status")}, {"$set": updates}
        ).matched_count == 1
        if not changed:
            result = self.get_order(order_id)
            return (result, False) if return_change else result
        self.collection("order_status_history").insert_one({
            "id": self._next_id("order_status_history"), "order_id": order["id"],
            "old_status": order.get("status"), "new_status": status, "changed_at": now,
        })
        result = self.get_order(order_id)
        return (result, True) if return_change else result

    def claim_order_notification(self, order_id, kind):
        if kind not in {"acceptance", "rejection"}:
            raise ValueError("Invalid order notification kind")
        status_column = f"{kind}_notification_status"
        attempts_column = f"{kind}_notification_attempts"
        result = self.collection("orders").update_one(
            {"order_id": order_id, status_column: {"$in": ["", "failed", None]}},
            {"$set": {status_column: "sending", "updated_at": utc_now()}, "$inc": {attempts_column: 1}},
        )
        return result.matched_count == 1

    def finish_order_notification(self, order_id, kind, delivered, error=""):
        if kind not in {"acceptance", "rejection"}:
            raise ValueError("Invalid order notification kind")
        self.collection("orders").update_one(
            {"order_id": order_id},
            {"$set": {
                f"{kind}_notification_status": "sent" if delivered else "failed",
                f"{kind}_notification_error": "" if delivered else str(error)[:500],
                "notification_sent": bool(delivered), "updated_at": utc_now(),
            }},
        )

    def list_customers(self, query=None):
        mongo_query = {}
        if query:
            rx = re.compile(re.escape(query), re.I)
            mongo_query = {"$or": [{"name": rx}, {"phone": rx}]}
        customers = list(self.collection("customers").find(mongo_query))
        result = []
        for customer in customers:
            orders = list(self.collection("orders").find({"customer_id": customer["id"]}))
            completed_spending = sum(int(o.get("total", 0)) for o in orders if o.get("status") == "completed")
            last_order = max((o.get("created_at", "") for o in orders), default=None)
            result.append({
                "id": customer["id"], "name": customer.get("name", ""), "phone": customer.get("phone", ""),
                "total_orders": len(orders), "completed_spending": completed_spending, "last_order": last_order,
            })
        return sorted(result, key=lambda r: r.get("last_order") or "", reverse=True)

    def customer_detail(self, customer_id):
        customer = self.collection("customers").find_one({"id": int(customer_id)})
        if not customer:
            return None
        customer_data = self._clean_doc(customer)
        orders = list(self.collection("orders").find({"customer_id": int(customer_id)}).sort("created_at", -1))
        return {"customer": customer_data, "orders": [self._order_summary(order) for order in orders]}

    def list_customizations(self, include_unavailable=True, product_id=None):
        query = {}
        if not include_unavailable:
            query["available"] = True
        if product_id:
            links = self.collection("product_customizations").find({"product_id": int(product_id)}, {"option_id": 1})
            query["id"] = {"$in": [link["option_id"] for link in links]}
        rows = self.collection("customization_options").find(query).sort([("category", 1), ("name", 1)])
        return [self._clean_doc(row) for row in rows]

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
        if option_id is None:
            option_id = self._next_id("customization_options")
            data = {"id": option_id, "created_at": now, "is_test_data": False}
        else:
            data = self.collection("customization_options").find_one({"id": int(option_id)})
            if not data:
                raise KeyError("Customization not found")
        data.update({"name": name, "category": category, "price": price, "available": bool(payload.get("available", True)), "updated_at": now})
        try:
            self.collection("customization_options").replace_one({"id": int(option_id)}, data, upsert=True)
        except DuplicateKeyError as exc:
            raise ValueError("Customization name already exists") from exc
        product_ids = payload.get("product_ids")
        if isinstance(product_ids, list):
            self.collection("product_customizations").delete_many({"option_id": int(option_id)})
            links = [{"product_id": int(pid), "option_id": int(option_id)} for pid in product_ids]
            if links:
                self.collection("product_customizations").insert_many(links, ordered=False)
        return self._clean_doc(data)

    def delete_customization(self, option_id):
        result = self.collection("customization_options").delete_one({"id": int(option_id)})
        if result.deleted_count:
            self.collection("product_customizations").delete_many({"option_id": int(option_id)})
            return True
        return False

    @contextmanager
    def connection(self):
        """Compatibility context for legacy route and test SQL access."""
        parent = self

        class CompatibilityConnection:
            def execute(self, query, params=()):
                upper = query.strip().upper()
                if upper.startswith("DELETE FROM "):
                    table = upper.replace("DELETE FROM ", "", 1).split()[0].lower()
                    parent.collection(table).delete_many({})
                    return []
                if "order_status_history" in query:
                    if isinstance(params, tuple):
                        order_row_id = params[0] if params else None
                    else:
                        order_row_id = params
                    if order_row_id is None:
                        raise RuntimeError("MongoDB status history query requires an order id")
                    rows = parent.collection("order_status_history").find({"order_id": int(order_row_id)}).sort("id", 1)
                    return [dict(old_status=r.get("old_status"), new_status=r.get("new_status"), changed_at=r.get("changed_at")) for r in rows]
                raise RuntimeError("Direct SQLite-style SQL is not supported by MongoDatabase")

        yield CompatibilityConnection()

    def _seed_test_menu(self, connection=None):
        menu_path = ROOT / "test_menu.json"
        if not menu_path.exists():
            return
        menu = json.loads(menu_path.read_text(encoding="utf-8"))
        now = utc_now()
        for item in menu.get("items", []):
            name = str(item["name"]).strip()
            if not name:
                continue
            if self.collection("products").find_one({"name": re.compile("^" + re.escape(name) + "$", re.I)}):
                continue
            product_id = self._next_id("products")
            self.collection("products").insert_one({
                "id": product_id,
                "name": name,
                "description": str(item.get("description", "")),
                "price": int(item["price"]),
                "category": str(item.get("category", "Uncategorized")),
                "aliases": list(item.get("aliases", [])),
                "available": bool(item.get("available", True)),
                "archived": False,
                "is_test_data": bool(menu.get("test_data", False)),
                "created_at": now,
                "updated_at": now,
            })
