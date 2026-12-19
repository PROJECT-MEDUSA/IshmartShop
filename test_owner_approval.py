import asyncio
import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

import app as app_module
from commerce import Cart, format_owner_notification, process_customer_message
from database import Database


@pytest.fixture
def owner_db(monkeypatch):
    temp_dir = tempfile.TemporaryDirectory()
    database = Database(Path(temp_dir.name) / "owner-test.sqlite3")
    monkeypatch.setattr(app_module, "db", database)
    monkeypatch.setattr(app_module, "SHOP_OWNER_PHONE", "9705974665")
    monkeypatch.setenv("SHOP_OWNER_PHONE", "9705974665")
    monkeypatch.setenv("OWNER_PAIRING_SECRET", "test-long-owner-secret")
    monkeypatch.setattr(app_module, "owner_pairing_attempts", {})
    yield database
    temp_dir.cleanup()


def create_order(database, name="Test Customer", phone="9779800000001"):
    cart = Cart()
    process_customer_message(cart, "chicken momo 1 plate", database, "9800000001@c.us")
    cart.delivery = "Pickup"
    cart.fulfillment_confirmed = True
    cart.address = "Ward 5, Bijaypur, Dharan"
    cart.address_validated = True
    cart.customer_phone = phone
    cart.contact_confirmed = True
    cart.customer_name = name
    return database.create_order(cart, phone, name)


def run(text, chat="owner@lid"):
    return asyncio.run(app_module.handle(chat, text))


def test_owner_alert_text():
    order = {"order_id": "ISH-1", "customer_name": "Test", "customer_phone": "9779800000001", "items": [], "total": 180, "fulfillment": "Pickup", "address": "Dharan", "special_instructions": "", "general_note": ""}
    text = format_owner_notification(order)
    assert "Reply 1 to accept, 2 to reject (or: accept <id> / reject <id> reason)." in text


def test_pairing_success_wrong_secret_and_unpair(owner_db, monkeypatch):
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run("/owner wrong", "9800000005@lid")
    assert "wrong" not in send_text.await_args.args[1].lower()

    run("/owner test-long-owner-secret", "9800000005@lid")
    assert owner_db.get_business_setting("owner_chat_ids") == ["9800000005@lid"]

    run("/owner unpair", "9800000005@lid")
    assert owner_db.get_business_setting("owner_chat_ids") == []


def test_wrong_pairing_attempt_limit(owner_db, monkeypatch):
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)
    chat = "9800000006@lid"
    for _ in range(5):
        run("/owner wrong", chat)
    run("/owner wrong", chat)
    assert "15 minutes" in send_text.await_args.args[1]


def test_accept_without_id(owner_db, monkeypatch):
    order = create_order(owner_db)
    owner_db.set_business_setting("owner_chat_ids", ["9700000001@lid"])
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run("1", "9700000001@lid")

    assert owner_db.get_order(order["order_id"])["status"] == "accepted"
    assert any(call.args[1] == f"Order {order['order_id']} accepted." for call in send_text.await_args_list)


def test_accept_with_id(owner_db, monkeypatch):
    order = create_order(owner_db)
    owner_db.set_business_setting("owner_chat_ids", ["9700000002@lid"])
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run(f"accept {order['order_id']}", "9700000002@lid")

    assert owner_db.get_order(order["order_id"])["status"] == "accepted"


def test_reject_with_reason(owner_db, monkeypatch):
    order = create_order(owner_db)
    owner_db.set_business_setting("owner_chat_ids", ["9700000003@lid"])
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run(f"reject {order['order_id']} Kitchen closed", "9700000003@lid")

    updated = owner_db.get_order(order["order_id"])
    assert updated["status"] == "rejected"
    assert updated["rejection_reason"] == "Kitchen closed"


def test_several_pending_orders_ask_which_one(owner_db, monkeypatch):
    first = create_order(owner_db, "First Customer", "9779800000011")
    second = create_order(owner_db, "Second Customer", "9779800000012")
    owner_db.set_business_setting("owner_chat_ids", ["9700000004@lid"])
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run("accept", "9700000004@lid")

    text = send_text.await_args.args[1]
    assert first["order_id"] in text
    assert second["order_id"] in text
    assert owner_db.get_order(first["order_id"])["status"] == "pending"
    assert owner_db.get_order(second["order_id"])["status"] == "pending"


def test_already_handled_order(owner_db, monkeypatch):
    order = create_order(owner_db)
    owner_db.update_status(order["order_id"], "accepted")
    owner_db.set_business_setting("owner_chat_ids", ["9700000007@lid"])
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run(f"reject {order['order_id']} Kitchen closed", "9700000007@lid")

    assert send_text.await_args.args[1] == f"Order {order['order_id']} is already accepted."


def test_unknown_order(owner_db, monkeypatch):
    owner_db.set_business_setting("owner_chat_ids", ["9700000008@lid"])
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run("accept ISH-NOTFOUND", "9700000008@lid")

    assert send_text.await_args.args[1] == "Order ISH-NOTFOUND not found."


def test_non_owner_digit_uses_customer_flow(owner_db, monkeypatch):
    send_text = AsyncMock(return_value=True)
    ask_ai = Mock(return_value={"intent": "reply", "reply": "Use normal customer flow"})
    monkeypatch.setattr(app_module, "send_text", send_text)
    monkeypatch.setattr(app_module, "ask_ai", ask_ai)

    run("1", "9800000099@lid")

    ask_ai.assert_called_once()


def test_owner_other_messages_never_touch_cart_or_gemini(owner_db, monkeypatch):
    owner_db.set_business_setting("owner_chat_ids", ["9700000009@lid"])
    send_text = AsyncMock(return_value=True)
    ask_ai = Mock(side_effect=AssertionError("Gemini must not be called"))
    cart_load = Mock(side_effect=AssertionError("Cart must not be loaded"))
    monkeypatch.setattr(app_module, "send_text", send_text)
    monkeypatch.setattr(app_module, "ask_ai", ask_ai)
    monkeypatch.setattr(app_module.Cart, "load", cart_load)

    run("hello owner", "9700000009@lid")

    assert "Owner commands:" in send_text.await_args.args[1]
