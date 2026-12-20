import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

import app as app_module
from commerce import Cart, classify_customer_intent, classify_support_intent
from database import Database


@pytest.fixture
def repository():
    with tempfile.TemporaryDirectory() as directory:
        yield Database(Path(directory) / "support.sqlite3")


def customer_setup(monkeypatch, repository, planner=None, send_result=True):
    monkeypatch.setattr(app_module, "db", repository)
    monkeypatch.setattr(app_module, "owner_lid_cache", {})
    monkeypatch.setattr(app_module, "SHOP_OWNER_PHONE", "")
    monkeypatch.setattr(app_module, "owner_chat_ids", lambda: ["owner@c.us"])
    monkeypatch.setattr(app_module, "resolved_owner_identity", AsyncMock(return_value=(False, "none")))
    monkeypatch.setattr(app_module, "ask_ai", planner or Mock(return_value={"intent": "unknown"}))
    sender = AsyncMock(return_value=send_result)
    monkeypatch.setattr(app_module, "send_text", sender)
    return sender


def send(chat, message):
    asyncio.run(app_module.handle(chat, message, "Maya Rai"))
    return Cart.load(app_module.db, chat)


def make_order(repository, chat="9800000011@c.us", status="pending"):
    cart = Cart()
    cart.items = {"Chicken Momo": 2}
    cart.customer_name = "Maya Rai"
    cart.customer_phone = "977" + "".join(character for character in chat.split("@", 1)[0] if character.isdigit())
    cart.contact_confirmed = True
    cart.delivery = "Pickup"
    cart.fulfillment_confirmed = True
    cart.address = "Ward 5, Dharan"
    cart.address_validated = True
    cart.customer_chat_id = chat
    cart.confirmation_key = f"test-order-{status}"
    order = repository.create_order(cart, cart.customer_phone, cart.customer_name)
    if status != "pending":
        repository.update_status(order["order_id"], status)
    return repository.get_order(order["order_id"])


def test_support_intent_priority_and_languages():
    assert classify_support_intent("I paid already, where is my order?") == "complaint_payment"
    assert classify_support_intent("where is my order?") == "order_status"
    assert classify_support_intent("talk to the owner") == "human_request"
    assert classify_support_intent("recommend me something i want to eat") == "recommendation"
    assert classify_support_intent("k khane?") == "recommendation"
    assert classify_support_intent("मलाई भोक लाग्यो") == "recommendation"
    assert classify_support_intent("mero order aako chaina") == "order_status"


def test_problem_message_is_not_misclassified_as_a_product(repository):
    message = "i paid already but i didint get my order"
    assert classify_customer_intent(message, repository) == {"intent": "UNCLEAR_ITEM", "product": ""}
    assert classify_customer_intent("chicken momo order gara", repository)["product"] == "Chicken Momo"
    for bad_candidate in ("i want dragon roll order", "my dragon roll order", "paid already order", "we get order"):
        assert classify_customer_intent(bad_candidate, repository)["intent"] == "UNCLEAR_ITEM"


def test_recommendation_uses_only_available_database_products(monkeypatch, repository):
    unavailable = next(product for product in repository.list_products() if product["name"] == "Veg Momo")
    repository.save_product({**unavailable, "available": False}, unavailable["id"])
    planner = Mock(side_effect=AssertionError("rules must handle recommendation"))
    sender = customer_setup(monkeypatch, repository, planner)

    send("9800000001@c.us", "recommend me something i want to eat")

    reply = sender.await_args.args[1]
    assert "NPR" in reply
    assert "Which item" in reply
    assert "Veg Momo" not in reply
    assert planner.call_count == 0


def test_recommendation_prioritizes_best_sellers_from_last_30_days(monkeypatch, repository):
    make_order(repository)
    sender = customer_setup(monkeypatch, repository, Mock(side_effect=AssertionError("Gemini not needed")))

    send("9800000011@c.us", "k khane?")

    reply = sender.await_args.args[1]
    assert reply.index("Chicken Momo") < reply.index("Buff Momo")
    assert "Huncha" not in reply


@pytest.mark.parametrize("message", ["i want a refund", "talk to the owner"])
def test_support_requests_are_recorded_and_owner_alert_is_throttled(monkeypatch, repository, message):
    sender = customer_setup(monkeypatch, repository)
    chat = "9800000002@c.us"

    send(chat, message)
    first_reply = next(call.args[1] for call in sender.await_args_list if call.args[0] == chat)
    send(chat, "talk to the owner again")

    assert repository.support_request_count(chat) == 2
    owner_alerts = [call for call in sender.await_args_list if call.args[0] == "owner@c.us"]
    assert len(owner_alerts) == 1
    assert owner_alerts[0].args[1].startswith("SUPPORT REQUEST: Maya Rai, wa 9779800000002, latest order none, message:")
    assert "owner" in first_reply.casefold()
    assert "Order ID" in first_reply
    assert "refund" not in first_reply.casefold() or "promise refunds" in first_reply.casefold()


