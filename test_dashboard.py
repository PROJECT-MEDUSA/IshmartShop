import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_TEMP = tempfile.TemporaryDirectory()
os.environ["SHOP_DB_PATH"] = str(Path(_TEMP.name) / "admin-test.sqlite3")
os.environ["ADMIN_SESSION_SECRET"] = "test-session-secret-that-is-long-enough"
os.environ.setdefault("GEMINI_API_KEY", "test-gemini-key")
os.environ.setdefault("WAHA_API_KEY", "test-waha-key")
os.environ.setdefault("WAHA_SESSION", "test-session")

import admin_auth
os.environ["ADMIN_PASSWORD_HASH"] = admin_auth.hash_password("test-password-123")
admin_auth = importlib.reload(admin_auth)

from fastapi.testclient import TestClient
import app as app_module
from commerce import Cart, current_products, process_customer_message
import database as database_module
from database import Database, db


class DashboardIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app_module.app)

    def setUp(self):
        with db.connection() as connection:
            connection.execute("DELETE FROM order_status_history")
            connection.execute("DELETE FROM order_items")
            connection.execute("DELETE FROM orders")
            connection.execute("DELETE FROM customers")
            connection.execute("DELETE FROM customer_carts")
            connection.execute("DELETE FROM processed_webhook_events")
            connection.execute("DELETE FROM products")
            connection.execute("DELETE FROM categories")
            db._seed_test_menu(connection)
        self.client.cookies.clear()

    def test_authentication_and_product_crud_updates_bot_menu(self):
        self.assertEqual(self.client.get("/api/products").status_code, 401)
        self.assertEqual(self.client.post("/api/admin/login", json={"password": "wrong"}).status_code, 401)
        response = self.client.post("/api/admin/login", json={"password": "test-password-123"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.client.get("/api/admin/session").json()["authenticated"])

        created = self.client.post("/api/products", json={
            "name": "Test Dumpling", "price": 99, "description": "temporary",
            "category": "Snacks", "aliases": ["dumpling"], "available": True,
        })
        self.assertEqual(created.status_code, 200)
        product_id = created.json()["id"]
        self.assertIsNotNone(next(p for p in current_products() if p["name"] == "Test Dumpling"))

        updated = self.client.put(f"/api/products/{product_id}", json={
            "name": "Test Dumpling", "price": 120, "description": "updated",
            "category": "Snacks", "aliases": ["dumpling"], "available": False,
        })
        self.assertEqual(updated.status_code, 200)
        self.assertFalse(next(p for p in db.list_products() if p["id"] == product_id)["available"])
        self.assertIsNone(next((p for p in current_products() if p["id"] == product_id), None))

        archived = self.client.delete(f"/api/products/{product_id}")
        self.assertEqual(archived.status_code, 200)
        self.assertTrue(db.restore_product(product_id))
        self.assertEqual(self.client.post("/api/admin/logout").status_code, 200)
        self.assertEqual(self.client.get("/api/products").status_code, 401)

    def test_order_snapshot_dashboard_stats_and_status_history(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        cart = Cart()
        process_customer_message(cart, "chicken momo 2 plate")
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Bijaypur, Dharan"
        cart.address_validated = True
        cart.customer_phone = "9779800000000"
        cart.contact_confirmed = True
        cart.customer_name = "A Customer"
        order = db.create_order(cart, "9800000000@c.us", "A Customer")
        self.assertEqual(order["total"], 360)
        self.assertEqual(order["items"][0]["unit_price"], 180)
        product = next(item for item in db.list_products() if item["name"] == "Chicken Momo")
        db.save_product({**product, "price": 250}, product["id"])
        self.assertEqual(db.get_order(order["order_id"])["items"][0]["unit_price"], 180)

        listed = self.client.get("/api/orders").json()
        self.assertEqual(listed[0]["order_id"], order["order_id"])
        self.assertEqual(self.client.patch(f"/api/orders/{order['order_id']}", json={"status": "completed"}).status_code, 200)
        stats = self.client.get("/api/dashboard?from=2000-01-01").json()
        self.assertEqual(stats["revenue"], 360)
        self.assertEqual(stats["orders"], 1)
        self.assertEqual(stats["completed"], 1)
        self.assertEqual(stats["customers"], 1)
        detail = self.client.get(f"/api/orders/{order['order_id']}").json()
        self.assertEqual(detail["status_history"][-1]["new_status"], "completed")
        self.assertEqual(detail["items"][0]["unit_price"], 180)

    def test_database_rejects_order_without_validated_customer_details(self):
        cart = Cart()
        process_customer_message(cart, "chicken momo 2 plate")
        with self.assertRaisesRegex(ValueError, "full name"):
            db.create_order(cart, "9800000000@c.us", "A Customer")

    def test_customer_detail_and_admin_page(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        cart = Cart()
        process_customer_message(cart, "buff momo 1")
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Bijaypur, Dharan"
        cart.address_validated = True
        cart.customer_phone = "9779800000001"
        cart.contact_confirmed = True
        cart.customer_name = "Second Customer"
        order = db.create_order(cart, "9800000001@c.us", "Second Customer")
        customers = self.client.get("/api/customers").json()
        self.assertEqual(customers[0]["total_orders"], 1)
        customer_id = customers[0]["id"]
        detail = self.client.get(f"/api/customers/{customer_id}").json()
        self.assertEqual(detail["orders"][0]["order_id"], order["order_id"])
        self.assertEqual(self.client.get("/admin").status_code, 200)

    def test_delivery_service_area_cannot_be_broadened_from_dharan(self):
        self.assertEqual(self.client.get("/api/business-settings").status_code, 401)
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        updated = self.client.put("/api/business-settings", json={"service_areas": ["Dharan", "Itahari"]})
        self.assertEqual(updated.status_code, 400)
        self.assertEqual(self.client.get("/api/business-settings").json()["service_areas"], ["Dharan"])
        allowed = self.client.put("/api/business-settings", json={"service_areas": ["Dharan"]})
        self.assertEqual(allowed.status_code, 200)
        invalid = self.client.put("/api/business-settings", json={"service_areas": []})
        self.assertEqual(invalid.status_code, 400)

    def test_confirmed_order_sends_mocked_owner_notification(self):
        app_module.SHOP_OWNER_PHONE = "9705974665"
        customer = "9800000002@c.us"
        with patch.object(app_module, "send_text", new=AsyncMock(return_value=True)) as send_mock:
            import asyncio
            asyncio.run(app_module.handle(customer, "chicken momo 2 plate", "Test Person"))
            asyncio.run(app_module.handle(customer, "pickup", "Test Person"))
            asyncio.run(app_module.handle(customer, "checkout", "Test Person"))
            asyncio.run(app_module.handle(customer, "yes", "Test Person"))
            asyncio.run(app_module.handle(customer, "Ward 5, Bijaypur, Dharan", "Test Person"))
            asyncio.run(app_module.handle(customer, "confirm", "Test Person"))
        owner_call = next(call for call in send_mock.await_args_list if call.args[0] == "9779705974665@c.us")
        self.assertEqual(owner_call.args[0], "9779705974665@c.us")
        self.assertIn("NEW ORDER", owner_call.args[1])
        self.assertIn("Test Person", owner_call.args[1])
        self.assertIn("NPR 360", owner_call.args[1])

    def test_duplicate_webhook_event_is_claimed_only_once(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        payload = {"id": "evt-test-1", "payload": {"from": "9800000003@c.us", "body": "buff momo 1"}}
        with patch.object(app_module, "send_text", new=AsyncMock(return_value=True)):
            self.assertEqual(self.client.post("/waha", json=payload).status_code, 200)
            self.assertEqual(self.client.post("/webhook/waha", json=payload).status_code, 200)
        self.assertEqual(Cart.load(db, "9800000003@c.us").items["Buff Momo"], 1)

    def test_legacy_json_orders_migrate_once_with_price_snapshot(self):
        original_path = database_module.LEGACY_ORDERS
        try:
            with tempfile.TemporaryDirectory() as directory:
                legacy_path = Path(directory) / "orders.json"
                legacy_path.write_text('{"old-1":{"order_id":"ISH-OLD1","customer_chat_id":"9800000004@c.us","customer_name":"Legacy Customer","status":"confirmed","total":360,"delivery":"Pickup","items":[{"name":"Chicken Momo","quantity":2,"unit_price":180,"line_total":360}]}}', encoding="utf-8")
                database_module.LEGACY_ORDERS = legacy_path
                migrated = Database(Path(directory) / "migrated.sqlite3")
                order = migrated.get_order("ISH-OLD1")
                self.assertEqual(order["status"], "pending")
                self.assertEqual(order["items"][0]["unit_price"], 180)
                with migrated.connection() as connection:
                    migrated._migrate_legacy_orders(connection)
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM order_items").fetchone()[0], 1)
        finally:
            database_module.LEGACY_ORDERS = original_path

    def test_accept_and_reject_status_lifecycle(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        cart = Cart()
        process_customer_message(cart, "chicken momo 1")
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Bijaypur, Dharan"
        cart.address_validated = True
        cart.customer_phone = "9779800000099"
        cart.contact_confirmed = True
        cart.customer_name = "Status Customer"
        order = db.create_order(cart, cart.customer_phone, cart.customer_name)
        with patch.object(app_module, "send_text", new=AsyncMock(return_value=True)):
            accepted = self.client.patch(f"/api/orders/{order['order_id']}", json={"status": "accepted"})
            rejected = self.client.patch(f"/api/orders/{order['order_id']}", json={"status": "rejected", "rejection_reason": "Kitchen closed"})
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(rejected.status_code, 200)
        detail = self.client.get(f"/api/orders/{order['order_id']}").json()
        self.assertEqual(detail["status"], "rejected")
        self.assertEqual(detail["rejection_reason"], "Kitchen closed")


if __name__ == "__main__":
    unittest.main()
