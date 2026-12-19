import os
import copy
import re
from unittest.mock import AsyncMock, patch

import pytest
from dotenv import load_dotenv
from pymongo import MongoClient
from fastapi.testclient import TestClient

import app as app_module
from commerce import Cart
from database import Database
from mongo_database import MongoDatabase

load_dotenv()


@pytest.mark.skipif(not os.getenv("MONGODB_URI"), reason="MONGODB_URI is not configured")
def test_mongodb_atlas_connection_and_crud():
    client = MongoClient(
        os.environ["MONGODB_URI"],
        serverSelectionTimeoutMS=5000,
        connectTimeoutMS=5000,
    )
    try:
        server_info = client.server_info()
        assert isinstance(server_info, dict)

        database_name = os.getenv("MONGODB_DB_NAME", "ishmartshop")
        database = client[database_name]
        collection = database["connection_test"]
        marker = {"name": "ishmartshop", "purpose": "test"}
        collection.replace_one(marker, marker, upsert=True)
        assert collection.find_one(marker) is not None
        collection.delete_many(marker)
    finally:
        client.close()


class MemoryCursor:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, key, direction=1):
        fields = key if isinstance(key, list) else [(key, direction)]
        for field, order in reversed(fields):
            self.rows.sort(key=lambda row: row.get(field, ""), reverse=order < 0)
        return self

    def limit(self, count):
        self.rows = self.rows[:count]
        return self

    def __iter__(self):
        return iter(self.rows)


class MemoryResult:
    def __init__(self, matched_count=0, deleted_count=0, upserted_id=None):
        self.matched_count = matched_count
        self.deleted_count = deleted_count
        self.upserted_id = upserted_id


class MemoryCollection:
    def __init__(self):
        self.documents = []

    def matches(self, document, query):
        for key, expected in query.items():
            if key == "$or":
                if not any(self.matches(document, item) for item in expected):
                    return False
                continue
            actual = document.get(key)
            if isinstance(expected, re.Pattern):
                if not expected.search(str(actual or "")):
                    return False
            elif isinstance(expected, dict):
                if "$in" in expected and actual not in expected["$in"]:
                    return False
                if "$gte" in expected and actual < expected["$gte"]:
                    return False
                if "$lte" in expected and actual > expected["$lte"]:
                    return False
            elif actual != expected:
                return False
        return True

    def find_one(self, query, projection=None):
        return next((copy.deepcopy(row) for row in self.documents if self.matches(row, query)), None)

    def find(self, query=None, projection=None):
        return MemoryCursor([copy.deepcopy(row) for row in self.documents if self.matches(row, query or {})])

    def insert_one(self, document, **kwargs):
        row = copy.deepcopy(document)
        row.setdefault("_id", len(self.documents) + 1)
        self.documents.append(row)
        return MemoryResult(upserted_id=row["_id"])

    def insert_many(self, documents, **kwargs):
        for document in documents:
            self.insert_one(document)

    def replace_one(self, query, replacement, upsert=False, **kwargs):
        for index, row in enumerate(self.documents):
            if self.matches(row, query):
                replacement = copy.deepcopy(replacement)
                replacement.setdefault("_id", row.get("_id"))
                self.documents[index] = replacement
                return MemoryResult(matched_count=1)
        if upsert:
            self.insert_one(replacement)
            return MemoryResult(upserted_id=replacement.get("_id"))
        return MemoryResult()

    def update_one(self, query, update, upsert=False, **kwargs):
        row = next((doc for doc in self.documents if self.matches(doc, query)), None)
        if row is None:
            if not upsert:
                return MemoryResult()
            row = {key: value for key, value in query.items() if not key.startswith("$") and not isinstance(value, dict)}
            self.documents.append(row)
            inserted = True
        else:
            inserted = False
        for key, value in update.get("$set", {}).items():
            row[key] = value
        if inserted:
            for key, value in update.get("$setOnInsert", {}).items():
                row[key] = value
        for key, value in update.get("$inc", {}).items():
            row[key] = int(row.get(key, 0)) + int(value)
        return MemoryResult(matched_count=0 if inserted else 1, upserted_id=row.get("_id") if inserted else None)

    def update_many(self, query, update, **kwargs):
        matched = 0
        for row in self.documents:
            if self.matches(row, query):
                matched += 1
                for key, value in update.get("$set", {}).items():
                    row[key] = value
        return MemoryResult(matched_count=matched)

    def find_one_and_update(self, query, update, upsert=False, **kwargs):
        self.update_one(query, update, upsert=upsert)
        return self.find_one(query)

    def delete_one(self, query):
        for index, row in enumerate(self.documents):
            if self.matches(row, query):
                del self.documents[index]
                return MemoryResult(deleted_count=1)
        return MemoryResult()

    def delete_many(self, query):
        before = len(self.documents)
        self.documents = [row for row in self.documents if not self.matches(row, query)]
        return MemoryResult(deleted_count=before - len(self.documents))

    def count_documents(self, query):
        return sum(1 for row in self.documents if self.matches(row, query))


class MemoryMongo:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, MemoryCollection())


def build_memory_mongo_adapter():
    adapter = MongoDatabase.__new__(MongoDatabase)
    adapter.db = MemoryMongo()
    return adapter


