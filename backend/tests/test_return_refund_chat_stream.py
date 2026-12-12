"""CSA-28 phase B: POST /api/support/return_refund/chat/stream."""
import pytest

from main import app
from models.customer_support_model import ReturnRefundStructuredOutput
from tests.background import SummaryDrainingTestClient
from tests.stream_fakes import parse_sse, streaming_structured_llm
from tests.test_customer_support_return import _start_return_refund
from workflows.customer_support import ESCALATE_MESSAGE
from workflows.reply_stream import RETURN_REFUND_CHAT_STREAM

REPLY = 'Your refund of $42.10 is "pending".\nPress Process when you are ready, or Cancel to drop it. Merci, café'
STREAM_URL = "/api/support/return_refund/chat/stream"


@pytest.fixture(scope="module")
def client():
    with SummaryDrainingTestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def use_llm(client, monkeypatch):
    """Make return_refund_chat_node's LLM a streaming fake (or any object with `ainvoke`)."""
    agent = client.app.state.support_graph.nodes[RETURN_REFUND_CHAT_STREAM.node].bound.afunc.__self__

    def use(output_or_llm):
        llm = (streaming_structured_llm(output_or_llm) if isinstance(output_or_llm, ReturnRefundStructuredOutput)
               else output_or_llm)
        monkeypatch.setattr(agent, "return_refund_llm", llm)
    return use


def _stream(client, thread_id: str, text: str = "What happens next?"):
    resp = client.post(STREAM_URL, json={"thread_id": thread_id, "user_conversation": text})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    return parse_sse(resp.text)


def test_stream_sends_deltas_then_the_same_final_as_chat(client, redis_client, use_llm):
    use_llm(ReturnRefundStructuredOutput(response=REPLY))
    thread_id, rr, _ = _start_return_refund(client)

    events = _stream(client, thread_id)
    deltas = [data["text"] for name, data in events if name == "delta"]
    assert len(deltas) > 3
    assert "".join(deltas) == REPLY
    name, final = events[-1]
    assert name == "final"
    assert final["response"] == REPLY
    assert final["request_human_review_return_refund"] is False
    assert final["rr_in_process"]["refund_request_id"] == rr.refund_request_id  # re-read from Redis after the graph

    plain = client.post("/api/support/return_refund/chat", json={"thread_id": thread_id,
                                                                  "user_conversation": "What happens next?"})
    assert plain.json() == final


def test_mock_llm_gives_final_only(client, redis_client):
    thread_id, _, _ = _start_return_refund(client)
    events = _stream(client, thread_id)
    assert [name for name, _ in events] == ["final"]
    assert ESCALATE_MESSAGE in events[-1][1]["response"]


def test_request_gone_from_redis_is_an_error_event_with_400(client, redis_client):
    thread_id, rr, _ = _start_return_refund(client)
    redis_client.delete(f"rr:{rr.refund_request_id}")
    events = _stream(client, thread_id)
    assert len(events) == 1
    name, data = events[0]
    assert name == "error" and data["status"] == 400
    assert "not found in Redis" in data["detail"]


def test_pre_checks_stay_http_errors(client, redis_client):
    thread_id, _, _ = _start_return_refund(client)
    client.post("/api/support/return_refund/cancel", json={"thread_id": thread_id})  # no request in process any more
    resp = client.post(STREAM_URL, json={"thread_id": thread_id, "user_conversation": "hi"})
    assert resp.status_code == 400
    assert "Return/ refund session not found or expired" in resp.json()["detail"]

    with SummaryDrainingTestClient(app) as anonymous:
        resp = anonymous.post(STREAM_URL, json={"thread_id": thread_id, "user_conversation": "hi"})
        assert resp.status_code in (401, 403)
