import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as app_module
from commerce import Cart, format_owner_notification, process_customer_message
from database import Database


class WhatsAppOrderingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "shop.sqlite3"
        self.db = Database(self.db_path)
        self.phone = "9779800000000@c.us"
        self.last_order = None

    def tearDown(self):
        self.temp_dir.cleanup()

    def send(self, text, repository=None):
        repository = repository or self.db
        cart = Cart.load(repository, self.phone)
        answer, action = process_customer_message(cart, text, repository, self.phone)
        if action == "confirm":
            self.last_order = repository.create_order(cart, cart.customer_phone, cart.customer_name)
            cart.items = {}
            cart.state = "confirmed"
            cart.awaiting_confirmation = False
            cart.pending_question = ""
            answer = f"Order confirmed: {self.last_order['order_id']}"
        cart.save(repository, self.phone)
        return answer

    def add_sample_cart(self):
        return self.send("dai 2 plate chicken momo ra 1 cold drink")

    def test_customer_can_update_name_contact_and_location(self):
        cart = Cart.load(self.db, self.phone)
        cart.customer_chat_id = self.phone
        cart.customer_name = "Old Name"
        cart.customer_phone = "9779800000000"
        cart.contact_confirmed = True
        cart.save(self.db, self.phone)

        process_customer_message(cart, "change my name to Maya Rai", self.db, self.phone, classify_items=False)
        process_customer_message(cart, "change my number to 9800000123", self.db, self.phone, classify_items=False)
        process_customer_message(cart, "change my location to Ward 6, Bijaypur, Dharan", self.db, self.phone, classify_items=False)
        cart.save(self.db, self.phone)

        saved = Cart.load(self.db, self.phone)
        profile = self.db.get_customer_profile("wa:9779800000000")
        self.assertEqual(saved.customer_name, "Maya Rai")
        self.assertEqual(saved.customer_phone, "9779800000123")
        self.assertTrue(saved.contact_confirmed)
        self.assertEqual(saved.address, "Ward 6, Bijaypur, Dharan")
        self.assertTrue(saved.address_validated)
        self.assertEqual(profile["name"], "Maya Rai")
        self.assertEqual(profile["contact_phone"], "9779800000123")
        self.assertEqual(profile["location"], "Ward 6, Bijaypur, Dharan")

    def test_customer_can_request_a_contact_edit_and_complete_it_next_turn(self):
        cart = Cart.load(self.db, self.phone)
        cart.customer_chat_id = self.phone
        cart.customer_name = "Maya Rai"
        cart.customer_phone = "9779800000000"
        cart.contact_confirmed = True
        cart.pending_question = "fulfillment"
        cart.save(self.db, self.phone)

        prompt, action = process_customer_message(cart, "change my contact number", self.db, self.phone, classify_items=False)
        self.assertIsNone(action)
        self.assertEqual(cart.pending_question, "profile_edit_contact")
        self.assertIn("number", prompt.lower())
        process_customer_message(cart, "not-a-number", self.db, self.phone, classify_items=False)
        self.assertEqual(cart.customer_phone, "9779800000000")
        self.assertEqual(cart.pending_question, "profile_edit_contact")
        process_customer_message(cart, "9800000124", self.db, self.phone, classify_items=False)
        self.assertEqual(cart.customer_phone, "9779800000124")
        self.assertTrue(cart.contact_confirmed)
        self.assertEqual(cart.pending_question, "fulfillment")

    def test_customer_profile_edits_do_not_rewrite_old_order_snapshot(self):
        cart = Cart.load(self.db, self.phone)
        cart.customer_chat_id = self.phone
        cart.items = {"Chicken Momo": 1}
        cart.customer_name = "Old Name"
        cart.customer_phone = "9779800000000"
        cart.contact_confirmed = True
        cart.delivery = "Pickup"
        cart.fulfillment_confirmed = True
        cart.address = "Ward 5, Dharan"
        cart.address_validated = True
        cart.confirmation_key = "profile-edit-order-snapshot"
        order = self.db.create_order(cart, cart.customer_phone, cart.customer_name)

        process_customer_message(cart, "change my name to New Name", self.db, self.phone, classify_items=False)
        process_customer_message(cart, "change my location to Ward 8, Dharan", self.db, self.phone, classify_items=False)

        historical = self.db.get_order(order["order_id"])
        self.assertEqual(historical["customer_name"], "Old Name")
        self.assertEqual(historical["address"], "")

    def test_profile_edit_persists_across_cart_reload_and_rejects_outside_location(self):
        chat = self.phone
        self.db.save_customer_profile(
            "wa:9779800000000", name="Maya Rai", contact_phone="9800000000",
            location="Ward 5, Bijaypur, Dharan",
        )
        with patch.object(app_module, "db", self.db), \
             patch.object(app_module, "resolved_owner_identity", new=AsyncMock(return_value=(False, "none"))), \
             patch.object(app_module, "owner_chat_ids", return_value=[]), \
             patch.object(app_module, "SHOP_OWNER_PHONE", ""), \
             patch.object(app_module, "send_text", new=AsyncMock(return_value=True)):
            asyncio.run(app_module.handle(chat, "change my location to Ward 4, Itahari"))
            profile = self.db.get_customer_profile("wa:9779800000000")
            self.assertEqual(profile["location"], "Ward 5, Bijaypur, Dharan")
            with self.db.connection() as connection:
                connection.execute("DELETE FROM customer_carts WHERE customer_key=?", ("wa:9779800000000",))
            asyncio.run(app_module.handle(chat, "menu"))

        restored = Cart.load(self.db, chat)
        self.assertEqual(restored.customer_name, "Maya Rai")
        self.assertEqual(restored.customer_phone, "9779800000000")
        self.assertEqual(restored.address, "Ward 5, Bijaypur, Dharan")
        self.assertFalse(restored.address_validated)

    def test_plate_unit_is_optional_for_item_quantity(self):
        answer = self.send("2 plate chicken momo")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.items, {"Chicken Momo": 2})
        self.assertIn("2x Chicken Momo", answer)

        self.db.save_customer_cart("wa:9779800000000", Cart().to_dict())
        answer = self.send("2 chicken momo")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.items, {"Chicken Momo": 2})
        self.assertIn("2x Chicken Momo", answer)

    def test_plate_quantity_is_preserved_when_momo_variant_needs_clarification(self):
        answer = self.send("2 plate momo")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.pending_question, "momo_variant")
        self.assertEqual(cart.pending_quantity, 2)
        self.assertIn("Kun momo", answer)

        answer = self.send("Chicken")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.items, {"Chicken Momo": 2})
        self.assertIn("2x Chicken Momo", answer)

    def test_jhol_momo_is_rejected_with_only_live_momo_alternatives(self):
        class ConfiguredMomoMenu:
            def __init__(self, repository):
                self.repository = repository

            def __getattr__(self, name):
                return getattr(self.repository, name)

            def list_products(self, include_archived=False):
                products = self.repository.list_products(include_archived=include_archived)
                products = [item for item in products if item["name"] not in {"Veg Momo"}]
                products.append({"name": "Pork Momo", "price": None, "available": True, "archived": False, "aliases": []})
                return products

        answer = self.send("Dai jhol momo cha?", repository=ConfiguredMomoMenu(self.db))
        self.assertIn("available chaina", answer.lower())
        self.assertIn("Pork Momo", answer)
        self.assertIn("Buff Momo", answer)
        self.assertIn("Chicken Momo", answer)
        self.assertNotIn("Jhol Momo available", answer)
        self.assertEqual(Cart.load(self.db, self.phone).items, {})

    def test_unavailable_momo_order_is_not_added_without_question_mark(self):
        answer = self.send("Jhol momo order gara")
        self.assertIn("available chaina", answer.lower())
        self.assertEqual(Cart.load(self.db, self.phone).items, {})

    def test_buff_momo_request_adds_to_existing_cart(self):
        self.send("2 chicken momo")
        answer = self.send("Euta buff momo add gara.")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.items, {"Chicken Momo": 2, "Buff Momo": 1})
        self.assertIn("Buff Momo", answer)

    def test_order_question_shows_existing_cart(self):
        self.add_sample_cart()
        answer = self.send("Mero order ma k k bhayo?")
        self.assertIn("2x Chicken Momo", answer)
        self.assertIn("1x Cold Drinks", answer)
        self.assertNotIn("kati chahinchha", answer.lower())

    def test_unconfigured_extra_sauce_is_saved_without_charge(self):
        self.send("2 chicken momo")
        answer = self.send("Extra sauce haldinu hai.")
        cart = Cart.load(self.db, self.phone)
        self.assertIn("shopkeeper", answer.lower())
        self.assertIn("Extra sauce haldinu hai", cart.general_note)
        self.assertEqual(cart.total(database=self.db), 360)
        self.complete_details()
        cart = Cart.load(self.db, self.phone)
        order = self.db.create_order(cart, cart.customer_phone, cart.customer_name)
        self.assertIn("Extra sauce haldinu hai", order["general_note"])
        self.assertIn("General note: Extra sauce haldinu hai.", format_owner_notification(order))

    def test_total_uses_all_existing_cart_items(self):
        self.add_sample_cart()
        answer = self.send("Total kati bhayo?")
        self.assertIn("NPR 420", answer)
        self.assertEqual(Cart.load(self.db, self.phone).items, {"Chicken Momo": 2, "Cold Drinks": 1})

    def test_checkout_starts_with_existing_cart_and_only_missing_details(self):
        self.send("2 chicken momo")
        answer = self.send("Checkout garam.")
        cart = Cart.load(self.db, self.phone)
        self.assertIn("delivery or takeaway/pickup", answer.lower())
        self.assertEqual(cart.items, {"Chicken Momo": 2})
        self.assertEqual(cart.pending_question, "fulfillment")

    def test_cheese_request_is_general_unless_configured_as_paid_addon(self):
        self.send("2 chicken momo")
        answer = self.send("Cheese pani extra haldinu.")
        cart = Cart.load(self.db, self.phone)
        self.assertIn("shopkeeper", answer.lower())
        self.assertIn("Cheese pani extra haldinu", cart.general_note)
        self.assertEqual(cart.total(database=self.db), 360)

    def test_special_request_before_item_selection_is_preserved(self):
        self.send("Please pack the order carefully.")
        cart = Cart.load(self.db, self.phone)
        self.assertIn("Please pack the order carefully", cart.general_note)

    def test_viewing_cart_after_multiple_additions_preserves_quantities_and_total(self):
        self.add_sample_cart()
        self.send("2 buff momo")
        answer = self.send("Mero cart dekhauna.")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.items, {"Chicken Momo": 2, "Cold Drinks": 1, "Buff Momo": 2})
        self.assertIn("2x Chicken Momo", answer)
        self.assertIn("1x Cold Drinks", answer)
        self.assertIn("2x Buff Momo", answer)
        self.assertIn("NPR 720", answer)

    def complete_details(self, address="Ward 5, Bijaypur, Dharan", phone_answer="yes"):
        self.send("checkout")
        self.send("delivery")
        self.send(address)
        self.send("Sita Rai")
        return self.send(phone_answer)

    def test_add_multiple_products_in_one_message(self):
        answer = self.add_sample_cart()
        cart = Cart.load(self.db, self.phone)
        self.assertIn("Chicken Momo", cart.items)
        self.assertEqual(cart.items, {"Chicken Momo": 2, "Cold Drinks": 1})
        self.assertIn("NPR 420", answer)

    def test_missing_quantity_is_clarified_without_adding_a_default_one(self):
        answer = self.send("chicken momo")
        self.assertIn("quantity kati chahinchha", answer.lower())
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.items, {})
        self.send("2 plate")
        self.assertEqual(Cart.load(self.db, self.phone).items, {"Chicken Momo": 2})

    def test_multi_product_message_clarifies_ambiguous_chowmein(self):
        answer = self.send("2 chicken momo ra 1 chowmein")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.items, {"Chicken Momo": 2})
        self.assertEqual(cart.pending_question, "chowmein_variant")
        self.assertIn("Chicken Chowmein", answer)
        self.send("Buff")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.items, {"Chicken Momo": 2, "Buff Chowmein": 1})

    def test_ask_what_is_in_cart(self):
        self.add_sample_cart()
        answer = self.send("Mero order ma k k bhayo?")
        self.assertIn("2x Chicken Momo", answer)
        self.assertIn("1x Cold Drinks", answer)

    def test_ask_for_total(self):
        self.add_sample_cart()
        answer = self.send("total kati bho?")
        self.assertIn("NPR 420", answer)

    def test_product_availability_question_does_not_add_to_cart(self):
        answer = self.send("chicken momo cha?")
        self.assertIn("available", answer.lower())
        self.assertEqual(Cart.load(self.db, self.phone).items, {})

    def test_add_another_item(self):
        self.send("2 chicken momo")
        self.send("arko euta add gara")
        self.assertEqual(Cart.load(self.db, self.phone).items["Chicken Momo"], 3)

    def test_change_item_quantity_using_generic_momo_name(self):
        self.send("2 chicken momo")
        self.send("momo 3 plate banaideu")
        self.assertEqual(Cart.load(self.db, self.phone).items["Chicken Momo"], 3)

    def test_remember_variant_and_quantity_follow_up_answers(self):
        answer = self.send("momo 2 plate banaideu")
        self.assertIn("Kun momo", answer)
        answer = self.send("Chicken")
        self.assertIn("2x Chicken Momo", answer)
        self.assertEqual(Cart.load(self.db, self.phone).items["Chicken Momo"], 2)

    def test_remove_item_without_clearing_other_items(self):
        self.add_sample_cart()
        answer = self.send("tyo coke hataideu")
        cart = Cart.load(self.db, self.phone)
        self.assertNotIn("Cold Drinks", cart.items)
        self.assertEqual(cart.items["Chicken Momo"], 2)
        self.assertIn("Chicken Momo", answer)

    def test_multiple_messages_do_not_reset_draft_before_confirmation(self):
        self.add_sample_cart()
        self.send("mero order ma k k cha?")
        self.send("total kati bho?")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.items, {"Chicken Momo": 2, "Cold Drinks": 1})
        self.assertEqual(cart.state, "adding_items")
        self.assertEqual(self.db.list_orders(), [])

    def test_cart_questions_during_checkout_preserve_pending_address(self):
        self.send("2 chicken momo")
        self.send("checkout")
        self.send("delivery")
        total_answer = self.send("total kati bho?")
        cart_answer = self.send("mero order ma k k cha?")
        cart = Cart.load(self.db, self.phone)
        self.assertIn("NPR 360", total_answer)
        self.assertIn("2x Chicken Momo", cart_answer)
        self.assertEqual(cart.pending_question, "address")
        self.assertEqual(cart.address, "")

    def test_collect_customer_name_and_alternative_contact(self):
        self.send("2 chicken momo")
        self.send("checkout")
        self.send("delivery")
        self.send("Ward 5, Bijaypur, Dharan")
        self.send("Sita Rai")
        answer = self.send("9800000123")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.customer_name, "Sita Rai")
        self.assertEqual(cart.customer_phone, "9779800000123")
        self.assertFalse(cart.contact_confirmed)
        self.assertIn("is this number correct", answer.lower())
        answer = self.send("yes")
        self.assertIn("confirm", answer.lower())

    def test_accept_dharan_delivery_address(self):
        self.send("2 chicken momo")
        answer = self.complete_details()
        cart = Cart.load(self.db, self.phone)
        self.assertTrue(cart.address_validated)
        self.assertIn("Dharan", cart.address)
        self.assertEqual(cart.state, "awaiting_customer_confirmation")
        self.assertIn("confirm", answer.lower())

    def test_area_only_is_not_accepted_as_exact_delivery_address(self):
        self.send("2 chicken momo")
        self.send("checkout")
        self.send("delivery")
        answer = self.send("Dharan")
        cart = Cart.load(self.db, self.phone)
        self.assertFalse(cart.address_validated)
        self.assertIn("landmark", answer.lower())

    def test_verified_sender_number_is_used_but_unknown_sender_is_not_invented(self):
        cart = Cart()
        process_customer_message(cart, "2 chicken momo", self.db, "9800000000@c.us")
        prompt, _ = process_customer_message(cart, "checkout", self.db, "9800000000@c.us")
        self.assertEqual(cart.customer_phone, "9779800000000")
        self.assertIn("delivery or takeaway/pickup", prompt.lower())
        other = Cart()
        process_customer_message(other, "2 chicken momo", self.db, "not-a-phone")
        name_prompt, _ = process_customer_message(other, "checkout", self.db, "not-a-phone")
        self.assertEqual(other.customer_phone, "")
        self.assertIn("delivery or takeaway/pickup", name_prompt.lower())
        process_customer_message(other, "delivery", self.db, "not-a-phone")
        process_customer_message(other, "Ward 5, Bijaypur, Dharan", self.db, "not-a-phone")
        answer, _ = process_customer_message(other, "Sita Rai", self.db, "not-a-phone")
        self.assertIn("contact phone number", answer.lower())

    def test_one_word_name_does_not_complete_customer_details(self):
        cart = Cart()
        process_customer_message(cart, "2 chicken momo", self.db, self.phone)
        process_customer_message(cart, "checkout", self.db, self.phone)
        process_customer_message(cart, "delivery", self.db, self.phone)
        process_customer_message(cart, "Ward 5, Bijaypur, Dharan", self.db, self.phone)
        answer, _ = process_customer_message(cart, "Sita", self.db, self.phone)
        self.assertIn("full name", answer.lower())
        self.assertEqual(cart.customer_name, "")

    def test_invalid_non_nepal_phone_is_not_confirmed_during_checkout(self):
        cart = Cart()
        process_customer_message(cart, "2 chicken momo", self.db, "not-a-phone")
        process_customer_message(cart, "1234567890", self.db, "not-a-phone")
        answer, _ = process_customer_message(cart, "checkout", self.db, "not-a-phone")
        self.assertEqual(cart.customer_phone, "")
        self.assertIn("delivery or takeaway/pickup", answer.lower())
        process_customer_message(cart, "pickup", self.db, "not-a-phone")
        answer, _ = process_customer_message(cart, "Sita Rai", self.db, "not-a-phone")
        self.assertEqual(cart.customer_phone, "")
        self.assertIn("contact phone number", answer.lower())

    def test_reject_outside_dharan_address(self):
        self.send("2 chicken momo")
        self.send("checkout")
        self.send("delivery")
        answer = self.send("Ward 4, Itahari")
        cart = Cart.load(self.db, self.phone)
        self.assertIn("Maaf garnuhola hajur, ahile hami Dharan bhitra matra delivery garna sakchhau.", answer)
        self.assertFalse(cart.address_validated)
        self.assertEqual(cart.state, "collecting_customer_details")
        script_answer = self.send("इटहरी, वडा ४")
        self.assertIn("Maaf garnuhola hajur, ahile hami Dharan bhitra matra delivery garna sakchhau.", script_answer)
        conflict_answer = self.send("Dharan ra Itahari")
        self.assertIn("Maaf garnuhola hajur, ahile hami Dharan bhitra matra delivery garna sakchhau.", conflict_answer)

    def test_delivery_uses_configured_service_areas(self):
        self.db.set_business_setting("service_areas", ["Dharan", "Itahari"])
        self.send("2 chicken momo")
        self.send("checkout")
        self.send("delivery")
        answer = self.send("Ward 4, Itahari")
        cart = Cart.load(self.db, self.phone)
        self.assertTrue(cart.address_validated)
        self.assertIn("full name", answer.lower())
        self.send("Sita Rai")
        answer = self.send("yes")
        self.assertIn("confirm", answer.lower())
        cart = Cart.load(self.db, self.phone)
        order = self.db.create_order(cart, cart.customer_phone, cart.customer_name)
        self.assertEqual(order["address"], "Ward 4, Itahari")

    def test_pickup_does_not_request_or_validate_an_address(self):
        self.send("2 chicken momo")
        self.send("checkout")
        answer = self.send("pickup")
        cart = Cart.load(self.db, self.phone)
        self.assertIn("full name", answer.lower())
        self.assertFalse(cart.address_validated)
        self.assertEqual(cart.pending_question, "name")

    def test_ask_city_for_ambiguous_address(self):
        self.send("2 chicken momo")
        self.send("checkout")
        self.send("delivery")
        answer = self.send("Ward 5, Bijaypur")
        self.assertIn("kun city", answer.lower())
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.pending_question, "city")
        answer = self.send("Dharan")
        self.assertTrue(Cart.load(self.db, self.phone).address_validated)
        self.assertIn("full name", answer.lower())

    def test_customer_can_cancel_draft(self):
        self.add_sample_cart()
        answer = self.send("order cancel gara")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.items, {})
        self.assertEqual(cart.state, "cancelled")
        self.assertIn("cancel", answer.lower())

    def test_pickup_is_understood_as_checkout_context(self):
        self.send("2 chicken momo")
        self.send("checkout")
        answer = self.send("pickup")
        self.assertIn("full name", answer.lower())
        answer = self.send("Sita Rai")
        self.assertIn("is this number correct", answer.lower())
        answer = self.send("yes")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.delivery, "Pickup")
        self.assertEqual(cart.state, "awaiting_customer_confirmation")
        self.assertIn("confirm", answer.lower())
        self.assertEqual(cart.address, "")
        self.assertNotIn("Address:", cart.summary(database=self.db, include_customer=True))
        answer = self.send("confirm")
        self.assertIn("Order confirmed", answer)
        self.assertEqual(self.last_order["address"], "")

    def test_changing_pickup_to_delivery_collects_address(self):
        self.send("2 chicken momo")
        self.send("checkout")
        self.send("pickup")
        self.send("Sita Rai")
        answer = self.send("delivery")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.delivery, "Delivery")
        self.assertEqual(cart.pending_question, "address")
        self.assertIn("delivery address", answer.lower())

    def test_changing_delivery_to_pickup_clears_address_requirement(self):
        self.send("2 chicken momo")
        self.send("checkout")
        self.send("delivery")
        self.send("Ward 5, Bijaypur, Dharan")
        self.send("Sita Rai")
        self.send("yes")
        answer = self.send("pickup")
        cart = Cart.load(self.db, self.phone)
        self.assertEqual(cart.delivery, "Pickup")
        self.assertEqual(cart.address, "")
        self.assertFalse(cart.address_validated)
        self.assertEqual(cart.state, "awaiting_customer_confirmation")
        self.assertIn("confirm", answer.lower())

    def test_database_requires_specific_delivery_address_but_not_pickup_address(self):
        cart = Cart()
        cart.items = {"Chicken Momo": 1}
        cart.customer_name = "Sita Rai"
        cart.customer_phone = "9779800000000"
        cart.contact_confirmed = True
        cart.delivery = "Delivery"
        cart.fulfillment_confirmed = True
        cart.address = "Dharan"
        cart.address_validated = True
        with self.assertRaisesRegex(ValueError, "specific delivery address"):
            self.db.create_order(cart, cart.customer_phone, cart.customer_name)

        cart.delivery = "Pickup"
        cart.address = ""
        cart.address_validated = False
        order = self.db.create_order(cart, cart.customer_phone, cart.customer_name)
        self.assertEqual(order["address"], "")

        cart.customer_phone = "1234567890"
        with self.assertRaisesRegex(ValueError, "contact number"):
            self.db.create_order(cart, cart.customer_phone, cart.customer_name)

    def test_explicit_confirmation_creates_dashboard_order_snapshot(self):
        self.send("2 chicken momo")
        self.complete_details()
        self.assertEqual(self.db.list_orders(), [])
        answer = self.send("confirm")
        orders = self.db.list_orders()
        self.assertEqual(len(orders), 1)
        order = self.db.get_order(orders[0]["order_id"])
        self.assertEqual(order["status"], "pending")
        self.assertEqual(order["items"][0]["name"], "Chicken Momo")
        self.assertEqual(order["items"][0]["quantity"], 2)
        self.assertEqual(order["total"], 360)
        self.assertIn(order["order_id"], answer)

    def test_cart_survives_database_reopen(self):
        self.add_sample_cart()
        restarted_db = Database(self.db_path)
        cart = Cart.load(restarted_db, self.phone)
        self.assertEqual(cart.items, {"Chicken Momo": 2, "Cold Drinks": 1})
        self.assertEqual(cart.total(database=restarted_db), 420)

    def test_duplicate_webhook_event_does_not_add_twice(self):
        event_id = "waha-message-unique-123"
        if self.db.claim_webhook(event_id):
            self.send("2 chicken momo")
        if self.db.claim_webhook(event_id):
            self.send("2 chicken momo")
        self.assertEqual(Cart.load(self.db, self.phone).items["Chicken Momo"], 2)

    def test_customizations_and_general_note_survive_cart_and_order(self):
        option = self.db.save_customization({"name": "Extra cheese", "category": "extra", "price": 30, "available": True})
        self.assertEqual(option["price"], 30)
        self.send("2 chicken momo")
        self.send("momo ma extra cheese haldinu")
        self.send("onion nahalnu hai")
        self.send("ali spicy banaidinu")
        self.send("chutney separate rakhnu")
        self.send("general note: Please pack sauce separately")
        cart = Cart.load(self.db, self.phone)
        custom = cart.item_customizations["Chicken Momo"]
        self.assertIn("Extra cheese", custom["selected_extras"])
        self.assertIn("onion", " ".join(custom["removed_ingredients"]).lower())
        self.assertIn("Extra spicy", custom["preparation_preferences"])
        self.assertIn("Pack separately", custom["packaging_preferences"])
        self.assertIn("sauce separately", cart.general_note)
        self.assertEqual(cart.total(database=self.db), 420)
        self.complete_details()
        cart = Cart.load(self.db, self.phone)
        cart.confirmation_key = "customization-test-key"
        order = self.db.create_order(cart, cart.customer_phone, cart.customer_name)
        self.assertEqual(order["total"], 420)
        self.assertEqual(order["items"][0]["selected_extras"], ["Extra cheese"])
        self.assertEqual(order["general_note"], "Please pack sauce separately")


if __name__ == "__main__":
    unittest.main()
