# CSA-33: Cancel a pending refund request

- **Status**: current
- **Jira**: CSA-33 ("[BACKEND][UI] Correct Refund Request 'Cancel' Handling")

## Why
On the return screen, "Cancel" after the initial decision only navigated back to the order chat. The refund request stayed
`pending` in Redis, so the order screen then showed a red "This request has not been processed yet" notice for a request
the customer believed they had canceled.

## Design
- **Status `canceled`, not a delete** (ticket option b, the owner's choice: update the status and keep a trace; historic
  records can be purged in batch). `RefundRequest.status` gains `"canceled"`; `decided_by="customer"` and `decided_date`
  (the cancel time) are set.
- **Hidden on read.** `RefundRequestRedisAdapter.retrieve_refund_request` and `retrieve_refund_requests_by_order` take
  `exclude_canceled=True` (after `csa_only`, which tests pass positionally), via one `_visible` filter. Every API and
  graph read uses the default, so:
  - the GET endpoints return `null` / `[]` for a canceled request;
  - `initial_return_refund_decision_node`'s one-CSA-request-per-order check does not see it, so the order can be
    returned again; it never adopts it either, and `retrieve_target_order_node` sets
    `order_has_refund_request=False`;
  - `_REFUND_STATUS_FACTS` needs no `canceled` entry: the order chat never sees one.

  Only tests pass `exclude_canceled=False`, to check the record was canceled rather than deleted.
- **Endpoint** `POST /api/support/return_refund/cancel` (`{thread_id}` -> `GenericResponse`).
  `invoke_return_refund_cancel_workflow` checks the thread owner, then two state-only guards that answer 400 before the
  `try`: `rr_id_in_process` must be set (the request is in process in this thread) and `rr_being_processed` must be
  False. It does not read Redis: the node's compare-and-set does, once. It invokes the graph (through `_ainvoke_graph`
  / `_locked_ainvoke`) with `support_category="return_refund"` and `proceed_to_cancel_return_refund=True`. A
  `ValueError` from the node (gone from Redis, or no longer `pending`) -> 400.
- **Graph.** `route_return_refund` checks `proceed_to_cancel_return_refund` first, because the process/ chat flags of
  the session being canceled are still in the checkpoint. `return_refund_cancel_node` does the compare-and-set
  `pending` -> `canceled` (`_update_pending_refund_request`, now shared with `return_refund_process_node`), adds a
  `ChatMessage` with source `return_refund_cancel`, and returns `blank_return_refund_state()` (also used by
  `/return_refund/init`), clearing `rr_id_in_process` and the rest of the session, plus `order_has_refund_request=False`.
  It goes to `mark_summarize_due_node`, so the cancel reaches long-term memory like a /process decision.
- **Only `pending` can be canceled.** A request in `wait_for_manual_review` is already with a CSR in Slack; the
  compare-and-set also makes a cancel and a /process (or a Slack decision) mutually exclusive.
- **Frontend.**
  - `cancelPendingReturn()` in `OrderInquiryProvider` calls the endpoint. On success it clears `refundRequest` (so the
    return screen's resume effect and the order screen's card do not pick it up again) and `greetingKnowsRequest`; on
    failure it re-reads the request, which may have left `pending` meanwhile.
  - Return screen: "Cancel" after the initial decision calls it, appends the confirmation to the order chat, and goes
    back to the order chat. The two Cancel buttons before any request exists still only navigate.
  - Exit on the return screen (`useExitFlow(canCancel)`, `ExitCancelDialog`): once the initial decision is shown and
    the request is `pending`, it asks "Cancel your pending return request before leaving?" - "Yes, cancel it and exit",
    "No, keep it and exit", "Stay". A failed cancel keeps the dialog open with the error. Before the decision (resuming
    is loading or failed) the thread has no `rr_id_in_process` yet, so Exit just leaves.
  - Exit on the order screen does NOT ask (PR review): there "Cancel" could read as canceling the order. The customer
    presses "Resume return request" (which runs `/return_refund/init`, adopting the request) and then "Cancel". Closing
    the browser cannot be caught reliably either; the red notice and the reminder in the order chat cover both cases.
  - The red notice and the pending fact name the three buttons and "Resume return request", which opens the screen they
    are on. The fact lists the three buttons first and says "Name these buttons exactly as quoted." (see Measurements).
  - Status badges (PR review) on the order screen's card and the return screen's table, by what the status asks of the
    customer: red `pending` (act now), orange `wait_for_manual_review` (watch), green approved, dark the other final
    statuses.
