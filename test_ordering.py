import tempfile
import unittest
from pathlib import Path

from ordering import (
    Cart,
    OrderStore,
    format_owner_notification,
    normalize_nepal_phone,
    process_customer_message,
)


class OrderingTests(unittest.TestCase):
    def setUp(self):
        self.cart = Cart()

    def test_add_products_and_total(self):
        answer, action = process_customer_message(self.cart, "dai chicken momo 2 plate")
        self.assertIn("2 x Chicken Momo", answer)
        process_customer_message(self.cart, "ani euta coke pani")
        self.assertEqual(self.cart.total(), 420)

    def test_change_and_remove_quantity(self):
        process_customer_message(self.cart, "chicken momo 2 plate")
        process_customer_message(self.cart, "set chicken momo to 3 plate")
        self.assertEqual(self.cart.items["Chicken Momo"], 3)
        process_customer_message(self.cart, "remove chicken momo")
        self.assertNotIn("Chicken Momo", self.cart.items)

    def test_confirmation_persists_confirmed_order_and_formats_notification(self):
        process_customer_message(self.cart, "chicken momo 2 plate")
        process_customer_message(self.cart, "pickup")
        process_customer_message(self.cart, "special instructions: less spicy")
        answer, action = process_customer_message(self.cart, "summary")
        self.assertTrue(action is None)
        self.assertIn("TOTAL: NPR 360", answer)

        answer, action = process_customer_message(self.cart, "confirm")
        self.assertEqual(action, "confirm")

        with tempfile.TemporaryDirectory() as directory:
            store = OrderStore(Path(directory) / "orders.json")
            order = store.create(self.cart, "9779800000000@c.us", "Test Customer")
            order["status"] = "confirmed"
            store.save()

            reloaded = OrderStore(Path(directory) / "orders.json")
            self.assertEqual(reloaded.orders[order["order_id"]]["status"], "confirmed")

            notification = format_owner_notification(order)
            self.assertIn("NEW ORDER – ISHMARTSHOP", notification)
            self.assertIn("2x Chicken Momo", notification)
            self.assertIn("TOTAL: NPR 360", notification)
            self.assertIn("Pickup", notification)
            self.assertIn("less spicy", notification)
            self.assertIn("Reply 1 to accept, 2 to reject", notification)

    def test_phone_normalization(self):
        self.assertEqual(normalize_nepal_phone("9800000000"), "9779800000000")
        self.assertEqual(normalize_nepal_phone("9779800000000"), "9779800000000")

    def test_duplicate_confirmation_does_not_create_without_cart(self):
        process_customer_message(self.cart, "chicken momo 1 plate")
        process_customer_message(self.cart, "summary")
        _, action = process_customer_message(self.cart, "confirm")
        self.assertEqual(action, "confirm")
        self.cart.clear()

        second_answer, second_action = process_customer_message(self.cart, "confirm")
        self.assertIsNone(second_action)
        self.assertIn("cart is empty", second_answer.lower())


if __name__ == "__main__":
    unittest.main()
