"""CSA-28: stream a chat node's reply to the UI while the LLM is still writing it.

The chat nodes call their structured LLM with `ainvoke`, unchanged. When the graph runs under
`graph.astream(stream_mode="messages")`, LangGraph's message handler makes that call stream, and every token piece
arrives as an `AIMessageChunk` holding raw JSON text (strict json_schema output), e.g.
`{"escalation_reason": null, "escalate": false, "order_issue_resolved": false, "response": "Your order sh`.

- `ChatStreamSpec`: the streaming rule of ONE chat node: which node's tokens to read and, optionally, a boolean field
  that must be read as false before any of `response` is shown.
- `PartialJsonReader`: reads that JSON a piece at a time and returns the newly decoded text of `response`.
- `ResponseStreamer`: applies a spec's gate to the reader's output.

The text streamed is a preview: the `final` event always carries the reply from the graph's final state.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from langchain_core.messages import AIMessageChunk, BaseMessage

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


_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_WS = " \t\r\n"


class PartialJsonReader:
    """Reads ONE flat JSON object a piece at a time (a piece may end anywhere, even inside an escape).
    `feed` returns the newly decoded text of the top-level string field `text_field`; `bools` holds the top-level
    true/false fields read so far; `done` is set at the object's closing brace and later input is ignored.
    Raises ValueError on input that is not JSON, and on a nested object/ array value: the chat schemas are flat, so
    one means something unexpected, and streaming just stops (the reply still comes in `final`)."""

    def __init__(self, text_field: str = RESPONSE_FIELD) -> None:
        self.text_field = text_field
        self.bools: dict[str, bool] = {}
        self.done = False
        self._state = "start"
        self._key = ""            # the top-level key whose value is being read
        self._buf: list[str] = []  # the key or literal being read
        self._escape = False
        self._unicode: str | None = None  # hex digits of a \uXXXX escape
        self._high: int | None = None     # a high surrogate waiting for its low half

    def feed(self, piece: str) -> str:
        out: list[str] = []
        for c in piece:
            if self.done:
                break
            self._step(c, out)
        return "".join(out)

    def _step(self, c: str, out: list[str]) -> None:
        state = self._state
        if state == "string":
            text, closed = self._string_char(c)
            if self._key == self.text_field:
                out.append(text)
            if closed:
                self._state = "after_value"
        elif state == "key":
            text, closed = self._string_char(c)
            self._buf.append(text)
            if closed:
                self._key, self._buf = "".join(self._buf), []
                self._state = "colon"
        elif state == "literal":
            if c in _WS or c in ",}":
                self._end_literal()
                self._state = "after_value"
                self._step(c, out)
            else:
                self._buf.append(c)
        elif c in _WS:
            return
        elif state == "start":
            self._expect(c, "{", "key_or_end")
        elif state == "key_or_end":
            if c == "}":
                self.done = True
            else:
                self._expect(c, '"', "key")
        elif state == "key_after_comma":
            self._expect(c, '"', "key")
        elif state == "colon":
            self._expect(c, ":", "value")
        elif state == "value":
            if c == '"':
                self._state = "string"
            elif c in "{[":
                raise ValueError("nested values are not read")
            else:
                self._state, self._buf = "literal", [c]
        elif state == "after_value":
            if c == "}":
                self.done = True
            else:
                self._expect(c, ",", "key_after_comma")

    def _expect(self, c: str, wanted: str, next_state: str) -> None:
        if c != wanted:
            raise ValueError(f"unexpected {c!r} in state {self._state}")
        self._state = next_state

    def _end_literal(self) -> None:
        literal = "".join(self._buf)
        self._buf = []
        if literal in ("true", "false"):
            self.bools[self._key] = literal == "true"

    def _string_char(self, c: str) -> tuple[str, bool]:
        """One character inside a string: (decoded text, string closed)."""
        if self._unicode is not None:
            self._unicode += c
            if len(self._unicode) < 4:
                return "", False
            code = int(self._unicode, 16)
            self._unicode = None
            return self._code_point(code), False
        if self._escape:
            self._escape = False
            if c == "u":
                self._unicode = ""
                return "", False
            if c not in _ESCAPES:
                raise ValueError(f"bad escape \\{c}")
            return self._pending_high() + _ESCAPES[c], False
        if c == "\\":
            self._escape = True
            return "", False
        if c == '"':
            return self._pending_high(), True
        return self._pending_high() + c, False

    def _code_point(self, code: int) -> str:
        if 0xD800 <= code <= 0xDBFF:
            text = self._pending_high()
            self._high = code
            return text
        if 0xDC00 <= code <= 0xDFFF:
            if self._high is None:
                return "�"
            high, self._high = self._high, None
            return chr(0x10000 + ((high - 0xD800) << 10) + (code - 0xDC00))
        return self._pending_high() + chr(code)

    def _pending_high(self) -> str:
        """A high surrogate not followed by its low half is not text: emit the replacement character."""
        if self._high is None:
            return ""
        self._high = None
        return "�"


class ResponseStreamer:
    """Applies a ChatStreamSpec to the JSON pieces of one LLM call: `feed` returns the reply text that may be shown
    now. Text read before the gate field is held, and dropped if the gate says not to stream. Input that is not JSON
    (e.g. the mock LLM's plain text) stops the streaming; the `final` event still carries the reply."""

    def __init__(self, spec: ChatStreamSpec) -> None:
        self.spec = spec
        self._reader = PartialJsonReader()
        self._held: list[str] = []
        self._stopped = False

    def feed(self, piece: str) -> str:
        if self._stopped or not piece:
            return ""
        try:
            text = self._reader.feed(piece)
        except ValueError:
            logger.debug("%s: stream is not JSON, the reply is sent at the end", self.spec.node)
            self._stopped = True
            return ""
        if self.spec.skip_if is None:
            return text
        skip = self._reader.bools.get(self.spec.skip_if)
        if skip is None:
            self._held.append(text)
            return ""
        held, self._held = "".join(self._held), []
        return "" if skip else held + text
