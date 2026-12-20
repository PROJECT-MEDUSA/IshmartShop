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
    monkeypatch.setattr(app_module, "SHOP_OWNER_PHONE", "9779800000000")
    monkeypatch.setenv("SHOP_OWNER_PHONE", "9779800000000")
    monkeypatch.setenv("OWNER_PAIRING_SECRET", "test-long-owner-secret")
    monkeypatch.setattr(app_module, "owner_pairing_attempts", {})
    monkeypatch.setattr(app_module, "owner_lid_cache", {})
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


def test_lid_resolved_to_owner_phone_is_remembered(owner_db, monkeypatch):
    chat = "9779800000000@lid"
    async def lookup(_chat):
        owner_db.set_business_setting("owner_chat_ids", [_chat])
        return True

    monkeypatch.setattr(app_module, "resolve_lid_owner", lookup)
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run("/whoami", chat)

    assert send_text.await_args.args[1] == "You are the shop owner."
    assert owner_db.get_business_setting("owner_chat_ids") == [chat]


def test_lid_lookup_failure_falls_back_to_customer_flow(owner_db, monkeypatch):
    chat = "9800000010@lid"
    async def lookup(_chat):
        return False

    monkeypatch.setattr(app_module, "resolve_lid_owner", lookup)
    send_text = AsyncMock(return_value=True)
    ask_ai = Mock(return_value={"intent": "reply", "reply": "Customer fallback"})
    monkeypatch.setattr(app_module, "send_text", send_text)
    monkeypatch.setattr(app_module, "ask_ai", ask_ai)

    run("random customer text", chat)

    ask_ai.assert_called_once()


@pytest.mark.parametrize("phrase", ["1", "accept", "Accept order", "approve", "ok accept", "✅", "  ACCEPT   order!!! "])
def test_each_accepted_owner_command_phrase(owner_db, monkeypatch, phrase):
    order = create_order(owner_db)
    owner_db.set_business_setting("owner_chat_ids", ["9700000011@lid"])
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run(phrase, "9700000011@lid")

    assert owner_db.get_order(order["order_id"])["status"] == "accepted"


@pytest.mark.parametrize("phrase", ["2", "reject", "Reject order", "decline", "❌", "  REJECT   ORDER!!! "])
def test_each_rejected_owner_command_phrase(owner_db, monkeypatch, phrase):
    order = create_order(owner_db)
    owner_db.set_business_setting("owner_chat_ids", ["9700000015@lid"])
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run(phrase, "9700000015@lid")

    assert owner_db.get_order(order["order_id"])["status"] == "rejected"


def test_numeric_command_can_include_order_id(owner_db, monkeypatch):
    order = create_order(owner_db)
    owner_db.set_business_setting("owner_chat_ids", ["9700000016@lid"])
    monkeypatch.setattr(app_module, "send_text", AsyncMock(return_value=True))

    run(f"1 {order['order_id']}!!!", "9700000016@lid")

    assert owner_db.get_order(order["order_id"])["status"] == "accepted"


def test_whoami_owner_and_customer(owner_db, monkeypatch):
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    owner_db.set_business_setting("owner_chat_ids", ["9700000012@lid"])
    run("/whoami", "9700000012@lid")
    assert send_text.await_args.args[1] == "You are the shop owner."

    run("/whoami", "9800000012@lid")
    assert send_text.await_args.args[1] == "You are a customer."


@pytest.mark.parametrize("phrase", ["accept", "accept order", "reject", "reject order"])
def test_unpaired_owner_command_hint(owner_db, monkeypatch, phrase):
    chat = "9800000013@lid"
    async def lookup(_chat):
        return False

    monkeypatch.setattr(app_module, "resolve_lid_owner", lookup)
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run(phrase, chat)

    assert send_text.await_args.args[1] == "Owner commands only work from the paired owner phone. Owners: send /owner <secret> to pair."


def test_unpaired_command_does_not_override_pending_checkout_question(owner_db, monkeypatch):
    chat = "9800000017@lid"
    cart = Cart()
    process_customer_message(cart, "2 chicken momo", owner_db, chat)
    process_customer_message(cart, "checkout", owner_db, chat)
    cart.save(owner_db, chat)
    monkeypatch.setattr(app_module, "resolve_lid_owner", AsyncMock(return_value=False))
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run("accept", chat)

    assert "delivery ki pickup" in send_text.await_args.args[1].lower()


def test_lid_resolution_uses_waha_api_and_remembers_owner(owner_db, monkeypatch):
    chat = "9779800000000@lid"
    calls = []

    class Response:
        status_code = 200

        def json(self):
            return {"phone": "+977 9800000000"}

    class MockClient:
        def __init__(self, timeout):
            assert timeout == 10

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, headers):
            calls.append((url, headers))
            return Response()

    monkeypatch.setattr(app_module.httpx, "AsyncClient", MockClient)
    monkeypatch.setattr(app_module, "WAHA_SESSION", "test-session")
    monkeypatch.setattr(app_module, "WAHA_KEY", "test-api-key")
    send_text = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "send_text", send_text)

    run("/whoami", chat)
    run("accept", chat)

    assert calls == [("http://localhost:3000/api/test-session/lids/9779800000000", {"X-Api-Key": "test-api-key"})]
    assert owner_db.get_business_setting("owner_chat_ids") == [chat]
    assert send_text.await_args_list[0].args[1] == "You are the shop owner."


def test_lid_lookup_failure_is_cached_and_falls_back_to_customer(owner_db, monkeypatch):
    chat = "9800000018@lid"
    calls = []

    class Response:
        status_code = 404

    class MockClient:
        def __init__(self, timeout):
            assert timeout == 10

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, headers):
            calls.append(url)
            return Response()

    monkeypatch.setattr(app_module.httpx, "AsyncClient", MockClient)
    monkeypatch.setattr(app_module, "WAHA_SESSION", "test-session")
    send_text = AsyncMock(return_value=True)
    ask_ai = Mock(return_value={"intent": "reply", "reply": "Customer flow"})
    monkeypatch.setattr(app_module, "send_text", send_text)
    monkeypatch.setattr(app_module, "ask_ai", ask_ai)

    run("hello", chat)
    run("another message", chat)

    assert calls == ["http://localhost:3000/api/test-session/lids/9800000018"]
    assert ask_ai.call_count == 2
    assert send_text.await_args_list[-1].args[1] == "Customer flow"


def test_incoming_debug_line_masks_chat_id_and_message(owner_db, monkeypatch, capsys):
    chat = "980000001234@lid"
    owner_db.set_business_setting("owner_chat_ids", [chat])
    monkeypatch.setattr(app_module, "send_text", AsyncMock(return_value=True))

    run("/owner test-long-owner-secret", chat)

    output = capsys.readouterr().out.strip().splitlines()
    assert output == ["message path=rules sender=1234@lid"]


def test_customer_sending_1_during_quantity_question(owner_db, monkeypatch):
    chat = "9800000014@lid"
    async def lookup(_chat):
        return False

    monkeypatch.setattr(app_module, "resolve_lid_owner", lookup)
    send_text = AsyncMock(return_value=True)
    ask_ai = Mock(side_effect=AssertionError("Gemini must not handle quantity answer"))
    monkeypatch.setattr(app_module, "send_text", send_text)
    monkeypatch.setattr(app_module, "ask_ai", ask_ai)

    run("chicken momo", chat)
    run("1", chat)

    cart = Cart.load(owner_db, chat)
    assert cart.items.get("Chicken Momo") == 1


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