- **Fewer Redis reads (PR review).** Checks live in the nodes, the service keeps only state-only guards:
  - /process: `_require_refund_request_in_redis` is gone; the node's compare-and-set answers `not_found` /
    `status_mismatch` as `ValueError` -> 400. 3 reads -> 2 (the compare-and-set, the response's copy).
  - /chat: `return_refund_chat_node` raises `ValueError` (-> 400) when the request is gone, instead of replying with a
    system error. 3 -> 2.
  - /init: the one-request-per-order check moved from the service into `initial_return_refund_decision_node`, which
    already read the order's requests to adopt a pending one. No customer filter: every request of the thread's
    `target_order` is its customer's. 3 -> 2.
  - /cancel: no lookup by order and no pre-read. 2 -> 1.
- **Status-only facts (PR review).** The Return Card on screen is the focus, so the order chat's REFUND REQUEST FACTS
  no longer repeat it: each request is `Request #<id>: status '<status>'.` plus a one-line `_REFUND_STATUS_FACTS`
  sentence ("...was approved by a human reviewer."). Items, estimated refund, decided by and the reviewer's reason
  are gone (so is the quoting of reviewer text there; the long-term `human_reviews` memory still carries it, quoted).
  The section ends "do not repeat them and keep the answer short, but a pending request's button reminder above is
  never left out".


## Gotchas
- **A failed node leaves its input in the checkpoint.** LangGraph writes the input before the node runs. A cancel that
  loses the compare-and-set would leave `proceed_to_cancel_return_refund=True`, and since it is routed first, every
  later return/refund request on the thread would go to the cancel node. `_ainvoke_graph` therefore resets it with the
  summary flags in `REQUEST_FLAG_RESETS` for every request flow. Moving the Redis checks into the nodes made the same
  true of /process: a process node that raises leaves `proceed_to_process_return_refund=True`, which routes before the
  chat flag, so the next /chat would process the request. It is in `REQUEST_FLAG_RESETS` too. Both are covered by
  tests (the process one fails without the reset).
- **"Cancel" also means cancelling an ORDER** in the order chat (`HELP_CANCEL_ORDER`). The new wording says "cancel the
  return request" to keep the two apart; harness OC-19 checks the reply does not say "cancel your order".

## Rejected
- **Deleting the record** (ticket option a): leaves no trace.
- **Canceling by order when `rr_id_in_process` is 0** (the first version: after a re-login the order screen's Exit
  dialog canceled the pending request it read from Redis): replaced by "Exit on the order screen does not ask" in the
  PR review. It needed a second lookup path, a customer check and a guard against a half session after a failed
  cancel; the order screen's "Cancel" was also ambiguous.
- **`window.confirm` for the Exit prompt**: not testable in vitest and unlike the rest of the UI.
- **Resetting the cancel flag only in the init input**: a failed cancel followed by /process or /chat would still be
  routed to the cancel node.

## Measurements
LLM harness (`RUN_LLM_TESTS=1`, temperature 0, `LLM_TRIALS=10`), Dec 10 2026, with the new case OC-19 (pending request,
"I changed my mind ... What do I do?" -> mentions cancel, not "cancel your order", no escalation):

| Wording of the pending fact | gpt-4.1-mini | gpt-4o-mini |
| --- | --- | --- |
| Before CSA-33 (two buttons) | OC-17 10/10, OC-18 10/10 | - |
| Three buttons, no extra sentence | **37/40**: OC-17 (6/10 in a rerun), OC-18 (3-5/10), prompt-cache test | 40/40 |
| Three buttons + "Name the three buttons exactly as quoted." | **40/40** | 40/40 |
| PR review, "press 'Resume return request', then ..." + "Name all four buttons" | OC-14/17/18/19 40/40 | **OC-17 7/10** (OC-17 1/10, OC-18 0/10 with "Name the buttons") |
| PR review: three buttons first, "(on the return screen, opened with 'Resume return request')" | **40/40** | **40/40** |
| PR review, status-only facts + "keep the answer short and point to the card" | OC-18 7/10 | **OC-17 2/10, OC-18 0/10** |
| PR review, final: status-only facts + "...but a pending request's button reminder above is never left out" | **40/40** | **40/40** |

With Resume first, gpt-4o-mini often stopped at "press 'Resume return request' and follow the prompts". Listing the
three actions first, with Resume as where to find them, fixed it. Telling it to keep answers short then made it drop
the reminder entirely ("please check the Return Card for details and options"); the explicit exception fixed that. The full harness was run with the final wording on
both models, Dec 10 2026.

With three options gpt-4.1-mini often summarized them ("you can process, chat about, or cancel") and dropped the button
names the harness (and the customer) needs. The failed return-refund prompt-cache test is unrelated: that node's prompt
is unchanged, and it passed in the rerun.

## Tests
- `tests/test_return_refund_cancel.py`: cancel and reset; nothing works on a canceled request; only `pending`; return
  again after a cancel; after a re-login the request must be resumed first; no pending request; Redis flushed; another
  customer (403); a lost race does not hijack the next /chat; routing precedence.
- `tests/test_customer_support_return.py`: a /process that failed does not hijack the next /chat.
- `tests/test_redis_adapter.py`: canceled hidden by default, visible with `exclude_canceled=False`, cannot be decided.
- `tests/test_slack_webhook.py`: a Slack decision on a `canceled` request changes nothing.
- `tests/test_refund_request_facts.py`, `tests/test_langfuse_tracing.py`: wording and the flag reset.
- Frontend: Cancel and the Exit dialog on the return screen (Yes, No, failure + re-read + Stay, no dialog before the
  decision); the order screen exits without asking; status badge colours.
