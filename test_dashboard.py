import asyncio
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
            connection.execute("DELETE FROM customer_profiles")
            connection.execute("DELETE FROM processed_webhook_events")
            connection.execute("DELETE FROM products")
            connection.execute("DELETE FROM categories")
            db._seed_test_menu(connection)
        db.set_business_setting("service_areas", ["Dharan"])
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

    def test_admin_document_wraps_stylesheet_and_script_once(self):
        response = self.client.get("/admin")
        self.assertEqual(response.status_code, 200)
        html = response.text
        self.assertEqual(html.count("<style>"), 1)
        self.assertEqual(html.count("</style>"), 1)
        self.assertEqual(html.count("<script>"), 1)
        self.assertEqual(html.count("</script>"), 1)
        self.assertLess(html.index("<style>"), html.index(".field {"))
        self.assertLess(html.index("</style>"), html.index("<body>"))

    def test_delivery_service_areas_are_persisted_and_used(self):
        self.assertEqual(self.client.get("/api/business-settings").status_code, 401)
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        updated = self.client.put("/api/business-settings", json={"service_areas": ["Dharan", "Itahari"]})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(self.client.get("/api/business-settings").json()["service_areas"], ["Dharan", "Itahari"])
        allowed = self.client.put("/api/business-settings", json={"service_areas": ["Dharan"]})
        self.assertEqual(allowed.status_code, 200)
        invalid = self.client.put("/api/business-settings", json={"service_areas": []})
        self.assertEqual(invalid.status_code, 400)

    def test_confirmed_order_sends_mocked_owner_notification(self):
        fake_owner_phone = "9779800000000"
        customer = "9800000002@c.us"
        with tempfile.TemporaryDirectory() as directory:
            isolated_db = Database(Path(directory) / "confirmed-order.sqlite3")
            with patch.dict(os.environ, {
                "SHOP_OWNER_PHONE": fake_owner_phone,
                "OWNER_PAIRING_SECRET": "fake-owner-pairing-secret",
            }), patch.object(app_module, "db", isolated_db), \
                 patch.object(app_module, "SHOP_OWNER_PHONE", fake_owner_phone), \
                 patch.object(app_module, "owner_chat_ids", return_value=[]), \
                 patch.object(app_module, "send_text", new=AsyncMock(return_value=True)) as send_mock:
                asyncio.run(app_module.handle(customer, "chicken momo 2 plate", "Test Person"))
                asyncio.run(app_module.handle(customer, "checkout", "Test Person"))
                asyncio.run(app_module.handle(customer, "pickup", "Test Person"))
                asyncio.run(app_module.handle(customer, "yes", "Test Person"))
                asyncio.run(app_module.handle(customer, "confirm", "Test Person"))
            owner_call = next(
                call for call in send_mock.await_args_list
                if call.args[0] == "9779800000000@c.us"
            )
            self.assertEqual(owner_call.args[0], "9779800000000@c.us")
            self.assertIn("NEW ORDER", owner_call.args[1])
            self.assertIn("Test Person", owner_call.args[1])
            self.assertIn("NPR 360", owner_call.args[1])

    def _create_order_for_owner_alert_test(self):
        cart = Cart()
        process_customer_message(cart, "chicken momo 1 plate", db, "9800000088@c.us")
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Bijaypur, Dharan"
        cart.address_validated = True
        cart.customer_phone = "9779800000088"
        cart.contact_confirmed = True
        cart.customer_name = "Alert Test Customer"
        cart.customer_chat_id = "9800000088@c.us"
        return db.create_order(cart, cart.customer_phone, cart.customer_name)

    def test_new_order_alert_reaches_paired_lid_and_phone_owner(self):
        order = self._create_order_for_owner_alert_test()
        paired_owner = "9800000089@lid"
        with patch.object(app_module, "SHOP_OWNER_PHONE", "9800000009"), \
             patch.object(
                 app_module,
                 "owner_chat_ids",
                 return_value=[paired_owner, "9779800000009@c.us", paired_owner],
             ), \
             patch.object(app_module, "send_text", new=AsyncMock(return_value=True)) as send_mock:
            self.assertTrue(asyncio.run(app_module._notify_new_order_owner(order["order_id"])))

        self.assertEqual(
            [call.args[0] for call in send_mock.await_args_list],
            [paired_owner, "9779800000009@c.us"],
        )

    def test_new_order_alert_continues_after_first_recipient_raises(self):
        order = self._create_order_for_owner_alert_test()
        paired_owner = "9800000090@lid"
        with patch.object(app_module, "SHOP_OWNER_PHONE", "9800000010"), \
             patch.object(app_module, "owner_chat_ids", return_value=[paired_owner]), \
             patch.object(
                 app_module,
                 "send_text",
                 new=AsyncMock(side_effect=[RuntimeError("simulated send failure"), True]),
             ) as send_mock:
            self.assertTrue(asyncio.run(app_module._notify_new_order_owner(order["order_id"])))

        self.assertEqual(
            [call.args[0] for call in send_mock.await_args_list],
            [paired_owner, "9779800000010@c.us"],
        )

    def test_failed_new_order_alert_is_visible_and_retryable_from_admin(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        cart = Cart()
        process_customer_message(cart, "chicken momo 1")
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Bijaypur, Dharan"
        cart.address_validated = True
        cart.customer_phone = "9779800000077"
        cart.contact_confirmed = True
        cart.customer_name = "Alert Retry Customer"
        cart.customer_chat_id = "9800000077@c.us"
        order = db.create_order(cart, cart.customer_phone, cart.customer_name)

        with patch.object(app_module, "SHOP_OWNER_PHONE", ""), \
             patch.object(app_module, "owner_chat_ids", return_value=[]), \
             patch.object(app_module, "send_text", new=AsyncMock(return_value=False)) as send_mock:
            self.assertFalse(asyncio.run(app_module._notify_new_order_owner(order["order_id"])) )
            failed = db.get_order(order["order_id"])
            self.assertFalse(failed["notification_sent"])
            self.assertEqual(failed["notification_pending"], 1)
            self.assertIn("No shopkeeper WhatsApp destination", failed["notification_error"])
            send_mock.assert_not_awaited()

            with patch.object(app_module, "SHOP_OWNER_PHONE", "9779800000000"), \
                 patch.object(app_module, "owner_chat_ids", return_value=[]), \
                 patch.object(app_module, "send_text", new=AsyncMock(return_value=True)) as retry_send:
                response = self.client.post(
                    f"/api/orders/{order['order_id']}/notifications/retry", json={}
                )

        self.assertEqual(response.status_code, 200)
        retried = response.json()
        self.assertTrue(retried["notification_sent"])
        self.assertEqual(retried["notification_pending"], 0)
        self.assertEqual(retried["notification_error"], "")
        self.assertEqual(retried["notification_attempts"], 2)
        retry_send.assert_awaited_once()
        self.assertEqual(retry_send.await_args.args[0], "9779800000000@c.us")
        self.assertIn(order["order_id"], retry_send.await_args.args[1])

    def test_waha_owner_send_failure_is_saved_and_owner_retry_succeeds(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        cart = Cart()
        process_customer_message(cart, "buff momo 1")
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Bijaypur, Dharan"
        cart.address_validated = True
        cart.customer_phone = "9779800000078"
        cart.contact_confirmed = True
        cart.customer_name = "WAHA Retry Customer"
        cart.customer_chat_id = "9800000078@c.us"
        order = db.create_order(cart, cart.customer_phone, cart.customer_name)

        with patch.object(app_module, "SHOP_OWNER_PHONE", "9779800000000"), \
             patch.object(app_module, "owner_chat_ids", return_value=[]), \
             patch.object(app_module, "send_text", new=AsyncMock(return_value=False)):
            self.assertFalse(asyncio.run(app_module._notify_new_order_owner(order["order_id"])) )
        failed = db.get_order(order["order_id"])
        self.assertIn("WAHA did not confirm", failed["notification_error"])
        self.assertEqual(failed["notification_attempts"], 1)

        with patch.object(app_module, "SHOP_OWNER_PHONE", "9779800000000"), \
             patch.object(app_module, "owner_chat_ids", return_value=[]), \
             patch.object(app_module, "send_text", new=AsyncMock(return_value=True)) as retry_send:
            response = self.client.post(
                f"/api/orders/{order['order_id']}/notifications/retry", json={"kind": "owner"}
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["notification_sent"])
        self.assertEqual(response.json()["notification_pending"], 0)
        retry_send.assert_awaited_once_with("9779800000000@c.us", unittest.mock.ANY)

    def test_duplicate_webhook_event_is_claimed_only_once(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        payload = {"id": "evt-test-1", "payload": {"from": "9800000003@c.us", "body": "buff momo 1"}}
        with patch.object(app_module, "send_text", new=AsyncMock(return_value=True)):
            self.assertEqual(self.client.post("/waha", json=payload).status_code, 200)
            self.assertEqual(self.client.post("/webhook/waha", json=payload).status_code, 200)
        self.assertEqual(Cart.load(db, "9800000003@c.us").items["Buff Momo"], 1)

        chat = "9800000003@c.us"
        cart = Cart.load(db, chat)
        cart.customer_name = "Webhook Customer"
        cart.customer_phone = "9779800000003"
        cart.contact_confirmed = True
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Bijaypur, Dharan"
        cart.address_validated = True
        cart.state = "awaiting_customer_confirmation"
        cart.awaiting_confirmation = True
        cart.save(db, chat)
        confirmation = {"id": "evt-test-confirm", "payload": {"from": chat, "body": "confirm"}}
        with patch.object(app_module, "send_text", new=AsyncMock(return_value=True)):
            self.client.post("/waha", json=confirmation)
            self.client.post("/webhook/waha", json=confirmation)
        self.assertEqual(len(db.list_orders(status="pending")), 1)

    def test_failed_webhook_handler_releases_claim_for_retry(self):
        client = TestClient(app_module.app, raise_server_exceptions=False)
        payload = {"id": "evt-retry-after-failure", "payload": {"from": "9800000098@c.us", "body": "confirm"}}
        with patch.object(app_module, "handle", new=AsyncMock(side_effect=RuntimeError("temporary failure"))):
            response = client.post("/waha", json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(db.claim_webhook("evt-retry-after-failure"))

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

    def test_customer_confirmation_is_visible_as_pending_order(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        chat = "9800000061@c.us"
        with patch.object(app_module, "send_text", new=AsyncMock(return_value=True)):
            import asyncio
            for text in ("2 chicken momo", "checkout", "pickup", "yes", "confirm"):
                asyncio.run(app_module.handle(chat, text, "Maya Rai"))

        pending = self.client.get("/api/orders?status=pending")
        self.assertEqual(pending.status_code, 200)
        order = pending.json()[0]
        self.assertEqual(order["customer_name"], "Maya Rai")
        self.assertEqual(order["customer_phone"], "9779800000061")
        detail = self.client.get(f"/api/orders/{order['order_id']}").json()
        self.assertEqual(detail["customer_chat_id"], chat)
        self.assertEqual(detail["address"], "")
        self.assertEqual(detail["items"][0]["quantity"], 2)

    def test_accept_sends_one_exact_customer_notification_and_records_admin(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        cart = Cart()
        process_customer_message(cart, "chicken momo 1")
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Bijaypur, Dharan"
        cart.address_validated = True
        cart.customer_phone = "9779800000062"
        cart.contact_confirmed = True
        cart.customer_name = "Accept Customer"
        cart.customer_chat_id = "9800000062@lid"
        order = db.create_order(cart, cart.customer_phone, cart.customer_name)
        with patch.object(app_module, "send_text", new=AsyncMock(return_value=True)) as send_mock:
            first = self.client.patch(f"/api/orders/{order['order_id']}", json={"status": "accepted"})
            duplicate = self.client.patch(f"/api/orders/{order['order_id']}", json={"status": "accepted"})

        self.assertEqual(first.status_code, 200)
        self.assertEqual(duplicate.status_code, 200)
        customer_calls = [call for call in send_mock.await_args_list if call.args[0] == cart.customer_chat_id]
        self.assertEqual(len(customer_calls), 1)
        self.assertEqual(customer_calls[0].args[1], "Namaste! Your order has been accepted by IshmartShop. Our shopkeeper will call you shortly to confirm the details. Thank you for ordering with us!")
        detail = self.client.get(f"/api/orders/{order['order_id']}").json()
        self.assertEqual(detail["status"], "accepted")
        self.assertTrue(detail["accepted_at"])
        self.assertEqual(detail["accepted_by"], "admin")
        self.assertEqual(detail["acceptance_notification_status"], "sent")

    def test_reject_requires_reason_sends_reason_and_deduplicates(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        cart = Cart()
        process_customer_message(cart, "chicken momo 1")
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Bijaypur, Dharan"
        cart.address_validated = True
        cart.customer_phone = "9779800000063"
        cart.contact_confirmed = True
        cart.customer_name = "Reject Customer"
        cart.customer_chat_id = "9800000063@c.us"
        order = db.create_order(cart, cart.customer_phone, cart.customer_name)
        self.assertEqual(self.client.patch(f"/api/orders/{order['order_id']}", json={"status": "rejected"}).status_code, 400)
        with patch.object(app_module, "send_text", new=AsyncMock(return_value=True)) as send_mock:
            self.client.patch(f"/api/orders/{order['order_id']}", json={"status": "rejected", "rejection_reason": "Kitchen is closed"})
            self.client.patch(f"/api/orders/{order['order_id']}", json={"status": "rejected", "rejection_reason": "Kitchen is closed"})

        customer_calls = [call for call in send_mock.await_args_list if call.args[0] == cart.customer_chat_id]
        self.assertEqual(len(customer_calls), 1)
        self.assertEqual(customer_calls[0].args[1], "Namaste! Sorry, we cannot process your IshmartShop order. Reason: Kitchen is closed. We apologize for the inconvenience.")
        detail = self.client.get(f"/api/orders/{order['order_id']}").json()
        self.assertEqual(detail["rejection_reason"], "Kitchen is closed")
        self.assertTrue(detail["rejected_at"])
        self.assertEqual(detail["rejected_by"], "admin")

    def test_failed_notification_can_be_retried_without_reverting_order(self):
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        cart = Cart()
        process_customer_message(cart, "chicken momo 1")
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Bijaypur, Dharan"
        cart.address_validated = True
        cart.customer_phone = "9779800000064"
        cart.contact_confirmed = True
        cart.customer_name = "Retry Customer"
        order = db.create_order(cart, cart.customer_phone, cart.customer_name)
        with patch.object(app_module, "send_text", new=AsyncMock(side_effect=[False, True])) as send_mock:
            self.client.patch(f"/api/orders/{order['order_id']}", json={"status": "accepted"})
            failed = self.client.get(f"/api/orders/{order['order_id']}").json()
            self.assertEqual(failed["acceptance_notification_status"], "failed")
            retried = self.client.post(f"/api/orders/{order['order_id']}/notifications/retry", json={})

        self.assertEqual(retried.status_code, 200)
        self.assertEqual(retried.json()["status"], "accepted")
        self.assertEqual(retried.json()["acceptance_notification_status"], "sent")
        self.assertEqual(send_mock.await_count, 2)

    def test_category_crud_and_safe_delete(self):
        self.assertEqual(self.client.get("/api/categories").status_code, 401)
        self.client.post("/api/admin/login", json={"password": "test-password-123"})
        category = self.client.post("/api/categories", json={"name": "Sides"}).json()
        product = self.client.post("/api/products", json={"name": "Test Side", "price": 55, "category": "Sides"}).json()
        renamed = self.client.put(f"/api/categories/{category['id']}", json={"name": "Small Plates"})
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(next(row for row in db.list_products() if row["id"] == product["id"])["category"], "Small Plates")
        self.assertEqual(self.client.delete(f"/api/categories/{category['id']}").status_code, 409)
        self.client.delete(f"/api/products/{product['id']}?permanent=true")
        self.assertEqual(self.client.delete(f"/api/categories/{category['id']}").status_code, 200)


if __name__ == "__main__":
    unittest.main()
