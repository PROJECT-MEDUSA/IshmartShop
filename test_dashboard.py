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
from database import db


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
            connection.execute("DELETE FROM products")
            connection.execute("DELETE FROM categories")
            db._seed_test_menu(connection)
        app_module.carts.clear()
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

    def test_customer_detail_and_admin_page(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        cart = Cart()
        process_customer_message(cart, "buff momo")
        order = db.create_order(cart, "9800000001@c.us", "Second Customer")
        customers = self.client.get("/api/customers").json()
        self.assertEqual(customers[0]["total_orders"], 1)
        customer_id = customers[0]["id"]
        detail = self.client.get(f"/api/customers/{customer_id}").json()
        self.assertEqual(detail["orders"][0]["order_id"], order["order_id"])
        self.assertEqual(self.client.get("/admin").status_code, 200)

    def test_confirmed_order_sends_mocked_owner_notification(self):
        app_module.SHOP_OWNER_PHONE = "9705974665"
        app_module.carts.clear()
        customer = "9800000002@c.us"
        with patch.object(app_module, "send_text", new=AsyncMock(return_value=True)) as send_mock:
            import asyncio
            asyncio.run(app_module.handle(customer, "chicken momo 2 plate", "Test Person"))
            asyncio.run(app_module.handle(customer, "summary", "Test Person"))
            asyncio.run(app_module.handle(customer, "confirm", "Test Person"))
        self.assertEqual(send_mock.await_count, 4)
        owner_call = send_mock.await_args_list[2]
        self.assertEqual(owner_call.args[0], "9779705974665@c.us")
        self.assertIn("NEW ORDER", owner_call.args[1])
        self.assertIn("Test Person", owner_call.args[1])
        self.assertIn("NPR 360", owner_call.args[1])

    def test_duplicate_webhook_event_is_claimed_only_once(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        payload = {"id": "evt-test-1", "payload": {"from": "9800000003@c.us", "body": "buff momo"}}
        with patch.object(app_module, "send_text", new=AsyncMock(return_value=True)):
            self.assertEqual(self.client.post("/waha", json=payload).status_code, 200)
            self.assertEqual(self.client.post("/webhook/waha", json=payload).status_code, 200)
        self.assertEqual(app_module.carts["9800000003@c.us"].items["Buff Momo"], 1)


if __name__ == "__main__":
    unittest.main()
