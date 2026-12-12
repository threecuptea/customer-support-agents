"""CSA-28: POST /api/support/order/continue/stream, and the streamed graph run behind it."""
import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, ChatMessage
from langfuse.langchain import CallbackHandler

import services.customer_support_service as svc
from main import app
from models.customer_support_model import ESCALATE_REASON, CustomerContext, OrderStructuredOutput
from services.background_summaries import BackgroundSummaries
from tests.background import SummaryDrainingTestClient
from tests.stream_fakes import parse_sse, streaming_structured_llm
from workflows.customer_support import ESCALATE_MESSAGE, PREFIX_CANCEL_ORDER, ROLE_AGENT
from workflows.reply_stream import ORDER_CHAT_STREAM

REPLY = 'Your order was delivered on Oct 10. Anything "else" I can help with?\nThanks, café'
STREAM_URL = "/api/support/order/continue/stream"


@pytest.fixture(scope="module")
def auth_client():
    with SummaryDrainingTestClient(app) as client:
        resp = client.post("/api/auth", json={"email_addr": "anderson.cooper@cnn.com"})
        yield client, CustomerContext(**resp.json()[1])


@pytest.fixture()
def use_llm(auth_client, monkeypatch):
    """Make order_continue_chat_node's LLM a streaming fake that answers `output`."""
    client, _ = auth_client
    agent = client.app.state.support_graph.nodes[ORDER_CHAT_STREAM.node].bound.afunc.__self__

    def use(output_or_llm):
        llm = streaming_structured_llm(output_or_llm) if isinstance(output_or_llm, OrderStructuredOutput) else output_or_llm
        monkeypatch.setattr(agent, "order_llm_for_inquiry_chat", llm)
    return use


def _new_thread(client, customer_context, order_offset: int = 0) -> str:
    order_id = customer_context.latest_orders[0].order_id + order_offset
    resp = client.post("/api/support/order/init", json={
        "customer_context": customer_context.model_dump(mode="json"), "order_number_provided": order_id})
    return resp.json()["thread_id"]


def _stream(client, thread_id: str, text: str = "Where is my order?"):
    resp = client.post(STREAM_URL, json={"thread_id": thread_id, "user_conversation": text})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    return parse_sse(resp.text)


def _last_message(client, thread_id: str):
    snapshot = asyncio.run(client.app.state.support_graph.aget_state({"configurable": {"thread_id": thread_id}}))
    return snapshot.values["messages"][-1]


def test_stream_sends_reply_in_deltas_then_the_same_final_as_order_continue(auth_client, use_llm):
    client, customer_context = auth_client
    use_llm(OrderStructuredOutput(response=REPLY))
    thread_id = _new_thread(client, customer_context)

    events = _stream(client, thread_id)
    deltas = [data["text"] for name, data in events if name == "delta"]
    assert len(deltas) > 3
    assert "".join(deltas) == REPLY
    assert events[-1] == ("final", {"thread_id": thread_id, "response": REPLY})
    assert [name for name, _ in events].count("final") == 1

    message = _last_message(client, thread_id)
    assert isinstance(message, AIMessage) and message.content == REPLY  # the turn is saved like /order/continue's

    other_thread = _new_thread(client, customer_context)
    plain = client.post("/api/support/order/continue", json={"thread_id": other_thread,
                                                             "user_conversation": "Where is my order?"})
    assert plain.json() == {**events[-1][1], "thread_id": other_thread}


def test_escalated_turn_streams_no_llm_text(auth_client, use_llm):
    client, customer_context = auth_client
    # a pending-cancel escalation is not allowed on a delivered order, so use one that is: answer-question
    use_llm(OrderStructuredOutput(response="LLM words never shown", escalate=True,
                                  escalation_reason=ESCALATE_REASON.HELP_ANSWER_ORDER_INQUIRY))
    thread_id = _new_thread(client, customer_context)

    events = _stream(client, thread_id)
    assert [name for name, _ in events] == ["final"]
    assert ESCALATE_MESSAGE in events[-1][1]["response"]
    assert "LLM words" not in events[-1][1]["response"]
    message = _last_message(client, thread_id)
    assert isinstance(message, ChatMessage) and message.role == ROLE_AGENT


