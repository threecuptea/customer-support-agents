"""CSA-28: a structured chat LLM that streams, for tests of the streaming chat endpoints.

The chat nodes' usual test fakes are plain objects with `ainvoke`, so LangGraph sees no LLM call and streams nothing.
`streaming_structured_llm` is a real LangChain chat model that writes its JSON a few characters at a time (as OpenAI's
json_schema output does), piped into the `{"raw", "parsed"}` shape of `with_structured_output(include_raw=True)`.
A node calling its `ainvoke` under `graph.astream(stream_mode="messages")` therefore streams, as in production."""
from __future__ import annotations

import json
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel


class JsonStreamingChatModel(BaseChatModel):
    content: str
    piece: int = 5

    @property
    def _llm_type(self) -> str:
        return "json-streaming-fake"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.content))])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs: Any):
        for i in range(0, len(self.content), self.piece):
            text = self.content[i:i + self.piece]
            chunk = ChatGenerationChunk(message=AIMessageChunk(content=text))
            if run_manager:
                await run_manager.on_llm_new_token(text, chunk=chunk)
            yield chunk


def streaming_structured_llm(output: BaseModel, piece: int = 5) -> Runnable:
    """Streams `output` as JSON in its model's field order; `ainvoke` returns {"raw", "parsed"}."""
    model = type(output)
    content = json.dumps(output.model_dump(mode="json"))
    return JsonStreamingChatModel(content=content, piece=piece) | RunnableLambda(
        lambda message: {"raw": message, "parsed": model.model_validate_json(message.content)})


def parse_sse(body: str) -> list[tuple[str, dict]]:
    """The (event, data) pairs of a text/event-stream body."""
    events = []
    for block in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        events.append((fields["event"], json.loads(fields["data"])))
    return events
