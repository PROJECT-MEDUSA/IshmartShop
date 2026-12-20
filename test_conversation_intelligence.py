import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

import app as app_module
from commerce import Cart, apply_conversation_plan, process_customer_message
from commerce import classify_customer_intent
from database import Database


@pytest.fixture
def repository():
    with tempfile.TemporaryDirectory() as directory:
        yield Database(Path(directory) / "conversation.sqlite3")


def plan(repository, cart, intent, operations=(), reply="", clarification=""):
    return apply_conversation_plan(
        cart,
        {"intent": intent, "operations": list(operations), "reply": reply, "clarification": clarification},
        repository,
    )


def operation(action, product="", quantity=None, target="", note=""):
    return {"action": action, "product": product, "quantity": quantity, "target": target, "note": note}


def test_multiturn_add_correction_and_quantity_followup(repository):
    cart = Cart()
    plan(repository, cart, "add", [operation("add", "Buff Momo", 3)])
    assert cart.items == {"Buff Momo": 3}

    plan(repository, cart, "set_quantity", [operation("set_quantity", "Buff Momo", 2)])
    assert cart.items == {"Buff Momo": 2}

    answer, action = plan(repository, cart, "add", [operation("add", "Chicken Momo")])
    assert action is None
    assert "Chicken Momo" in answer
    assert cart.items == {"Buff Momo": 2}
    assert cart.pending_question == "item_quantity"

    answer, _ = process_customer_message(cart, "euta plate", repository)
    assert cart.items == {"Buff Momo": 2, "Chicken Momo": 1}
    assert "NPR" in answer


def test_order_all_exclusions_use_only_live_menu(repository):
    cart = Cart()
    answer, _ = plan(repository, cart, "order_all", [
        operation("exclude", "Veg Momo"),
        operation("order_all", quantity=1),
    ])
    assert "Veg Momo" not in cart.items
    assert "Veg Momo" in cart.excluded_products
    assert set(cart.items) == {product["name"] for product in repository.list_products() if product["available"] and not product["archived"]} - {"Veg Momo"}
    assert cart.total(database=repository) > 0
    assert "TOTAL:" in answer


def test_replace_and_undo_restore_previous_cart(repository):
    cart = Cart()
    plan(repository, cart, "add", [operation("add", "Chicken Momo", 3)])
    plan(repository, cart, "replace", [operation("replace", "Buff Momo", 2, target="Chicken Momo")])
    assert cart.items == {"Buff Momo": 2}

    plan(repository, cart, "undo", [operation("undo")])
    assert cart.items == {"Chicken Momo": 3}


def test_configured_extra_uses_database_price_and_unconfigured_request_is_note(repository):
    repository.save_customization({"name": "Extra Cheese", "category": "extra", "price": 35, "available": True})
    cart = Cart()
    plan(repository, cart, "add", [operation("add", "Chicken Momo", 2)])
    plan(repository, cart, "customize", [operation("add_extra", note="Extra Cheese")])
    assert cart.total(database=repository) == 430

    plan(repository, cart, "customize", [operation("customize", "Chicken Momo", note="Extra sauce, no extra charge")])
    assert cart.total(database=repository) == 430
    assert "Extra sauce" in cart.general_note or "Extra sauce" in cart.item_customizations["Chicken Momo"]["special_instructions"]


def test_unknown_or_ambiguous_plan_is_atomic_and_does_not_invent_products(repository):
    cart = Cart()
    answer, _ = plan(repository, cart, "add", [
        operation("add", "Chicken Momo", 2),
        operation("add", "Imaginary Dragon Roll", 1),
    ])
    assert cart.items == {}
    assert "menu item" in answer.lower()

    answer, _ = plan(repository, cart, "add", [operation("add", "Unlisted Jhol Momo", 1)])
    assert cart.items == {}
    assert "menu item" in answer.lower() or "momo" in answer.lower()


def test_execution_error_does_not_partially_apply_a_validated_plan(repository, monkeypatch):
    cart = Cart()
    cart.items = {"Buff Momo": 1}
    original_state = cart.to_dict()

    def fail_customizations(**_kwargs):
        raise RuntimeError("temporary repository failure")

    monkeypatch.setattr(repository, "list_customizations", fail_customizations)
    with pytest.raises(RuntimeError, match="temporary repository failure"):
        plan(repository, cart, "add", [
            operation("add", "Chicken Momo", 2),
            operation("customize", "Chicken Momo", note="Extra sauce"),
        ])

    assert cart.to_dict() == original_state


