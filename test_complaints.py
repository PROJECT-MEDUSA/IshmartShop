import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import app as app_module
from commerce import Cart
from database import Database


@pytest.fixture
def repository():
    with tempfile.TemporaryDirectory() as directory:
        yield Database(Path(directory) / "complaints.sqlite3")


def plan(category, summary="Owner must verify the reported issue.", order_id="", reply="Sorry hai, tapai ko concern bujhe."):
    return {
        "intent": "complaint",
        "operations": [],
        "reply": reply,
        "clarification": "",
        "complaint_category": category,
        "complaint_priority": "high",
        "complaint_summary": summary,
        "related_order_id": order_id,
    }


def configure_customer(monkeypatch, repository, proposed_plan=None, send_result=True):
    monkeypatch.setattr(app_module, "db", repository)
    monkeypatch.setattr(app_module, "resolved_owner_identity", AsyncMock(return_value=(False, "none")))
    monkeypatch.setattr(app_module, "owner_chat_ids", lambda: ["owner@c.us"])
    monkeypatch.setattr(app_module, "SHOP_OWNER_PHONE", "")
    monkeypatch.setattr(app_module, "ask_ai", lambda _text, _cart: proposed_plan or {"intent": "unknown"})
    sender = AsyncMock(return_value=send_result)
    monkeypatch.setattr(app_module, "send_text", sender)
    return sender


def send_customer(chat_id, text):
    asyncio.run(app_module.handle(chat_id, text, "Sita Rai"))
    return app_module.Cart.load(app_module.db, chat_id)


@pytest.mark.parametrize(("message", "category"), [
    ("I paid but haven't received my order", "payment"),
    ("wrong item delivered", "wrong_product"),
    ("one item is missing from my order", "missing_items"),
    ("I've been waiting for an hour", "delay"),
    ("Can I get my money back?", "refund"),
    ("I don't want to order anymore, cancel it", "cancellation"),
    ("मेरो अर्डर आएको छैन", "missing_order"),
    ("mero order aako chaina", "missing_order"),
    ("phone uthaudaina, nobody answers", "service"),
    ("khana bigriyo", "quality"),
    ("This is unacceptable, I am furious", "general"),
])
def test_multilingual_complaints_are_recorded_and_escalated(monkeypatch, repository, message, category):
    sender = configure_customer(monkeypatch, repository)
    cart = send_customer("9800000001@c.us", message)

    records = repository.list_complaints()
    assert len(records) == 1
    assert records[0]["category"] == category
    assert records[0]["customer_phone"] == "9779800000001"
    assert records[0]["owner_notification_status"] == "sent"
    assert records[0]["status"] == "OWNER_NOTIFIED"
    assert records[0]["priority"] == ("normal" if category == "cancellation" else "high")
    assert records[0]["complaint_id"] in cart.conversation_history[-1]["text"]
    owner_message = next(call.args[1] for call in sender.await_args_list if call.args[0] == "owner@c.us")
    assert "CUSTOMER COMPLAINT" in owner_message
    assert "Customer message:" in owner_message
    assert "Customer context summary:" in owner_message


def test_hallucinated_order_reference_is_not_attached_and_payment_is_not_confirmed(monkeypatch, repository):
    sender = configure_customer(
        monkeypatch, repository,
        plan(
            "payment",
            summary="Payment is confirmed and a refund was approved.",
            reply="Your payment is confirmed and the owner has been notified.",
        ),
    )
    send_customer("9800000002@c.us", "I paid but the order is missing")

    complaint = repository.list_complaints()[0]
    customer_reply = next(call.args[1] for call in sender.await_args_list if call.args[0] == "9800000002@c.us")
    assert complaint["order_id"] == ""
    assert complaint["owner_notification_status"] == "sent"
    assert complaint["summary_source"] == "fallback"
    assert complaint["summary"] == "I paid but the order is missing"
    assert "payment is confirmed" not in customer_reply.casefold()


def test_cancellation_complaint_links_owned_order_without_cancelling_it(monkeypatch, repository):
    owner_chat = "9800000014@c.us"
    order_cart = Cart()
    order_cart.items = {"Chicken Momo": 1}
    order_cart.customer_name = "Sita Rai"
    order_cart.customer_phone = "9779800000014"
    order_cart.contact_confirmed = True
    order_cart.delivery = "Pickup"
    order_cart.fulfillment_confirmed = True
    order_cart.address = "Ward 5, Dharan"
    order_cart.address_validated = True
    order_cart.customer_chat_id = owner_chat
    order_cart.confirmation_key = "owned-cancellation-test"
    order = repository.create_order(order_cart, order_cart.customer_phone, order_cart.customer_name)
    configure_customer(monkeypatch, repository, plan("cancellation", order_id=order["order_id"]))

    send_customer(owner_chat, "Please cancel my order")

    complaint = repository.list_complaints()[0]
    assert complaint["category"] == "cancellation"
    assert complaint["order_id"] == order["order_id"]
    assert repository.get_order(order["order_id"])["status"] == "pending"