def test_vetoed_escalation_shows_the_reply_at_final(auth_client, use_llm):
    client, customer_context = auth_client
    # HELP_CANCEL_ORDER is vetoed on a delivered order: the LLM reply is the answer, but it was gated, so not streamed
    use_llm(OrderStructuredOutput(response=REPLY, escalate=True, escalation_reason=ESCALATE_REASON.HELP_CANCEL_ORDER))
    thread_id = _new_thread(client, customer_context)

    events = _stream(client, thread_id)
    assert events == [("final", {"thread_id": thread_id, "response": REPLY})]
    assert PREFIX_CANCEL_ORDER not in events[-1][1]["response"]


def test_mock_llm_gives_final_only(auth_client):
    """USE_MOCK_LLM: the mock streams plain words, not JSON, and its parsed output is None (escalation text)."""
    client, customer_context = auth_client
    thread_id = _new_thread(client, customer_context)
    events = _stream(client, thread_id)
    assert [name for name, _ in events] == ["final"]
    assert ESCALATE_MESSAGE in events[-1][1]["response"]


def test_node_failure_is_an_error_event(auth_client, use_llm):
    client, customer_context = auth_client

    class _Broken:
        async def ainvoke(self, messages):
            raise RuntimeError("LLM down")

    use_llm(_Broken())
    thread_id = _new_thread(client, customer_context)
    events = _stream(client, thread_id)
    assert events == [("error", {"detail": f"{svc.ORDER_CONTINUE_ERROR}: LLM down", "status": 500})]


def test_pre_checks_stay_http_errors(auth_client):
    client, customer_context = auth_client
    no_order_thread = _new_thread(client, customer_context, order_offset=1)  # init found no order
    resp = client.post(STREAM_URL, json={"thread_id": no_order_thread, "user_conversation": "hi"})
    assert resp.status_code == 400
    assert "session not found or expired" in resp.json()["detail"]

    with SummaryDrainingTestClient(app) as anonymous:
        resp = anonymous.post(STREAM_URL, json={"thread_id": no_order_thread, "user_conversation": "hi"})
        assert resp.status_code in (401, 403)


# ---- the streamed graph run, with a fake graph ----

class _StreamingGraph:
    """Emits two token pieces of order_continue_chat_node, a token of another node, a non-chunk message and states."""

    def __init__(self, release: asyncio.Event | None = None):
        self.calls = []
        self.release = release
        self.finished = False

    async def astream(self, graph_input, config, stream_mode, version):
        self.calls.append((graph_input, config, stream_mode, version))
        node = {"langgraph_node": ORDER_CHAT_STREAM.node}
        yield {"type": "values", "ns": (), "data": {"response": ""}}
        yield {"type": "messages", "ns": (), "data": (AIMessageChunk(content='{"escalate": false, "escalation_reason'
                                                                           '": null, "order_issue_resolved": false, '
                                                                           '"response": "Hel'), node)}
        if self.release:
            await self.release.wait()
        yield {"type": "messages", "ns": (), "data": (AIMessageChunk(content='lo"}'), node)}
        yield {"type": "messages", "ns": (), "data": (AIMessageChunk(content="x"), {"langgraph_node": "other"})}
        yield {"type": "messages", "ns": (), "data": (AIMessage(content="Hello"), node)}
        yield {"type": "values", "ns": ("sub:1",), "data": {"response": "subgraph"}}
        yield {"type": "values", "ns": (), "data": {"response": "Hello", "summarize_due": True}}
        self.finished = True


def _request(graph, langfuse=None):
    state = SimpleNamespace(support_graph=graph, langfuse=langfuse, summaries=BackgroundSummaries())
    return SimpleNamespace(app=SimpleNamespace(state=state), session={"email": "a@b.com"})