def test_only_payment_complaint_and_human_request_interrupt_pending_checkout(monkeypatch, repository):
    sender = customer_setup(monkeypatch, repository, Mock(side_effect=AssertionError("support/rules must answer")))
    chat = "9800000013@c.us"
    cart = Cart()
    cart.state = "collecting_customer_details"
    cart.pending_question = "name"
    cart.customer_chat_id = chat
    cart.save(repository, chat)

    send(chat, "i want a refund")
    saved = Cart.load(repository, chat)
    assert saved.pending_question == "name"
    assert repository.support_request_count(chat) == 1
    assert any(call.args[0] == chat for call in sender.await_args_list)


def test_payment_support_never_claims_payment_or_refund_and_fixes_bad_item_capture(monkeypatch, repository):
    sender = customer_setup(monkeypatch, repository, Mock(side_effect=AssertionError("support handled before Gemini")))
    chat = "9800000003@c.us"

    send(chat, "i paid already but i didint get my order")

    reply = next(call.args[1] for call in sender.await_args_list if call.args[0] == chat)
    assert repository.support_request_count(chat) == 1
    assert "order id" in reply.casefold()
    assert "verify payments" in reply.casefold()
    assert "payment received" not in reply.casefold()
    assert "NPR" not in reply


def test_support_alert_includes_latest_order_id_and_status(monkeypatch, repository):
    order = make_order(repository, chat="9800000012@c.us", status="pending")
    sender = customer_setup(monkeypatch, repository)

    send("9800000012@c.us", "i paid already but i didint get my order")

    owner_alert = next(call.args[1] for call in sender.await_args_list if call.args[0] == "owner@c.us")
    assert f"latest order {order['order_id']}/pending" in owner_alert


def test_order_status_without_order_and_with_pending_order(monkeypatch, repository):
    sender = customer_setup(monkeypatch, repository, Mock(side_effect=AssertionError("rules handle order status")))
    empty_chat = "9800000004@c.us"

    send(empty_chat, "where is my order")
    empty_reply = next(call.args[1] for call in sender.await_args_list if call.args[0] == empty_chat)
    assert "couldn't find an order" in empty_reply

    order = make_order(repository, chat="9800000005@c.us")
    send("9800000005@c.us", "where is my order")
    order_reply = next(call.args[1] for call in sender.await_args_list if call.args[0] == "9800000005@c.us")
    assert order["order_id"] in order_reply
    assert "waiting for the shop to confirm" in order_reply
    assert "2x Chicken Momo" in order_reply
    assert "NPR 360" in order_reply


def test_guarded_gemini_reply_is_sent_but_bad_price_and_order_claim_fallback(monkeypatch, repository):
    valid = {
        "intent": "reply", "items": [], "operations": [], "reply": "The momo is popular. Would you like to see the menu?",
        "needs_owner": False, "suggested_items": [],
    }
    planner = Mock(return_value=valid)
    sender = customer_setup(monkeypatch, repository, planner)
    chat = "9800000006@c.us"

    send(chat, "tell me about dinner")
    valid_reply = next(call.args[1] for call in sender.await_args_list if call.args[0] == chat)
    assert valid_reply == valid["reply"]
    assert planner.call_count == 1

    planner.return_value = {**valid, "reply": "Chicken momo is NPR 999."}
    send(chat, "something else")
    price_reply = [call.args[1] for call in sender.await_args_list if call.args[0] == chat][-1]
    assert "NPR 999" not in price_reply
    assert "menu" in price_reply.casefold()

    planner.return_value = {**valid, "reply": "Your order is confirmed."}
    send(chat, "another general question")
    order_reply = [call.args[1] for call in sender.await_args_list if call.args[0] == chat][-1]
    assert "confirmed" not in order_reply.casefold()


def test_reply_validation_rejects_bad_prices_claims_contacts_and_unknown_suggestions(repository):
    products = repository.list_products()
    base = {"reply": "Chicken momo is NPR 180.", "suggested_items": ["Chicken Momo"]}
    assert app_module.validate_ai_reply(base, products)
    assert not app_module.validate_ai_reply({**base, "reply": "Chicken momo is NPR 999."}, products)
    assert not app_module.validate_ai_reply({**base, "reply": "Your order is confirmed."}, products)
    assert not app_module.validate_ai_reply({**base, "reply": "Call me at 9800000000."}, products)
    assert not app_module.validate_ai_reply({**base, "suggested_items": ["Imaginary Roll"]}, products)


