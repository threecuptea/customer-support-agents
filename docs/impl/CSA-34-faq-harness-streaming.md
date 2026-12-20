# CSA-34: Add LLM test harness to `general_faq_llm_match_node` and add streaming if it is worthwhile

- **Status**: current. Phase A: add LLM test harness to `general_faq_llm_match_node` . Phase B: Add `stream _general_others_workflow` to customer_support_service.py and `general_support_stream` to routes/customer_support.py,
add ChatStreamSpec for general faq, modify workflows/reply_stream.py to get streaming work for general faq (skip_if is no longer a str and also when I can accept confidence_score as decisive) and also need some plumbing on UI.
  
- **Jira**: CSA-34 (Majorly Claude code's notes)

## Why?
`general_faq_llm_match_node` is different from `return_refund_chat_node` and `order_continue_chat_node`. It is a fallback node and won't be executed unless `general_faq_fuzz_match_node` cannot find the match.  However, `general_faq_llm_match_node` is still considered a chat node if the workflow does reach it. The AI model will find the answer from FAQs or find the matching section from the RETURN_POLICY. The answer could be of medium size. We want to make sure the ouput is expected and the user will see the text appear as soon as we can.  There is only STATIC PROMPT. We won't tune the prompt but we can tune the FAQs or RETURN_POLICY to prevent ambiguity.


## Implementation
### Phase A
- `general_faq_llm` now uses chat_node_llm because it answers the customer directly, like the other chat nodes. This also lets the harness's LLM_MODEL override reach it. A side effect is that it runs on CHAT_NODE_MODEL (gpt-4.1-mini): $0.000332 per call vs $0.000176 on gpt-4o-mini (baseline files).
- I added `general_issue_escalated` flag to `CustomerSupportState`. We will set `general_issue_escalated` instead of `general_issue_resolved` to True when LLM fails to generate an output with confidence_score >= .80 and triggers escalation. I also removed `general_inquiry` from `CustomerSupportState` since `general_inquiry` is the the content of HumanMessage anyway.
- I added `build_general_faq_state`, `_faq` Case and `FAQ_MATCH_CASES`: list[Case] to tests/llm_harness/cases.py. I draw most cases either from exact FAQ questions, paraphrases, return-policy questions (the prompt includes RETURN_POLICY), and off-topic questions as suggested. Paraphrases or drawing questions from answers themselves account for the majority of questions. I tried to ask real-world questions like 'Do you have any store in Los Angeles? If yes, can I return the item to one of your stores?', 'What happens if I miss the return window? Can I still return the item?', or 'Do you cover the return shipping label?' etc.
- I added `test_general_faq_llm_match_node` with `FAQ_MATCH_CASES` to tests/test_llm_chat_nodes.py.  I ran with `LLM_MODEL=gpt-4o-mini LLM_TRIALS=5 RUN_LLM_TESTS=1 uv run pytest -m llm -s` to start.  It missed `general_faq_llm_match_node` line in the `real-LLM token usage and cost (chat nodes)` terminal output. 
- I understands that there is pytest built-in `pytest_terminal_summary` in tests/conftest.py.  It will print `if USAGE.calls` has contents. `UsageRecorder` is the brilliant llm wrapper.  Its `ainvoke` wraps around `llm.ainvoke` , records start time, and end time of `llm.ainvoke` to calculate the latency.  It also parse the `raw` result from `llm.ainvoke` call, then retrieve input_tokens count, input cached count and output_tokens count.  Its `ainvoke` call will append to `USAGE.calls`.  It looks like one call, and one `UsageRecorder` per node.  That's what's I want.  `build_agent` in tests/llm_harness/harness.py is responsible to swap the llm in a chat node with `UsageRecorder` wrapper.  I added the following line to `build_agent` to add `general_faq_llm_match_node` line to terminal summary.
  
```python
agent.general_faq_llm = UsageRecorder(agent.general_faq_llm, "general_faq_llm_match_node", chat["model"])

```

- It does not take me long time to get all  `FAQ_MATCH_CASES`  passed (2 tuning).  
- `_UNIQUE` exists because the other chat nodes have per-call data, and without it the harness would cache the whole prompt and
  overstate cache hits. `general_faq_llm_match_node` has no per-call prompt: production sends the same static prompt plus the customer's short question, exactly as the harness does. So the harness cache hit rate (97–99% in csa34_before_*.json) is what production gets, not an inflated number.
- I have more trouble with existing `_oc` and `_rr` cases:
  - `OC-16` covers 'a request exists and the customer wants to return the other items; escalate' case. I like it to cover only non-pending refund requests cases and add `OC-20` covering "a 'pending' request and the customer wants to return the other items; no escalation" case and keep `_REFUND_STATUS_FACTS`.  Also I added `escalation_reason` to `expect` in `OC-16`. 
  - For a while, there is a discrepancy between the actual 'Help handle a new return for refund request of order #12462' and expected 'Help handle a new return for refund request'. I thought the 'actual' comes from ESCALATE_REASON.HELP_ANSWER_ORDER_INQUIRY (the default) and 'expected' comes from ESCALATE_REASON.HELP_NEW_RETURN_REFUND_REQUEST. I misread it. The 'actual' has exactly the same HELP_NEW_RETURN_REFUND_REQUEST prefix plus customizeed order number suffix.  Corrected it and get it passed.
  - `OC-20` got < 60% pass until I moved OTHER_ITEM_ESCALATION from the last part of `render_refund_request_facts` to embed it into each value section of `_REFUND_STATUS_FACTS` expect for the 'pending' status.  It have been working since then. That failed `test_facts_do_not_repeat_the_return_card` in tests/test_refund_request_facts.py.  Fixed it
  - `OC-13` sometimes has trouble to pass the success threshold against gpt-40-mini.  However, I did get the last round working and it seems to be stablized.
  - `RR-8` (an old issue, "rejected, not processed, customer complains: offer review but do NOT set the flag yet) does not pass the success threshold aaginst gpt-4.1-min even before I did the minor tuning. What should we do?
- I skip `test_return_refund_chat_node_hits_the_prompt_cache` in tests/test_llm_chat_nodes.py.  As we know prompt caching is the best effort.  Prompt caching hit rate varies by models too (gpt-4o-mini has higher ratee but gpt-4.1-mini has lower rate)
- I added `test_general_faq_static_prompt_reaches_openai_cache_minimum` and `test_general_faq_static_prefix_is_identical_across_questions`  to tests/test_prompt_caching.py
#### Changes after post review
- Stricter phrases for FAQ-4 and FAQ-6
```python
_faq("FAQ-4", "Return policy: miss return window -> resolved, no escalation",
         question="What happens if I miss the return window? Can I still return the item?",
         expect={"general_issue_resolved": True, "general_issue_escalated": False}, 
         must_contain=["no", "extended 5 more days"],
         must_not_contain=["yes"]),
    _faq("FAQ-6", "Any fee for returns -> resolved, no escalation",
         question="Do you charge any fee for returns?", 
         expect={"general_issue_resolved": True, "general_issue_escalated": False}, 
         must_contain=[("not charging any re-stocking fees")]),
```
- The facts rewording as suggested
```python
OTHER_ITEM_ESCALATION = ("If the customer asks to return OTHER items of "
f"this order (a further return), set `escalate` to True and `escalation_reason` to '{ESCALATE_REASON.HELP_NEW_RETURN_REFUND_REQUEST.value}': "
"further returns of this order are handled by a customer-support representative.")

_REFUND_STATUS_FACTS = {
    "wait_for_manual_review": f"The return request is currently under human review. {OTHER_ITEM_ESCALATION}",
  :
lines.append(
  :
"Answer questions about the request itself from the facts above and do NOT escalate them.")
```
I also reverted `test_facts_do_not_repeat_the_return_card` in tests/test_refund_request_facts.py
  - Reran the full LLM harness after the facts rewording and the RR-8 change (20 trials): all test cases passed 20/20 on both gpt-4o-mini and gpt-4.1-mini.
- The prompt-cache test: xfail instead of skip:
```python
@pytest.mark.xfail(reason="It's the best effort. In general, it works most of time for gpt-4o-mini but not for gpt-4.1-mini.", strict=False)
def test_return_refund_chat_node_hits_the_prompt_cache():

```   
- RR-8.  It is suggested:
  1. Reword the question so it's clearly a complaint, for example "This is unfair. I only missed the deadline by one day." The ticket's own guidance is to avoid cases near the boundary. If this passes at 80% or better on gpt-4.1-mini, the wording was the problem.
  2. If a clear complaint still fails, move request_human_review_return_refund above response so the model decides before it writes. Streaming isn't: RETURN_REFUND_CHAT_STREAM has no skip_if, so it only waits for one small boolean. Like any field reorder, rerun all the RR cases on gpt-4o-mini and gpt-4.1-mini, because it can change other answers.
  3. Only if neither works, mark RR-8 known_issue=True and write down why.
Reworded the question to a clear complaint, now 20/20; the field re-order (flag before response) was considered not needed.  

- The Phase B baseline
  Yes, I generated `csa34_before_gpt-4.1-mini.json` and `csa34_before_gpt-4o-mini.json` with `LLM_COST_OUT`. The summaries are as the followings:

============================================================================== real-LLM token usage and cost (chat nodes) ===============================================================================
node                       model          calls   avg in avg cached hit rate cached % avg out     $/call   $ total  p50 s  p90 s  max s
general_faq_llm_match_node gpt-4o-mini-2024-07-18   240     1747       1622      98%      93%      59   0.000176    0.0422   1.53   1.98   2.55
order_continue_chat_node   gpt-4o-mini-2024-07-18   400     1091          6       0%       1%      55   0.000196    0.0784   1.47   1.93   3.36
return_refund_chat_node    gpt-4o-mini-2024-07-18   300     1797       1036      95%      58%      50   0.000222    0.0665   1.35   1.79   2.20
usage summary written to ../data/llm_cost/csa34_before_gpt-4o-mini.json
======================================================================= 52 passed, 290 deselected, 1 xpassed in 402.81s (0:06:42) =======================================================================

============================================================================== real-LLM token usage and cost (chat nodes) ===============================================================================
node                       model          calls   avg in avg cached hit rate cached % avg out     $/call   $ total  p50 s  p90 s  max s
general_faq_llm_match_node gpt-4.1-mini-2025-04-14   240     1747       1523      99%      87%      56   0.000332    0.0797   1.36   1.88   3.01
order_continue_chat_node   gpt-4.1-mini-2025-04-14   400     1091          8       1%       1%      59   0.000528    0.2112   1.54   2.25  14.72
return_refund_chat_node    gpt-4.1-mini-2025-04-14   300     1797        492      34%      27%      63   0.000672    0.2016   1.45   1.96   6.03
usage summary written to ../data/llm_cost/csa34_before_gpt-4.1-mini.json
======================================================================= 52 passed, 290 deselected, 1 xfailed in 431.50s (0:07:11) =======================================================================