def test_failed_owner_alert_is_persisted_and_customer_is_not_told_it_was_sent(monkeypatch, repository):
    sender = configure_customer(monkeypatch, repository, send_result=False)
    send_customer("9800000003@c.us", "I paid but haven't received my order")

    complaint = repository.list_complaints()[0]
    customer_reply = next(call.args[1] for call in sender.await_args_list if call.args[0] == "9800000003@c.us")
    assert complaint["status"] == "OPEN"
    assert complaint["owner_notification_status"] == "failed"
    assert complaint["owner_notification_attempts"] == 1
    assert "reach garna sakina" in customer_reply
    assert "notify gareko chhu" not in customer_reply


def test_duplicate_owner_notification_is_suppressed(monkeypatch, repository):
    sender = configure_customer(monkeypatch, repository)
    complaint = repository.create_complaint("9800000004@c.us", "9800000004", "delay", "Waiting", "Delayed order", "high")

    assert asyncio.run(app_module._notify_complaint_owner(complaint["complaint_id"])) is True
    assert asyncio.run(app_module._notify_complaint_owner(complaint["complaint_id"])) is True
    owner_sends = [call for call in sender.await_args_list if call.args[0] == "owner@c.us"]
    assert len(owner_sends) == 1


def test_stale_notification_claim_can_be_retried_after_process_failure(repository):
    complaint = repository.create_complaint("9800000008@c.us", "9800000008", "delay", "Waiting", "Delayed order", "high")
    assert repository.claim_complaint_notification(complaint["complaint_id"])
    with repository.connection() as connection:
        connection.execute(
            "UPDATE complaints SET updated_at=datetime('now', '-10 minutes') WHERE complaint_id=?",
            (complaint["complaint_id"],),
        )

    assert repository.claim_complaint_notification(complaint["complaint_id"])


def test_admin_can_retry_failed_owner_notification_without_duplicate_success(monkeypatch, repository):
    sender = configure_customer(monkeypatch, repository, send_result=False)
    send_customer("9800000009@c.us", "I paid but haven't received my order")
    complaint = repository.list_complaints()[0]
    sender.return_value = True
    monkeypatch.setattr(app_module, "verify_session_token", lambda token: token == "test-admin")
    client = TestClient(app_module.app)
    client.cookies.set("ishmart_admin", "test-admin")

    retried = client.post(f"/api/complaints/{complaint['complaint_id']}/notifications/retry", json={"kind": "owner"})
    duplicate = client.post(f"/api/complaints/{complaint['complaint_id']}/notifications/retry", json={"kind": "owner"})

    assert retried.status_code == 200
    assert retried.json()["owner_notification_status"] == "sent"
    assert duplicate.json()["owner_notification_status"] == "sent"
    assert len([call for call in sender.await_args_list if call.args[0] == "owner@c.us"]) == 2


def test_multiple_complaints_in_one_conversation_are_kept_separately(monkeypatch, repository):
    configure_customer(monkeypatch, repository)
    chat_id = "9800000010@c.us"
    send_customer(chat_id, "I've been waiting for an hour")
    send_customer(chat_id, "The food is damaged")

    records = repository.list_complaints()
    assert len(records) == 2
    assert {row["category"] for row in records} == {"delay", "quality"}
    assert all(row["customer_phone"] == "9779800000010" for row in records)


def test_routine_payment_and_address_questions_are_not_complaints():
    assert app_module._fallback_complaint("What payment methods do you accept?") is None
    assert app_module._fallback_complaint("My address is Ward 5, Dharan") is None
    assert app_module._fallback_complaint("This is unacceptable, I am furious")['complaint_priority'] == "high"


def test_owner_notification_retry_does_not_downgrade_resolved_status(monkeypatch, repository):
    configure_customer(monkeypatch, repository)
    complaint = repository.create_complaint("9800000011@c.us", "9800000011", "general", "Concern", "Review needed")
    repository.update_complaint(complaint["complaint_id"], status="RESOLVED", actor="admin")

    assert asyncio.run(app_module._notify_complaint_owner(complaint["complaint_id"])) is True
    assert repository.get_complaint(complaint["complaint_id"])["status"] == "RESOLVED"


def test_owner_must_confirm_shop_closure_and_closed_shop_blocks_new_orders(monkeypatch, repository):
    sender = configure_customer(monkeypatch, repository)

    async def identify(chat_id):
        return (chat_id == "owner@c.us", "paired" if chat_id == "owner@c.us" else "none")

    monkeypatch.setattr(app_module, "resolved_owner_identity", identify)
    asyncio.run(app_module.handle("owner@c.us", "close shop"))
    assert repository.get_business_setting("shop_open", True) is True
    asyncio.run(app_module.handle("owner@c.us", "confirm business change"))
    assert repository.get_business_setting("shop_open", True) is False

    send_customer("9800000012@c.us", "2 chicken momo")
    assert Cart.load(repository, "9800000012@c.us").items == {}
    assert repository.list_orders() == []
    assert any(event["action"] == "shop_status_changed" for event in repository.list_business_action_events())
    assert any("closed" in call.args[1].casefold() for call in sender.await_args_list)


