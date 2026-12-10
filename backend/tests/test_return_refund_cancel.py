"""CSA-33: the customer cancels a `pending` refund request (the 'Cancel' button after the initial decision, or
'Yes' on the Exit prompt). The record stays in Redis with status `canceled`; every API/ graph read hides it."""
import pytest

from main import app
from models.customer_support_model import CustomerContext, RefundRequest
from tests.background import SummaryDrainingTestClient
from tests.test_customer_support_return import _start_return_refund
from workflows.customer_support import CustomerSupportAgent, RETURN_REFUND_CANCELED_MESSAGE

CANCEL = "/api/support/return_refund/cancel"


@pytest.fixture(scope="module")
def client():
    with SummaryDrainingTestClient(app) as test_client:
        yield test_client


def _raw(redis_client, rr_id: int) -> RefundRequest:
    """The stored record, bypassing the adapter's read filters."""
    return RefundRequest.model_validate_json(redis_client.get(f"rr:{rr_id}"))


def _state(client, thread_id: str) -> dict:
    graph = client.app.state.support_graph
    return client.portal.call(graph.aget_state, {"configurable": {"thread_id": thread_id}}).values


def test_cancel_marks_the_request_canceled_and_resets_the_session(client, redis_client):
    thread_id, rr, order_id = _start_return_refund(client)
    resp = client.post(CANCEL, json={"thread_id": thread_id})
    assert resp.status_code == 200
    assert resp.json() == {"thread_id": thread_id, "response": RETURN_REFUND_CANCELED_MESSAGE}

    stored = _raw(redis_client, rr.refund_request_id)
    assert stored.status == "canceled"
    assert stored.decided_by == "customer" and stored.decided_date is not None
    # Hidden from every API read
    assert client.get(f"/api/support/return_refund/{rr.refund_request_id}").json() is None
    assert client.get(f"/api/support/return_refund/by_order/{order_id}").json() == []

    state = _state(client, thread_id)
    assert state["rr_id_in_process"] == 0
    assert state["initial_return_refund_decision"] is None
    assert state["proceed_to_cancel_return_refund"] is False
    assert state["order_has_refund_request"] is False


def test_nothing_else_works_on_a_canceled_request(client, redis_client):
    thread_id, rr, _ = _start_return_refund(client)
    assert client.post(CANCEL, json={"thread_id": thread_id}).status_code == 200
    # The thread no longer has a request in process, and Redis has no pending one for the order any more
    assert client.post(CANCEL, json={"thread_id": thread_id}).status_code == 400
    assert client.post("/api/support/return_refund/process",
                       json={"thread_id": thread_id, "turn_off_slack_integration_for_test": True}).status_code == 400
    assert client.post("/api/support/return_refund/chat",
                       json={"thread_id": thread_id, "user_conversation": "hello?"}).status_code == 400
    assert _raw(redis_client, rr.refund_request_id).status == "canceled"


def test_only_a_pending_request_can_be_canceled(client, redis_client):
    thread_id, rr, _ = _start_return_refund(client)
    assert client.post("/api/support/return_refund/process",
                       json={"thread_id": thread_id, "turn_off_slack_integration_for_test": True}).status_code == 200
    processed_status = _raw(redis_client, rr.refund_request_id).status
    assert processed_status != "pending"
    resp = client.post(CANCEL, json={"thread_id": thread_id})
    assert resp.status_code == 400
    assert "not been processed" in resp.json()["detail"]
    assert _raw(redis_client, rr.refund_request_id).status == processed_status


def test_the_order_can_be_returned_again_after_a_cancel(client, redis_client):
    thread_id, rr, _ = _start_return_refund(client)
    assert client.post(CANCEL, json={"thread_id": thread_id}).status_code == 200
    # Not blocked by "one CSA refund request per order", and a canceled request is never adopted: a new one is created
    _, new_rr, order_id = _start_return_refund(client)
    assert new_rr.refund_request_id != rr.refund_request_id and new_rr.status == "pending"
    assert [r["refund_request_id"] for r in client.get(f"/api/support/return_refund/by_order/{order_id}").json()] == [new_rr.refund_request_id]


def test_cancel_after_re_login_uses_the_pending_request_in_redis(client, redis_client):
    """Exit without canceling, re-login: the new thread has no rr_id_in_process, but the order screen shows the
    pending request from Redis, and the Exit prompt can cancel it."""
    _, rr, order_id = _start_return_refund(client)
    resp = client.post("/api/auth", json={"email_addr": "manu.raju@cnn.com"})
    context = CustomerContext(**resp.json()[1])
    new_thread = client.post("/api/support/order/init", json={"customer_context": context.model_dump(mode="json"),
                                                              "order_number_provided": order_id}).json()["thread_id"]
    assert _state(client, new_thread).get("rr_id_in_process", 0) == 0
    assert client.post(CANCEL, json={"thread_id": new_thread}).status_code == 200
    assert _raw(redis_client, rr.refund_request_id).status == "canceled"