def test_needs_owner_sends_code_written_followup_and_one_alert(monkeypatch, repository):
    planner = Mock(return_value={
        "intent": "reply", "items": [], "operations": [], "reply": "The owner already called you.",
        "needs_owner": True, "suggested_items": [],
    })
    sender = customer_setup(monkeypatch, repository, planner)
    chat = "9800000007@c.us"

    send(chat, "What allergens are in the sauce?")
    reply = next(call.args[1] for call in sender.await_args_list if call.args[0] == chat)
    send(chat, "Are there discounts?")

    assert "owner" in reply.casefold()
    assert "already called" not in reply.casefold()
    assert len([call for call in sender.await_args_list if call.args[0] == "owner@c.us"]) == 1
    assert repository.support_request_count(chat) == 2


@pytest.mark.parametrize("error", [RuntimeError("offline"), asyncio.TimeoutError()])
def test_gemini_exception_and_timeout_use_fallback_ladder(monkeypatch, repository, error):
    planner = Mock(side_effect=error)
    sender = customer_setup(monkeypatch, repository, planner)
    chat = "9800000008@c.us"

    send(chat, "general question one")
    send(chat, "general question two")
    send(chat, "general question three")
    replies = [call.args[1] for call in sender.await_args_list if call.args[0] == chat]
    assert "2 buff momo" in replies[0]
    assert "Available Menu" in replies[1] or "Buff Momo" in replies[1]
    assert "Order ID" not in replies[2]
    assert repository.support_request_count(chat) == 1
    assert len([call for call in sender.await_args_list if call.args[0] == "owner@c.us"]) == 1


def test_gemini_per_customer_hourly_and_global_daily_limits(monkeypatch, repository):
    sender = customer_setup(monkeypatch, repository)
    monkeypatch.setattr(app_module, "_daily_gemini_limit", lambda: 300)
    now = datetime.now(timezone.utc)
    chat = "9800000009@c.us"
    customer_key = "9779800000009"
    for number in range(20):
        assert repository.claim_ai_call(customer_key, now=(now - timedelta(minutes=number)).isoformat(timespec="seconds"))
    planner = app_module.ask_ai
    monkeypatch.setattr(app_module, "ask_ai", Mock(side_effect=AssertionError("hourly limit must block Gemini")))

    send(chat, "unsupported question")
    assert app_module.ask_ai.call_count == 0
    assert sender.await_args.args[0] == chat
    assert repository.claim_ai_call("another-customer@c.us", daily_limit=1, now=now.isoformat(timespec="seconds")) is False
    assert planner is not None


def test_quota_database_error_uses_safe_fallback(monkeypatch, repository):
    sender = customer_setup(monkeypatch, repository, Mock(side_effect=AssertionError("Gemini must be blocked")))
    monkeypatch.setattr(repository, "claim_ai_call", Mock(side_effect=RuntimeError("sqlite unavailable")))

    send("9800000015@c.us", "an unsupported question")

    reply = sender.await_args.args[1]
    assert "2 buff momo" in reply
    assert app_module.ask_ai.call_count == 0


def test_rules_and_support_do_not_call_gemini_and_item_orders_still_work(monkeypatch, repository):
    planner = Mock(side_effect=AssertionError("Gemini must not run"))
    sender = customer_setup(monkeypatch, repository, planner)
    chat = "9800000010@c.us"

    send(chat, "2 buff momo")
    cart = Cart.load(repository, chat)
    assert cart.items == {"Buff Momo": 2}
    send(chat, "i paid already but i didint get my order")
    assert planner.call_count == 0
    assert repository.support_request_count(chat) == 1
    assert sender.await_count >= 3


def test_reply_language_and_persisted_history_trim_to_six(monkeypatch, repository):
    assert app_module.reply_language("I want to order please") == "en"
    assert app_module.reply_language("dai momo deu") == "ne"
    cart = Cart()
    for index in range(9):
        cart.remember("user", f"message {index}")
    assert len(Cart.from_dict(cart.to_dict()).conversation_history) == 6
    assert cart.to_dict()["conversation_history"][0]["text"] == "message 3"


def test_support_migration_adds_notification_state_to_existing_table(repository):
    with repository.connection() as connection:
        connection.execute("ALTER TABLE support_requests ADD COLUMN placeholder TEXT")
        connection.execute("DROP INDEX idx_support_requests_customer_created")
        connection.execute("ALTER TABLE support_requests DROP COLUMN customer_key")
        connection.execute("ALTER TABLE support_requests DROP COLUMN notification_status")
        connection.execute("ALTER TABLE support_requests DROP COLUMN notified_at")

    migrated = Database(repository.path)

    with migrated.connection() as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(support_requests)")}
    assert {"id", "chat_id", "customer_key", "message", "created_at", "notification_status", "notified_at"} <= columns