def test_owner_confirms_exact_product_availability_change_and_audits_it(monkeypatch, repository):
    configure_customer(monkeypatch, repository)
    async def identify(_chat_id):
        return True, "paired"

    monkeypatch.setattr(app_module, "resolved_owner_identity", identify)
    product = next(item for item in repository.list_products() if item["name"] == "Chicken Momo")
    asyncio.run(app_module.handle("owner@c.us", "We're out of Chicken Momo"))
    assert next(item for item in repository.list_products() if item["id"] == product["id"])["available"] is True
    asyncio.run(app_module.handle("owner@c.us", "confirm availability"))

    updated = next(item for item in repository.list_products() if item["id"] == product["id"])
    assert updated["available"] is False
    events = repository.list_business_action_events()
    assert events[0]["action"] == "product_availability_changed"
    assert events[0]["entity"] == "Chicken Momo"


def test_owner_resolution_sends_customer_update_once_and_is_audited(monkeypatch, repository):
    sender = configure_customer(monkeypatch, repository)
    complaint = repository.create_complaint(
        "9800000005@c.us", "9800000005", "missing_items", "One momo missing", "Customer reports a missing item.", "high"
    )
    monkeypatch.setattr(app_module, "resolved_owner_identity", AsyncMock(return_value=(True, "paired")))

    send_customer("owner@c.us", f"resolve {complaint['complaint_id']} Replaced the missing item.")
    send_customer("owner@c.us", f"resolve {complaint['complaint_id']} Replaced the missing item.")

    saved = repository.get_complaint(complaint["complaint_id"])
    customer_updates = [call for call in sender.await_args_list if call.args[0] == "9800000005@c.us"]
    assert saved["status"] == "RESOLVED"
    assert saved["resolution_notes"] == "Replaced the missing item."
    assert saved["resolution_notification_status"] == "sent"
    assert len(customer_updates) == 1
    assert "marked your concern as resolved" in customer_updates[0].args[1]
    assert any(event["action"] == "status_changed" for event in saved["events"])


def test_customer_cannot_execute_owner_complaint_commands(monkeypatch, repository):
    sender = configure_customer(monkeypatch, repository)
    complaint = repository.create_complaint("9800000006@c.us", "9800000006", "general", "Concern", "Concern summary")

    send_customer("9800000006@c.us", f"resolve {complaint['complaint_id']} done")

    saved = repository.get_complaint(complaint["complaint_id"])
    assert saved["status"] == "OPEN"
    assert saved["resolution_notes"] == ""
    assert all("marked your concern as resolved" not in call.args[1] for call in sender.await_args_list)


def test_admin_can_list_open_complaints_and_record_resolution(monkeypatch, repository):
    configure_customer(monkeypatch, repository)
    complaint = repository.create_complaint("9800000007@c.us", "9800000007", "refund", "Refund requested", "Owner review needed")
    monkeypatch.setattr(app_module, "verify_session_token", lambda token: token == "test-admin")
    client = TestClient(app_module.app)
    client.cookies.set("ishmart_admin", "test-admin")

    listed = client.get("/api/complaints?status=OPEN")
    summary = client.get("/api/complaints/summary")
    updated = client.patch(f"/api/complaints/{complaint['complaint_id']}", json={
        "status": "RESOLVED", "resolution_notes": "Refund reviewed by owner.",
    })

    assert listed.status_code == 200
    assert listed.json()[0]["complaint_id"] == complaint["complaint_id"]
    assert summary.status_code == 200
    assert summary.json()["active"] == 1
    assert summary.json()["high_priority"] == 0
    assert updated.status_code == 200
    assert updated.json()["resolution_notification_status"] == "sent"
    assert repository.get_complaint(complaint["complaint_id"])["status"] == "RESOLVED"


def test_admin_shop_status_update_is_audited_and_invalid_update_is_not_partial(monkeypatch, repository):
    configure_customer(monkeypatch, repository)
    monkeypatch.setattr(app_module, "verify_session_token", lambda token: token == "test-admin")
    client = TestClient(app_module.app)
    client.cookies.set("ishmart_admin", "test-admin")
    original_areas = repository.get_business_setting("service_areas", ["Dharan"])

    invalid = client.put("/api/business-settings", json={"service_areas": ["Itahari"], "shop_open": "no"})
    saved = client.put("/api/business-settings", json={
        "service_areas": ["Dharan"], "shop_open": False,
        "shop_status_message": "Closed for today.",
    })

    assert invalid.status_code == 400
    assert repository.get_business_setting("service_areas", ["Dharan"]) == original_areas
    assert saved.status_code == 200
    assert saved.json()["shop_open"] is False
    assert saved.json()["shop_status_message"] == "Closed for today."
    assert repository.list_business_action_events()[0]["actor"] == "admin"


def test_existing_complaint_schema_migrates_summary_provenance(repository):
    complaint = repository.create_complaint(
        "9800000013@c.us", "9800000013", "general", "Concern", "Concern summary", summary_source="gemini"
    )
    with repository.connection() as connection:
        connection.execute("ALTER TABLE complaints DROP COLUMN summary_source")

    migrated = Database(repository.path)

    assert migrated.get_complaint(complaint["complaint_id"])["summary_source"] == "fallback"
