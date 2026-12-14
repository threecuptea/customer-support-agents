# CSA-28: Stream chat-node replies to the UI (phase A: order chat)

- **Status**: current. Phase A: the order chat. Phase B (child branch `csa-28-return-refund-stream`): the return/refund chat.
- **Jira**: CSA-28 (scope, risks and Sonya's notes are in the ticket).

## Why
The wait in a chat turn is OpenAI's own response time (CSA-27), so the total time cannot drop much. What can drop is the time until the customer sees text: the reply is shown as the LLM writes it instead of after the whole answer.

## Design
- **Endpoint**: `POST /api/support/order/continue/stream`, with the same body and RBAC as `/order/continue`, which is unchanged. The response is Server-Sent Events:
  - `delta` {text}: reply text as the LLM writes it;
  - `final`: exactly the JSON `/order/continue` returns (`GenericResponse`);
  - `error` {detail, status}.
- **Nodes are unchanged.** `order_continue_chat_node` still calls `ainvoke` on its structured LLM.
  - LangGraph's `StreamMessagesHandler` is a streaming callback, so under `graph.astream(stream_mode="messages")` the node's `ainvoke` streams by itself.
  - langchain-openai streams `json_schema` output through `beta.chat.completions.stream`, so the token pieces are raw JSON.
  - The LLM harness, `UsageRecorder` and about 15 `ainvoke`-only test fakes are untouched.
- **Streaming rule per node** (`workflows/reply_stream.py`): a `ChatStreamSpec(node, skip_if=None)` names the node whose tokens are read and, optionally, a top-level bool that must be read as false before `response` is shown.
  - `ORDER_CHAT_STREAM = ChatStreamSpec("order_continue_chat_node", skip_if="escalate")` streams `response` only once `escalate` has been read as false. An escalated turn replaces the LLM's text with `PREFIX_* + ESCALATE_MESSAGE`, so it must never be shown.
  - The code veto (`escalation_allowed`) only turns true into false. A vetoed turn shows its reply at `final`, never a wrong one.
  - `ResponseStreamer` adds each piece to the text so far and parses it with `pydantic_core.from_json(text, allow_partial="trailing-strings")`: an unfinished `response` string comes back as far as it goes (escapes, `\uXXXX` and surrogate pairs split across pieces included), and a literal such as `fal` is left out until complete, so the gate is never read early. It returns the part of `response` not yet sent. Input that is not a JSON object (the mock LLM's plain text) stops streaming; the reply still comes in `final`.
  - `chunk_text` takes only `AIMessageChunk`s of the spec's node. LangGraph also emits the finished LLM message and the node's returned messages, which would repeat the whole reply.
- **Field order**: `OrderStructuredOutput` is now `escalation_reason, escalate, order_issue_resolved, response`. Strict json_schema output follows the schema order, so the gate is known before the reply. A test checks that a spec's `skip_if` field comes before `response`.
  - `escalation_reason` must come BEFORE `escalate`. With `escalate` first, gpt-4o-mini escalated harness case OC-19 (a customer dropping a pending return) as HELP_NEW_RETURN_REFUND_REQUEST: 0/10, against 10/10 with the original order. Four orders were tried on OC-19 (gpt-4o-mini, 10 trials). Every order with `escalate` before `escalation_reason` failed 0/10, and every order with the reason first passed 10/10. Naming a reason (or null) first keeps the model from escalating without one. No prompt change was needed.
- **Service** (`services/customer_support_service.py`):
  - `_graph_run_scope` is the thread lock plus the Langfuse scope, shared by `_locked_ainvoke` (unchanged behaviour) and the new `_locked_astream`.
  - `_locked_astream` runs `astream(stream_mode=["messages", "values"], version="v2")`, ignores subgraph parts (`ns != ()`) and returns the last `values` state, i.e. what `ainvoke` returns.
  - `_run_graph(..., on_message=...)` picks the streamed run, so the flag resets and the summary scheduling are shared.
  - `_prepare_order_continue` does the checks and builds the input, for both the JSON and the stream endpoint. The checks run before the `StreamingResponse` exists, so they stay HTTP 400/401/403.
  - `_stream_chat_turn` (the chat's spec, run names, `build_final` and error message as arguments) runs the graph in its own task, kept by `app.state.graph_tasks` (strong reference, drained on shutdown). The task feeds a queue that the SSE body reads.
  - The task completes even if the client goes away. The checkpoint never keeps a question without its answer, and the summary is still scheduled.
- **SSE** (`shared/helper.py`): `sse_wrapper` (unused before) now writes named events with `Cache-Control: no-cache, no-transform` and `X-Accel-Buffering: no`.
- **Frontend** (`lib/stream-chat.ts`, `order-inquiry/page.tsx`):
  - `streamChat` reads the stream with fetch + ReadableStream; EventSource is GET-only.
  - The exchange is added at the first delta and grows with each one. `final` replaces it with the authoritative reply. `loading` (inputs and buttons disabled) lasts until `final` or `error`.
  - **Fallback** to `/order/continue` happens when the stream cannot start (network error, 404/5xx, a response that is not SSE) or when `error` arrives before any delta.
  - After a delta, or if the stream ends without `final`, the partial reply stays with an error, and the turn is **not** resent, because the backend may have saved it.
  - A 400 (expired session) is handled as before.
- **Dev proxy**: `next.config.ts` sets `compress: false` in dev only. Production has no Next server.
- **Warning filter** (`workflows/llm.py`): a streamed structured call makes Pydantic warn `PydanticSerializationUnexpectedValue(Expected none ... field_name='parsed')` on every call. It is harmless, and only that message is ignored.

## Phase B: the return/refund chat

- `POST /api/support/return_refund/chat/stream`; `final` is the `/return_refund/chat` JSON (`ReturnRefundChatResponse`, with `rr_in_process` re-read from Redis after the graph).
- `RETURN_REFUND_CHAT_STREAM = ChatStreamSpec("return_refund_chat_node")`: no `skip_if`, because the node never rewrites `response` (only the review flag can be vetoed, and the flag arrives in `final`). `ReturnRefundStructuredOutput` keeps `response` first, so no LLM harness change.
- `_prepare_return_refund_chat` (checks + graph input) and `_return_refund_chat_response` (the Redis re-read) are shared by the invoke and stream functions, as in phase A.
- `_stream_chat_turn(..., value_error_status=400)`: a `ValueError` from the node (the request is gone from Redis) is an `error` event with `status: 400`, the code `/return_refund/chat` answers; the UI handles it as a 400 instead of falling back.
- UI: the return page uses `streamChat` like the order page. The human-review notes box appears with `final`, not during the deltas.
- Langfuse: a streamed turn's traces carry an extra `stream` tag (added in `_stream_chat_turn`); the trace name, run name and `invoke_from` are the same as the non-streaming endpoint's. A streamed generation also has a time to first token (`completionStartTime`), which the Langfuse handler records only when tokens arrive one by one; non-streamed generations leave it empty.
- Chrome via the dev proxy (gpt-4.1-mini, one turn): first text 0.80 s, full reply 1.92 s, 64 DOM updates. The reply is longer than the order chat's, so streaming saves more here.

## PR review (Dec 13)

- **Renames** (the names said less than the code does since CSA-28): `BackgroundSummaries`/ `app.state.summaries` became `GraphTasks`/ `app.state.graph_tasks` in `services/graph_tasks.py`, because it also runs streamed turns and holds the thread locks; `BackgroundTasks` was not used because FastAPI has a class of that name. `SummaryDrainingTestClient` became `TaskDrainingTestClient`. `_ainvoke_graph` became `_run_graph`, because it runs `ainvoke` or `astream` (`_locked_ainvoke`/ `_locked_astream` keep their names: they do call those).
- **The hand-written partial-JSON reader was replaced** by `pydantic_core.from_json(..., allow_partial="trailing-strings")` (pydantic_core 2.46). Checked at every cut point of a reply with escapes, a surrogate pair and the gate: no errors, the gate appears only when `false` is complete, and `response` only grows. About 130 lines of state machine and its tests went away. Only `chunk_text` is tied to LangGraph; `ResponseStreamer` takes plain strings, so another framework (OpenAI SDK, Google ADK) needs only its own small chunk adapter.

## Rejected options

- **A hand-written partial-JSON state machine** (`PartialJsonReader`, the first version of this PR): correct, but pydantic_core already parses partial JSON, tested and in Rust.
- **`stream_mode=["custom", ...]` with `get_stream_writer()` in the node** (suggested in the ticket). The node would have to stream its LLM call itself (`astream` instead of `ainvoke`). That changes the harness, `UsageRecorder` and every test fake, and the node would carry transport code. The messages mode gives the same tokens with no node change.
- **Run the veto in the stream before the first delta.** This duplicates `escalation_allowed` outside the node. Gating on `escalate == false` is enough, because the veto never turns false into true.
- **Reorder `ReturnRefundStructuredOutput`.** Its `response` is never rewritten and its flag arrives in `final`, so the reorder buys nothing and risks model behaviour (phase B streams it with no gate).
- **Cancel the graph run on client disconnect.** That would leave the human message without a reply in the checkpoint.
- **Merge `_locked_ainvoke` and `_locked_astream` into one function.** It is a small gain, and the CSA-30 code stays as it was.
- **Tell the UI whether a failed turn was saved,** to avoid the rare duplicate question when the fallback re-posts after a server `error` before any text. It matches what a customer pressing Send again after a 500 does today.
- **Move the run code into new modules (`graph_run.py`, a `ChatTurn` object rewriting both chat endpoints).** It is cleaner on paper but moves the code the CSA-30 invariant describes on a stabilized app. Only the scope was extracted.

## Measurements (gpt-4.1-mini, Dec 11, off-peak)
| path | first text p50 (range) | full reply p50 |
| --- | --- | --- |
| curl to FastAPI, 8 fresh threads | 0.77 s (0.60-0.93) | 0.97 s |
| Chrome through the Next dev proxy, 1 turn | 0.80 s | 1.23 s |

- A turn right after one that triggered a summary waited ~3 s for the thread lock before its first text (the CSA-30 trade-off, not streaming).
- Langfuse (v2 observations API) still records each streamed generation with usage, `input_cache_read` and cost. `log_cache_usage` still logs, because the streamed raw message carries `usage_metadata` (`stream_usage=True`).

LLM harness after the field reorder (10 trials, threshold 80%; files `data/llm_cost/csa28_after_<model>.{json,log}`):
- gpt-4o-mini: 40/40 tests pass, every case 10/10.
- gpt-4.1-mini: every case at least 80% (lowest RR-8, 8/10, return/refund, unchanged). The one failed test is `test_return_refund_chat_node_hits_the_prompt_cache`. It is flaky: OpenAI missed the cache after warm-up, and reruns failed and passed alternately. The return/refund schema and prompt are unchanged.
- Cost and latency of `order_continue_chat_node` are unchanged in kind ($/call 0.000194 on gpt-4o-mini, 0.000520 on gpt-4.1-mini).

## Tests
- `tests/test_reply_stream.py`: the streamer at every split point, gated and ungated (also one character at a time, with `\uXXXX` and surrogates), an incomplete gate literal, keys inside strings, non-JSON and non-object input; the `skip_if` rule; that each spec names a real node and its `skip_if` field precedes `response`; `chunk_text`; the SSE format.
- `tests/test_order_continue_stream.py`: through the real graph with a streaming fake LLM (`tests/stream_fakes.py`):
  - deltas joined equal `final`;
  - `final` equals `/order/continue`'s response;
  - the turn is saved;
  - an escalated turn sends no delta;
  - a vetoed escalation shows its reply at `final`;
  - the mock LLM sends `final` only;
  - a node failure is an `error` event;
  - the checks stay HTTP 400/401.

  With a fake graph: flag resets, summary scheduling and the `v2` stream arguments; the run finishes and releases the lock when the client goes away; `_locked_astream` uses the Langfuse scope and ignores subgraph parts.
- `frontend/lib/stream-chat.test.ts`: SSE parsing (CRLF, comments, multi-line data, an unfinished event), deltas split byte by byte, every fallback rule, 400 not retried, a stream ending without `final`.
- `frontend/app/customer/order-inquiry/page.test.tsx`: the reply grows with the inputs disabled until `final`; escalation with `final` only; fallback before text; no resend after text; the question kept in the input when the stream breaks before text; 400 from the stream endpoint.

## Gotchas
- A spec's `skip_if` field must come before `response` in its output model. If it doesn't, nothing streams (text is held until the gate is read) and the reply is shown only at `final`.
- The mock LLM streams plain words, not JSON. `ResponseStreamer` stops on non-JSON input, so mock runs send `final` only.
- Tests: a plain `ainvoke` fake produces no token events. Use `tests/stream_fakes.streaming_structured_llm`, a real chat model piped into `{"raw", "parsed"}`.
- Frontend tests: `stubFetch` answers `/order/continue/stream` with 404 by default, so the older tests take the fallback path and keep their call indexes.
