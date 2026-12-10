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
  - the one-CSA-request-per-order check in `/return_refund/init` does not see it, so the order can be returned again;
  - `initial_return_refund_decision_node` never adopts it, and `retrieve_target_order_node` sets
    `order_has_refund_request=False`;
  - `_REFUND_STATUS_FACTS` needs no `canceled` entry: the order chat never sees one.

  Only tests pass `exclude_canceled=False`, to check the record was canceled rather than deleted.
- **Endpoint** `POST /api/support/return_refund/cancel` (`{thread_id}` -> `GenericResponse`).
  `invoke_return_refund_cancel_workflow` resolves the request (`_resolve_pending_refund_request`), all guards answering
  400 before the `try`:
  - the thread's `rr_id_in_process`, or, when it is 0, the customer's `pending` request of the thread's `target_order`
    (`find_pending_refund_request`, shared with the init node's adoption). Redis is the source of truth: after a
    re-login the thread is new, but the order screen shows the pending request it read from Redis, and its Exit dialog
    must be able to cancel it;
  - it must belong to the signed-in customer and be `pending`.

  It invokes the graph (through `_ainvoke_graph` / `_locked_ainvoke`) with `support_category="return_refund"`,
  `rr_id_in_process` and `proceed_to_cancel_return_refund=True`. A `ValueError` from the node (lost race) -> 400.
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
  - Exit on both order-inquiry screens (`useExitFlow`, `ExitCancelDialog`): with a `pending` request it asks "Cancel your
    pending return request before leaving?" - "Yes, cancel it and exit", "No, keep it and exit", "Stay". A failed cancel
    keeps the dialog open with the error. Closing the browser cannot be caught reliably; the red notice and the
    reminder in the order chat cover that case.
  - The red notice and the pending fact now name all three buttons. The fact ends with "Name the three buttons exactly
    as quoted." (see Measurements).

## Gotchas
- **A failed node leaves its input in the checkpoint.** LangGraph writes the input before the node runs. A cancel that
  loses the compare-and-set would leave `proceed_to_cancel_return_refund=True`, and since it is routed first, every
  later return/refund request on the thread would go to the cancel node. `_ainvoke_graph` therefore resets it with the
  summary flags in `REQUEST_FLAG_RESETS` for every request flow. The same failure in a re-login thread leaves
  `rr_id_in_process` set without a decision, so the /process and /chat guards also require
  `initial_return_refund_decision`. Both are covered by tests.
- **"Cancel" also means cancelling an ORDER** in the order chat (`HELP_CANCEL_ORDER`). The new wording says "cancel the
  return request" to keep the two apart; harness OC-19 checks the reply does not say "cancel your order".

## Rejected
- **Deleting the record** (ticket option a): leaves no trace.
- **Rejecting the cancel when `rr_id_in_process` is 0**: breaks Exit after a re-login.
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

With three options gpt-4.1-mini often summarized them ("you can process, chat about, or cancel") and dropped the button
names the harness (and the customer) needs. The failed return-refund prompt-cache test is unrelated: that node's prompt
is unchanged, and it passed in the rerun.

## Tests
- `tests/test_return_refund_cancel.py`: cancel and reset; nothing works on a canceled request; only `pending`; return
  again after a cancel; cancel after a re-login; no pending request; Redis flushed; another customer (403); a lost race
  does not hijack the next /chat; a failed cancel after re-login leaves no half session; routing precedence.
- `tests/test_redis_adapter.py`: canceled hidden by default, visible with `exclude_canceled=False`, cannot be decided.
- `tests/test_slack_webhook.py`: a Slack decision on a `canceled` request changes nothing.
- `tests/test_refund_request_facts.py`, `tests/test_langfuse_tracing.py`: wording and the flag reset.
- Frontend: Cancel and the Exit dialog on both screens, including failures and the re-read after a failed cancel.
