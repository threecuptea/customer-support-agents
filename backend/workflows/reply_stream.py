"""CSA-28: stream a chat node's reply to the UI while the LLM is still writing it.

The chat nodes call their structured LLM with `ainvoke`, unchanged. When the graph runs under
`graph.astream(stream_mode="messages")`, LangGraph's message handler makes that call stream, and every token piece
arrives as an `AIMessageChunk` holding raw JSON text (strict json_schema output), e.g.
`{"escalation_reason": null, "escalate": false, "order_issue_resolved": false, "response": "Your order sh`.

- `ChatStreamSpec`: the streaming rule of ONE chat node: which node's tokens to read and, optionally, a boolean field
  that must be read as false before any of `response` is shown.
- `ResponseStreamer`: parses that JSON as it grows (pydantic_core's partial JSON mode) and returns the new text of
  `response`, once the spec's gate allows it.

The text streamed is a preview: the `final` event always carries the reply from the graph's final state.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from langchain_core.messages import AIMessageChunk, BaseMessage
from pydantic_core import from_json

logger = logging.getLogger(__name__)


RESPONSE_FIELD = "response"


@dataclass(frozen=True)
class ChatStreamSpec:
    node: str                    # the graph node whose LLM tokens are streamed
    skip_if: str | None = None   # a top-level bool, before `response` in the schema: stream only once it is read as false


# An escalated order turn replaces the LLM's `response` with a fixed message, so it is streamed only once `escalate`
# is known to be false. The code veto (escalation_allowed) only turns true into false, so it never makes a streamed
# reply wrong; a vetoed turn just shows its reply at `final`.
ORDER_CHAT_STREAM = ChatStreamSpec("order_continue_chat_node", skip_if="escalate")
# The return/ refund chat's `response` is never rewritten (only its review flag can be vetoed, and the flag arrives in
# `final`), so it always streams and its schema keeps `response` first.
RETURN_REFUND_CHAT_STREAM = ChatStreamSpec("return_refund_chat_node")


def chunk_text(spec: ChatStreamSpec, message: BaseMessage, metadata: dict) -> str:
    """The text of a token piece of `spec.node`'s LLM; "" for anything else. LangGraph also emits the finished LLM
    message and the node's returned messages (plain AIMessage/ ChatMessage), which would repeat the whole reply."""
    if not isinstance(message, AIMessageChunk) or metadata.get("langgraph_node") != spec.node:
        return ""
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text")


class ResponseStreamer:
    """Applies a ChatStreamSpec to the JSON pieces of one LLM call: `feed` returns the reply text that may be shown
    now. Each piece is added to the text so far, which is parsed as partial JSON (`pydantic_core.from_json` with
    `allow_partial="trailing-strings"`: an unfinished `response` string is returned as far as it goes, and a literal
    such as `fal` is left out until it is complete). Re-parsing the whole text costs little at chat-reply sizes (the
    parser is jiter, in Rust). With `skip_if`, nothing is shown until that field is read as false, then all of
    `response` so far; if it is true, nothing is. Input that is not a JSON object (e.g. the mock LLM's plain text)
    stops the streaming; the `final` event still carries the reply."""

    def __init__(self, spec: ChatStreamSpec) -> None:
        self.spec = spec
        self._json = ""
        self._sent = 0  # characters of `response` already returned
        self._stopped = False

    def feed(self, piece: str) -> str:
        if self._stopped or not piece:
            return ""
        self._json += piece
        if not self._json.strip():
            return ""
        try:
            data = from_json(self._json, allow_partial="trailing-strings")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            logger.debug("%s: stream is not a JSON object, the reply is sent at the end", self.spec.node)
            self._stopped = True
            return ""
        if self.spec.skip_if is not None and data.get(self.spec.skip_if) is not False:
            return ""  # the gate is not read yet (hold), or says not to stream
        text = data.get(RESPONSE_FIELD)
        if not isinstance(text, str):
            return ""
        new, self._sent = text[self._sent:], len(text)
        return new