async def _final(state):
    return svc.GenericResponse(thread_id="t1", response=state["response"])


def _stream_turn(request):
    return svc._stream_chat_turn(request, {"x": 1}, {"configurable": {"thread_id": "t1"}}, spec=ORDER_CHAT_STREAM,
                                 run=svc.ORDER_CONTINUE_RUN, build_final=_final, error_msg="boom")


async def _collect(response) -> list[str]:
    return [chunk async for chunk in response.body_iterator]


def test_stream_turn_events_resets_and_summary(monkeypatch):
    scheduled = []
    monkeypatch.setattr(svc, "_background_summarize", lambda app, config, user_id: scheduled.append(config) or _noop())
    graph = _StreamingGraph()
    request = _request(graph)

    async def run():
        response = _stream_turn(request)
        chunks = await _collect(response)
        await request.app.state.summaries.drain()
        return response, chunks

    response, chunks = asyncio.run(run())
    assert response.headers["x-accel-buffering"] == "no"
    assert parse_sse("".join(chunks)) == [("delta", {"text": "Hel"}), ("delta", {"text": "lo"}),
                                          ("final", {"thread_id": "t1", "response": "Hello"})]
    graph_input, config, stream_mode, version = graph.calls[0]
    assert graph_input == {**svc.REQUEST_FLAG_RESETS, "x": 1}
    assert config == {"configurable": {"thread_id": "t1"}}
    assert (stream_mode, version) == (["messages", "values"], "v2")
    assert scheduled == [{"configurable": {"thread_id": "t1"}}]  # summarize_due in the final state


async def _noop():
    return None


def test_graph_run_finishes_when_the_client_goes_away():
    async def run():
        release = asyncio.Event()
        graph = _StreamingGraph(release)
        request = _request(graph)
        response = _stream_turn(request)
        body = response.body_iterator
        first = await body.__anext__()
        assert "Hel" in first
        assert "t1" in request.app.state.summaries._locks  # the run holds the thread lock
        await body.aclose()  # the client disconnected
        release.set()
        await request.app.state.summaries.drain()
        return graph, request

    graph, request = asyncio.run(run())
    assert graph.finished
    assert request.app.state.summaries._locks == {}  # and released it


def test_streamed_turn_is_tagged_stream_in_langfuse(monkeypatch):
    tags = []

    class _Propagate:
        def __init__(self, **kwargs):
            tags.append(kwargs["tags"])

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(svc, "propagate_attributes", _Propagate)
    monkeypatch.setattr(svc, "_background_summarize", lambda app, config, user_id: _noop())
    request = _request(_StreamingGraph(), langfuse=object())

    async def run():
        await _collect(_stream_turn(request))
        await request.app.state.summaries.drain()

    asyncio.run(run())
    assert tags == [["order_inquiry", "chat", svc.STREAM_TAG]]
    assert svc.ORDER_CONTINUE_RUN["tags"] == ["order_inquiry", "chat"]  # the shared run is not changed


def test_locked_astream_uses_the_langfuse_scope(monkeypatch):
    seen = {}

    class _Propagate:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(svc, "propagate_attributes", _Propagate)
    graph = _StreamingGraph()
    messages = []
    state = asyncio.run(svc._locked_astream(_request(graph, langfuse=object()).app, {"x": 1},
                                            {"configurable": {"thread_id": "t1"}}, run_name="order_inquiry",
                                            tags=["chat"], invoke_from="order_continue", user_id="a@b.com",
                                            on_message=lambda m, meta: messages.append(m)))
    assert state == {"response": "Hello", "summarize_due": True}  # top-level state only, not the subgraph's
    assert len(messages) == 4
    config = graph.calls[0][1]
    assert isinstance(config["callbacks"][0], CallbackHandler)
    assert config["run_name"] == "order_inquiry"
    assert seen["session_id"] == "t1" and seen["user_id"] == "a@b.com"
    assert seen["metadata"] == {"graph": "customer_support", "invoke_from": "order_continue"}
