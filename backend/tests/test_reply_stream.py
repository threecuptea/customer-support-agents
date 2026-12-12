"""CSA-28: the partial-JSON reader, the streaming rules (ChatStreamSpec) and the SSE format."""
import json

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, ChatMessage

from models.customer_support_model import ESCALATE_REASON, OrderStructuredOutput, ReturnRefundStructuredOutput
from shared.helper import sse_event
from workflows.customer_support import CustomerSupportAgent
from workflows.reply_stream import (ORDER_CHAT_STREAM, RESPONSE_FIELD, RETURN_REFUND_CHAT_STREAM, ChatStreamSpec, PartialJsonReader,
                                    ResponseStreamer, chunk_text)

# The structured output of each streamed node: its skip_if field must come before `response`.
SPEC_MODELS = {ORDER_CHAT_STREAM: OrderStructuredOutput, RETURN_REFUND_CHAT_STREAM: ReturnRefundStructuredOutput}

TRICKY = 'Line 1\nsays "hi" \\ back/slash\t tab, café, 😀 emoji, é'


def _order_json(response: str, escalate: bool = False, ascii_only: bool = False) -> str:
    return json.dumps(OrderStructuredOutput(response=response, escalate=escalate).model_dump(mode="json"),
                      ensure_ascii=ascii_only)


def _read_in_pieces(text: str, cuts: list[int]) -> str:
    reader = PartialJsonReader()
    bounds = [0, *cuts, len(text)]
    return "".join(reader.feed(text[a:b]) for a, b in zip(bounds, bounds[1:]))


@pytest.mark.parametrize("ascii_only", [False, True])  # \uXXXX escapes (incl. a surrogate pair) when True
def test_reader_decodes_response_at_every_split(ascii_only):
    text = _order_json(TRICKY, ascii_only=ascii_only)
    for cut in range(len(text) + 1):
        assert _read_in_pieces(text, [cut]) == TRICKY
    assert _read_in_pieces(text, list(range(1, len(text)))) == TRICKY  # one character at a time


def test_reader_reads_bools_and_skips_other_values():
    reader = PartialJsonReader()
    text = '{"n": 1.5, "reason": null, "other": "}", "escalate" : fal'
    assert reader.feed(text) == ""
    assert "escalate" not in reader.bools  # 'fal' is not a value yet
    assert reader.feed('se, "response": "yes"}') == "yes"
    assert reader.bools == {"escalate": False}
    assert reader.done


def test_reader_ignores_input_after_the_object():
    reader = PartialJsonReader()
    text = _order_json("once")
    assert reader.feed(text) == "once"
    assert reader.feed(text) == ""  # e.g. the whole message emitted again


def test_reader_does_not_take_a_key_inside_a_string():
    reader = PartialJsonReader()
    assert reader.feed('{"response": "\\"escalate\\": true", "escalate": false}') == '"escalate": true'
    assert reader.bools == {"escalate": False}


def test_reader_rejects_non_json_and_nested_values():
    with pytest.raises(ValueError):
        PartialJsonReader().feed("Here is a clear answer")
    with pytest.raises(ValueError):
        PartialJsonReader().feed('{"nested": {"response": "no"}}')


def _stream(spec: ChatStreamSpec, text: str, piece: int = 3) -> str:
    streamer = ResponseStreamer(spec)
    return "".join(streamer.feed(text[i:i + piece]) for i in range(0, len(text), piece))


def test_order_reply_streams_when_not_escalated():
    assert _stream(ORDER_CHAT_STREAM, _order_json(TRICKY)) == TRICKY


def test_order_reply_never_streams_when_escalated():
    assert _stream(ORDER_CHAT_STREAM, _order_json("I will escalate", escalate=True)) == ""


def test_gate_after_response_holds_the_text_until_read():
    late_false = '{"response": "held", "escalate": false}'
    late_true = '{"response": "held", "escalate": true}'
    assert _stream(ORDER_CHAT_STREAM, late_false) == "held"
    assert _stream(ORDER_CHAT_STREAM, late_true) == ""
    assert _stream(ORDER_CHAT_STREAM, '{"response": "no gate"}') == ""


def test_ungated_spec_streams_and_non_json_stops_streaming():
    always = ChatStreamSpec("any_node")
    assert _stream(always, '{"response": "ok", "request_human_review_return_refund": true}') == "ok"
    assert _stream(always, "plain mock words") == ""
    assert _stream(ORDER_CHAT_STREAM, '{"escalate": false, "x": [1], "response": "never"}') == ""


@pytest.mark.parametrize("spec", list(SPEC_MODELS))
def test_spec_matches_its_node_and_output_model(spec):
    """A skip_if field must come before `response` in the schema (strict json_schema keeps the field order), and the
    spec must name a real graph node."""
    fields = list(SPEC_MODELS[spec].model_fields)
    assert RESPONSE_FIELD in fields
    if spec.skip_if:
        assert fields.index(spec.skip_if) < fields.index(RESPONSE_FIELD)
    graph = CustomerSupportAgent(checkpointer=None, store=None).build_support_graph()
    assert spec.node in graph.nodes


def test_chunk_text_takes_only_token_pieces_of_the_spec_node():
    node = {"langgraph_node": ORDER_CHAT_STREAM.node}
    assert chunk_text(ORDER_CHAT_STREAM, AIMessageChunk(content='{"esc'), node) == '{"esc'
    assert chunk_text(ORDER_CHAT_STREAM, AIMessageChunk(content=[{"type": "text", "text": "ab"}]), node) == "ab"
    # the finished LLM message and the node's returned messages would repeat the whole reply
    assert chunk_text(ORDER_CHAT_STREAM, AIMessage(content="whole reply"), node) == ""
    assert chunk_text(ORDER_CHAT_STREAM, ChatMessage(content="escalated", role="assistant"), node) == ""
    assert chunk_text(ORDER_CHAT_STREAM, AIMessageChunk(content="x"), {"langgraph_node": "summarize_node"}) == ""


def test_sse_event_is_one_named_event():
    assert sse_event("delta", {"text": "a\nb é"}) == 'event: delta\ndata: {"text": "a\\nb é"}\n\n'


def test_escalate_reason_enum_still_serializes():
    output = OrderStructuredOutput(response="x", escalate=True, escalation_reason=ESCALATE_REASON.HELP_CANCEL_ORDER)
    assert list(json.loads(output.model_dump_json())) == ["escalation_reason", "escalate", "order_issue_resolved", "response"]
