# CSA-34: Add LLM test harness to `general_faq_llm_match_node` and add streaming if it is worthwhile

- **Status**: current. Phase A: add LLM test harness to `general_faq_llm_match_node` . Phase B: Add `stream _general_others_workflow` to customer_support_service.py and `general_support_stream` to routes/customer_support.py,
add ChatStreamSpec for general faq, modify workflows/reply_stream.py to get streaming work for general faq (skip_if is no longer a str and also when I can accept confidence_score as decisive) and also need some plumbing on UI.
  
- **Jira**: CSA-34 (Majorly Claude code's notes)

## Why?
`general_faq_llm_match_node` is different from `return_refund_chat_node` and `order_continue_chat_node`. It is a fallback node and won't be executed unless `general_faq_fuzz_match_node` cannot find the match.  However, `general_faq_llm_match_node` is still considered a chat node if the workflow does reach it. The AI model will find the answer from FAQs or find the matching section from the RETURN_POLICY. The answer could be of medium size. We want to make sure the ouput is expected and the user will see the text appear as soon as we can.  There is only STATIC PROMPT. We won't tune the prompt but we can tune the FAQs or RETURN_POLICY to prevent ambiguity.


## Implementation
- `general_faq_llm` is one of chat_node_llm now
- I added `general_issue_escalated` flag to `CustomerSupportState`. We will set `general_issue_escalated` instead of `general_issue_resolved` to True when LLM fails to generate an output with confidence_score >= .80 and triggers escalation. I also removed `general_inquiry` from `CustomerSupportState` since `general_inquiry` is the the content of HumanMessage anyway.
- I added `build_general_faq_state`, `_faq` Case and `FAQ_MATCH_CASES`: list[Case] to  tests/llm_harness/cases.py. I draw most cases either from exact FAQ questions, paraphrases, return-policy questions (the prompt includes RETURN_POLICY), and off-topic questions as suggested. Paraphrases or drawing questions from answers themselves account for the majority of questions. I tried to ask real-world questions like 'Do you have any store in Los Angeles? If yes, can I return the item to one of your stores?', 'What happens if I miss the return window? Can I still return the item?', or 'Do you cover the return shipping label?' etc.
- I added `test_general_faq_llm_match_node` with `FAQ_MATCH_CASES` to tests/test_llm_chat_nodes.py.  I ran with `LLM_MODEL=gpt-4o-mini LLM_TRIALS=5 RUN_LLM_TESTS=1 uv run pytest -m llm -s` to start.  It missed `general_faq_llm_match_node` line in the `real-LLM token usage and cost (chat nodes)` terminal output. 
- I understands that there is pytest built-in `pytest_terminal_summary` in tests/conftest.py.  It will print `if USAGE.calls` has contents. `UsageRecorder` is the brilliant llm wrapper.  Its `ainvoke` wraps around `llm.ainvoke` , records start time, and end time of `llm.ainvoke` to calculate the latency.  It also parse the `raw` result from `llm.ainvoke` call, then retrieve input_tokens count, input cached count and output_tokens count.  Its `ainvoke` call will append to `USAGE.calls`.  It looks like one call, and one `UsageRecorder` per node.  That's what's I want.  `build_agent` in tests/llm_harness/harness.py is responsible to swap the llm in a chat node with `UsageRecorder` wrapper.  I added the following line to `build_agent` to add `general_faq_llm_match_node` line to terminal summary.
  
```python
agent.general_faq_llm = UsageRecorder(agent.general_faq_llm, "general_faq_llm_match_node", chat["model"])

```

- It does not take me long time to get all  `FAQ_MATCH_CASES`  passed (2 tuning).  
- I cannot use `_UNIQUE` in `general_faq_llm_match_node` because it only has STATIC_PROMPT.  I cannot add some time delta to the request_date in RefundRequest or order_date in Order.  I could add `today` to the end of STATIC_PROMPT. However, it won't match the real prompt.
- I have more trouble with existing `_oc` and `_rr` cases:
  - `OC-16` covers 'a request exists and the customer wants to return the other items; escalate' case. I like it to cover only non-pending refund requests cases and add `OC-20` covering "a 'pending' request and the customer wants to return the other items; no escalation" case and keep `_REFUND_STATUS_FACTS`.  Also I added `escalation_reason` to `expect` in `OC-16`. 
  - For a while, there is a discrepancy between the actual 'Help handle a new return for refund request of order #12462' and expected 'Help handle a new return for refund request'. I thought the 'actual' comes from ESCALATE_REASON.HELP_ANSWER_ORDER_INQUIRY (the default) and 'expected' comes from ESCALATE_REASON.HELP_NEW_RETURN_REFUND_REQUEST. I misread it. The 'actual' has exactly the same HELP_NEW_RETURN_REFUND_REQUEST prefix plus customizeed order number suffix.  Corrected it and get it passed.
  - `OC-20` got < 60% pass until I moved OTHER_ITEM_ESCALATION from the last part of `render_refund_request_facts` to embed it into each value section of `_REFUND_STATUS_FACTS` expect for the 'pending' status.  It have been working since then. That failed `test_facts_do_not_repeat_the_return_card` in tests/test_refund_request_facts.py.  Fixed it
  - `OC-13` sometimes has trouble to pass the success threshold against gpt-40-mini.  However, I did get the last round working and it seems to be stablized.
  ```bash
  ============================================================================== real-LLM token usage and cost (chat nodes) ===============================================================================
  node                       model          calls   avg in avg cached hit rate cached % avg out     $/call   $ total  p50 s  p90 s  max s
  general_faq_llm_match_node gpt-4o-mini-2024-07-18   240     1747       1622      98%      93%      58   0.000175    0.0421   1.71   2.25   7.37
  order_continue_chat_node   gpt-4o-mini-2024-07-18   400     1089         12       1%       1%      55   0.000195    0.0782   1.83   5.35  33.07
  return_refund_chat_node    gpt-4o-mini-2024-07-18   300     1797       1060      98%      59%      50   0.000220    0.0660   1.71   4.80  32.13
  ======================================================================= 52 passed, 1 skipped, 288 deselected in 651.53s (0:10:51) =======================================================================
  ```
  - `RR-8` (an old issue, "rejected, not processed, customer complains: offer review but do NOT set the flag yet) does not pass the success threshold aaginst gpt-4.1-min even before I did the minor tuning. What should we do?
  ```bash
  ============================================================================== real-LLM token usage and cost (chat nodes) ===============================================================================
  node                       model          calls   avg in avg cached hit rate cached % avg out     $/call   $ total  p50 s  p90 s  max s
  general_faq_llm_match_node gpt-4.1-mini-2025-04-14   240     1747       1498      98%      86%      56   0.000340    0.0816   1.39   2.25   8.37
  order_continue_chat_node   gpt-4.1-mini-2025-04-14   400     1089          6       0%       1%      59   0.000528    0.2111   1.46   2.02  16.60
  return_refund_chat_node    gpt-4.1-mini-2025-04-14   300     1797        343      25%      19%      63   0.000717    0.2152   1.46   1.97   3.09
  ======================================================================================== short test summary info ========================================================================================
  FAILED tests/test_llm_chat_nodes.py::test_return_refund_chat_node[RR-8] - Failed: RR-8 passed 12/20 (need 80%):

- I skip `test_return_refund_chat_node_hits_the_prompt_cache` in tests/test_llm_chat_nodes.py.  As we know prompt caching is the best effort.  Prompt caching hit rate varies by models too (gpt-4o-mini has higher ratee but gpt-4.1-mini has lower rate)
- I added `test_general_faq_static_prompt_reaches_openai_cache_minimum` and `test_general_faq_static_prefix_is_identical_across_questions`  to tests/test_prompt_caching.py
  