def test_availability_and_unavailable_item_answers_use_database(repository):
    chicken = next(product for product in repository.list_products() if product["name"] == "Chicken Momo")
    cart = Cart()
    available, _ = plan(repository, cart, "availability", [operation("availability", "Chicken Momo")])
    assert "Chicken Momo" in available
    assert f"NPR {chicken['price']}" in available
    assert cart.items == {}

    repository.save_product({**chicken, "available": False}, chicken["id"])
    unavailable, _ = plan(repository, cart, "add", [operation("add", "Chicken Momo", 1)])
    assert "ahile available chaina" in unavailable
    assert cart.items == {}


@pytest.mark.parametrize("text", ["What did I say earlier?", "I need some help deciding", "Could you tell me a story?"])
def test_casual_questions_are_not_classified_as_unavailable_products(repository, text):
    assert classify_customer_intent(text, repository)["intent"] != "UNAVAILABLE_ITEM"


def test_undo_and_context_survive_cart_serialization(repository):
    cart = Cart()
    cart.remember("user", "Dai buff momo deu")
    cart.remember("assistant", "Kati plate chahinchha?")
    plan(repository, cart, "add", [operation("add", "Buff Momo", 2)])
    loaded = Cart.from_dict(cart.to_dict())
    assert loaded.conversation_history == cart.conversation_history
    assert loaded.items == cart.items
    assert loaded.last_change_snapshot["items"] == {}


def test_app_persists_bounded_user_and_assistant_context(repository, monkeypatch):
    monkeypatch.setattr(app_module, "db", repository)
    monkeypatch.setattr(app_module, "owner_lid_cache", {})
    monkeypatch.setattr(app_module, "SHOP_OWNER_PHONE", "")
    monkeypatch.setattr(app_module, "send_text", AsyncMock(return_value=True))
    seen_history = []

    def fake_planner(_text, cart):
        seen_history.append(list(cart.conversation_history))
        return {"intent": "reply", "items": [], "operations": [], "reply": "Huncha hajur.", "needs_owner": False, "suggested_items": []}

    monkeypatch.setattr(app_module, "ask_ai", fake_planner)
    chat = "9800000094@c.us"
    asyncio.run(app_module.handle(chat, "I was thinking about dinner"))
    asyncio.run(app_module.handle(chat, "hmm, something warm tonight"))

    saved = Cart.load(repository, chat)
    assert seen_history[1][0] == {"role": "user", "text": "I was thinking about dinner"}
    assert seen_history[1][1] == {"role": "assistant", "text": "Huncha hajur."}
    assert saved.conversation_history[-2:] == [
        {"role": "user", "text": "hmm, something warm tonight"},
        {"role": "assistant", "text": "Huncha hajur."},
    ]


def test_ask_ai_sends_a_live_menu_prompt_when_configured(repository, monkeypatch):
    class FakeModels:
        def generate_content(self, model, contents, config):
            assert "Live menu and prices:" in contents
            assert "Chicken Momo" in contents
            return Mock(text='{"intent":"reply","items":[],"operations":[],"reply":"Namaste","needs_owner":false,"suggested_items":[],"clarification":""}')

    class FakeClient:
        models = FakeModels()

    monkeypatch.setattr(app_module, "db", repository)
    monkeypatch.setattr(app_module, "client", FakeClient())
    result = app_module.ask_ai("Namaste", Cart())

    assert result["reply"] == "Namaste"


def test_conversation_history_is_bounded_to_six_messages():
    cart = Cart()
    for number in range(20):
        cart.remember("user", f"customer {number}")
        cart.remember("assistant", f"reply {number}")
    assert len(cart.conversation_history) == 6
    assert cart.conversation_history[0]["text"] == "customer 17"
    assert cart.conversation_history[-1]["text"] == "reply 19"

def test_order_status_and_repeat_order_operations(repository):
    previous = Cart()
    previous.items = {"Buff Momo": 2}
    previous.customer_name = "Conversation Customer"
    previous.customer_phone = "9779800000095"
    previous.contact_confirmed = True
    previous.delivery = "Pickup"
    previous.fulfillment_confirmed = True
    previous.address = "Ward 5, Bijaypur, Dharan"
    previous.address_validated = True
    previous.customer_chat_id = "9800000095@c.us"
    previous.confirmation_key = "conversation-order-status-test"
    saved = repository.create_order(previous, previous.customer_phone, previous.customer_name)

    current = Cart()
    current.customer_chat_id = previous.customer_chat_id
    status, action = plan(repository, current, "order_status")
    assert action is None
    assert saved["order_id"] in status
    assert "pending" in status

    repeated, action = plan(repository, current, "repeat_order")
    assert action is None
    assert current.items == {"Buff Momo": 2}
    assert "2x Buff Momo" in repeated