def test_cancel_without_any_pending_request_is_400(client, redis_client):
    resp = client.post("/api/auth", json={"email_addr": "manu.raju@cnn.com"})
    context = CustomerContext(**resp.json()[1])
    thread_id = client.post("/api/support/order/init", json={"customer_context": context.model_dump(mode="json"),
                            "order_number_provided": context.latest_orders[0].order_id}).json()["thread_id"]
    assert client.post(CANCEL, json={"thread_id": thread_id}).status_code == 400


def test_cancel_is_400_when_the_request_vanished_from_redis(client, redis_client):
    thread_id, rr, _ = _start_return_refund(client)
    redis_client.delete(f"rr:{rr.refund_request_id}")
    assert client.post(CANCEL, json={"thread_id": thread_id}).status_code == 400


def test_another_customer_cannot_cancel(client, redis_client):
    thread_id, rr, _ = _start_return_refund(client, "manu.raju@cnn.com")
    assert client.post("/api/auth", json={"email_addr": "pamela.brown@cnn.com"}).status_code == 200
    assert client.post(CANCEL, json={"thread_id": thread_id}).status_code == 403
    assert _raw(redis_client, rr.refund_request_id).status == "pending"


def test_a_cancel_that_lost_the_race_does_not_hijack_the_next_request(client, redis_client, monkeypatch):
    """The request left `pending` between the service guard and the node's compare-and-set. The cancel answers 400,
    and the cancel flag it left in the checkpoint must not route the next /chat to the cancel node."""
    thread_id, rr, _ = _start_return_refund(client)
    adapter = client.app.state.redis_adapter
    real_cas = adapter.update_refund_request_if_status

    async def lost_race(rr_id, expected_status, updater):
        return "status_mismatch", _raw(redis_client, rr_id).model_copy(update={"status": "auto_approve"})

    monkeypatch.setattr(adapter, "update_refund_request_if_status", lost_race)
    resp = client.post(CANCEL, json={"thread_id": thread_id})
    assert resp.status_code == 400 and "can no longer be canceled" in resp.json()["detail"]
    assert _state(client, thread_id)["proceed_to_cancel_return_refund"] is True  # left behind by the failed run

    monkeypatch.setattr(adapter, "update_refund_request_if_status", real_cas)
    resp = client.post("/api/support/return_refund/chat", json={"thread_id": thread_id, "user_conversation": "hello?"})
    assert resp.status_code == 200
    assert resp.json()["response"] != RETURN_REFUND_CANCELED_MESSAGE
    assert _raw(redis_client, rr.refund_request_id).status == "pending"


def test_a_failed_cancel_after_re_login_leaves_no_half_session(client, redis_client, monkeypatch):
    """The failed cancel's input put an id in a thread that never had a decision: /process and /chat still answer 400."""
    _, rr, order_id = _start_return_refund(client)
    context = CustomerContext(**client.post("/api/auth", json={"email_addr": "manu.raju@cnn.com"}).json()[1])
    new_thread = client.post("/api/support/order/init", json={"customer_context": context.model_dump(mode="json"),
                                                              "order_number_provided": order_id}).json()["thread_id"]
    adapter = client.app.state.redis_adapter

    async def lost_race(rr_id, expected_status, updater):
        return "status_mismatch", _raw(redis_client, rr_id)

    monkeypatch.setattr(adapter, "update_refund_request_if_status", lost_race)
    assert client.post(CANCEL, json={"thread_id": new_thread}).status_code == 400
    assert _state(client, new_thread)["rr_id_in_process"] == rr.refund_request_id
    assert client.post("/api/support/return_refund/process",
                       json={"thread_id": new_thread, "turn_off_slack_integration_for_test": True}).status_code == 400
    assert client.post("/api/support/return_refund/chat",
                       json={"thread_id": new_thread, "user_conversation": "hello?"}).status_code == 400


@pytest.mark.parametrize("flags", [
    {"initial_return_refund_decision": None},
    {"initial_return_refund_decision": object(), "proceed_to_process_return_refund": True},
    {"initial_return_refund_decision": object(), "desire_to_chat_return_refund": True},
])
def test_cancel_flag_wins_the_return_refund_routing(flags):
    agent = CustomerSupportAgent(checkpointer=None, store=None)
    assert agent.route_return_refund({**flags, "proceed_to_cancel_return_refund": True}) == "return_refund_cancel"