def valid_order_cart(chat_id="9800000080@lid"):
    cart = Cart()
    cart.items = {"Chicken Momo": 2}
    cart.customer_name = "Mongo Customer"
    cart.customer_phone = "9779800000080"
    cart.contact_confirmed = True
    cart.delivery = "Pickup"
    cart.fulfillment_confirmed = True
    cart.address = "Ward 5, Bijaypur, Dharan"
    cart.address_validated = True
    cart.customer_chat_id = chat_id
    cart.confirmation_key = "mongo-order-confirmation-1"
    return cart


def test_mongo_order_is_visible_to_authenticated_admin_api(monkeypatch):
    adapter = build_memory_mongo_adapter()
    adapter.save_product({"name": "Chicken Momo", "price": 180, "category": "Momo"})
    cart = valid_order_cart()
    order = adapter.create_order(cart, cart.customer_phone, cart.customer_name)
    duplicate = adapter.create_order(cart, cart.customer_phone, cart.customer_name)
    assert duplicate["order_id"] == order["order_id"]

    monkeypatch.setattr(app_module, "db", adapter)
    monkeypatch.setattr(app_module, "verify_session_token", lambda token: token == "test-admin")
    client = TestClient(app_module.app)
    client.cookies.set("ishmart_admin", "test-admin")
    listed = client.get("/api/orders?status=pending")
    dashboard = client.get("/api/dashboard")

    assert listed.status_code == 200
    assert listed.json()[0]["order_id"] == order["order_id"]
    assert listed.json()[0]["customer_phone"] == cart.customer_phone
    assert dashboard.json()["pending"] == 1


def test_mongo_admin_accept_notifies_saved_customer_jid_once(monkeypatch):
    adapter = build_memory_mongo_adapter()
    adapter.save_product({"name": "Chicken Momo", "price": 180, "category": "Momo"})
    cart = valid_order_cart()
    order = adapter.create_order(cart, cart.customer_phone, cart.customer_name)
    monkeypatch.setattr(app_module, "db", adapter)
    monkeypatch.setattr(app_module, "verify_session_token", lambda token: token == "test-admin")
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)
    client = TestClient(app_module.app)
    client.cookies.set("ishmart_admin", "test-admin")

    first = client.patch(f"/api/orders/{order['order_id']}", json={"status": "accepted"})
    duplicate = client.patch(f"/api/orders/{order['order_id']}", json={"status": "accepted"})

    assert first.status_code == duplicate.status_code == 200
    assert send_text.await_count == 1
    assert send_text.await_args.args[0] == cart.customer_chat_id
    assert adapter.get_order(order["order_id"])["accepted_by"] == "admin"


def test_mongo_product_and_category_crud_via_admin_api(monkeypatch):
    adapter = build_memory_mongo_adapter()
    monkeypatch.setattr(app_module, "db", adapter)
    monkeypatch.setattr(app_module, "verify_session_token", lambda token: token == "test-admin")
    client = TestClient(app_module.app)
    client.cookies.set("ishmart_admin", "test-admin")

    created = client.post("/api/products", json={"name": "Mongo Snack", "description": "Fresh", "price": 55, "category": "Snacks"})
    assert created.status_code == 200
    product_id = created.json()["id"]
    category = next(row for row in client.get("/api/categories").json() if row["name"] == "Snacks")
    updated = client.put(f"/api/products/{product_id}", json={"name": "Mongo Snack Special", "description": "Updated", "price": 65, "category": "Snacks", "available": False})
    assert updated.status_code == 200
    assert updated.json()["name"] == "Mongo Snack Special"
    assert updated.json()["available"] is False
    deleted = client.delete(f"/api/products/{product_id}?permanent=true")
    assert deleted.status_code == 200
    assert adapter.list_products() == []
    assert client.delete(f"/api/categories/{category['id']}").status_code == 200


def test_mongo_order_creation_cleans_partial_writes(monkeypatch):
    adapter = build_memory_mongo_adapter()
    adapter.save_product({"name": "Chicken Momo", "price": 180, "category": "Momo"})
    history = adapter.collection("order_status_history")
    monkeypatch.setattr(history, "insert_one", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("history unavailable")))

    with pytest.raises(RuntimeError, match="history unavailable"):
        adapter.create_order(valid_order_cart(), "9779800000080", "Mongo Customer")

    assert adapter.collection("orders").count_documents({}) == 0
    assert adapter.collection("order_items").count_documents({}) == 0


def test_mongo_imports_sqlite_orders_created_after_migration_marker(tmp_path):
    sqlite_db = Database(tmp_path / "fallback.sqlite3")
    cart = Cart()
    cart.items = {"Chicken Momo": 1}
    cart.customer_name = "Fallback Customer"
    cart.customer_phone = "9779800000081"
    cart.contact_confirmed = True
    cart.delivery = "Pickup"
    cart.fulfillment_confirmed = True
    cart.address = "Ward 5, Bijaypur, Dharan"
    cart.address_validated = True
    fallback_order = sqlite_db.create_order(cart, cart.customer_phone, cart.customer_name)

    adapter = build_memory_mongo_adapter()
    adapter.path = sqlite_db.path
    adapter.collection("migration_state").insert_one({"_id": "sqlite_import_v1"})
    adapter._migrate_sqlite()
    adapter._migrate_sqlite()

    migrated = adapter.get_order(fallback_order["order_id"])
    assert migrated["status"] == "pending"
    assert migrated["customer_name"] == "Fallback Customer"
    assert migrated["items"][0]["name"] == "Chicken Momo"
    assert adapter.collection("orders").count_documents({}) == 1
