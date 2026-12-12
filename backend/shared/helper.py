
from __future__ import annotations
from collections.abc import AsyncIterator
from fastapi.responses import StreamingResponse
import json


def parse_interrupt_info(result) -> tuple[bool, str | None]:
    """Extract interrupt status and message from an ainvoke result."""
    if isinstance(result, dict) and result.get("__interrupt__"):
        return True, result.get("__interrupt__")[0].value
    return False, None


def sse_event(event: str, data: dict) -> str:
    """One Server-Sent Event. json.dumps escapes newlines, so `data` is always a single line."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def sse_wrapper(events: AsyncIterator[tuple[str, dict]]) -> StreamingResponse:
    """CSA-28: a `text/event-stream` response of named events (`events` yields (event name, JSON-able payload)).
    The UI reads it with fetch + ReadableStream (EventSource is GET-only). `no-transform` and `X-Accel-Buffering: no`
    stop proxies from compressing or buffering the stream."""
    async def body():
        async for event, data in events:
            yield sse_event(event, data)

    return StreamingResponse(
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
