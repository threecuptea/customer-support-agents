## Human-in-the-loop

### How human-in-the-loop work in LangGraph's interrupt - Command resume framework

When human-in-the-loop step is needed, issue `interrupt` with key-value dictionary of info to convey to the frontend like actions (action buttons), and message. LangGraph captures state in StateSnapshot including all accumulated messages (HumanMessage, AIMessage and ToolMessage).  and checkpoint_id. In LangGraph, you can invoke a config with thread_id and checkpoint_id, it will execute/ resume the worklfow of that thread at that checkpoint_id. That's how you can test partial workflow in LangGraph. `interrupt` will put the thread at `interrupted` state.  When a human press a button, API will issue a Command(resume=resume_value). Langugraph will resume the workflow at the beginning of the `interrupt` node. That's where checkpoint points to.  The resume_value will feed the return of the `interrupt` function.  That's how we can resume lines following `interrupt` function. It's important that `interrupt` need to be at the very beginning of that node.  Any preparation should be in a separate node.

**We implememented Langgraph interrupt - Command resume framework in Approval workflow used by CSR to draft an email by LLM.** The CSR can choose `approve/ edit/ reject`. Edit will do a minor modification on the content.  Reject will give the feedback and ask for re-draft. It is blocking the thread until the requester press any of those buttons.

### We will implement human-in-the-loop in the manual approve/ reject/ flag return/ refund business workflow. However, we won't use LangGraph's interrupt - Command/ resume fraemwork.

The customer will receive a confirmation email instead.  It's asynchronous and non-blocking in terms of system design.  It's blocking from the business perspective because a return/ refund request won't move forward until a CSR review it.

**Why do I decide not to use Langgraph interrupt - Command resume in return/ refund processing?**
Once a thread is in `interrupted` state, we need to invoke with Command/ resume in order for the graph to resume properly.  If the app accidentally invoke the graph without Command/ resume, Langraph will issue a fresh `interrupt`. Yes, it will `re-interrupt`.  Customer-support-agent is an interactive app with multiple support functions and endpoints.  The customer might like to chat with AI agent after processing the refund request. We shouldn't block the customer from using the app after the interrupt. Then, we have to check if the thread is in `interrupted` state and invoke with Command/ resume for all endoints if it is.  Doing so will unblock the graph and defeat the purpose of `interrupted` which is blocking!!

Langgraph interrupt - Command resume framework work well if the person to request LLM's action is also the person to review it like CSR asking LLM tp draft an email.  That works just like chatting. However, the customer is the person requesting a human review and CSR is the reviewer and the customer can continue engaging the interactivity. That's the difference.

## Integrate with Slack Interactivity

### HTTP or WebSocket

There are two ways to integrate with Slack: **WebSocket** and **HTTP**. Before using WebSocket, please do some research if interactivity works in Socket Mode.  In Socket Mode screen, `Interactivity and Shortcut` choice will be disabled if Socket Mode is enabled.  However, I DID see Slack interactivity work in Socket Mode [Slack interactivity in Socket Mode example](https://github.com/threecuptea/slack-n8n-integration-hub).  I elaborate their advantages and disadvantage as the followings:

- Socket Mode is using `ws` or `wss` portocol. Data transports in plain text in `ws`.  On the other side, Slack HTTP is using Form URL encoding.  `wss` definitively is needed in the production to transport data in a secure manner.
- It is easy to scale out HTTP servers in the production. A load balancer can sit in the front of HTTP servers. Scale out `ws` or `wss` is not straight forward.
- Web socket maintain a persistent two-way connection. It's very convenient to integrate with Slack in Socket Mode in dev environment.
- To integrate with Slack in HTTP in dev environment, I have to expose my local URL to the public using `ngrok`.
  **IMPORTANT:** Configure the public webhook full path as the request URL in the `Interactivity & Shortcut` screen.
- n8n out-of-box only support integrating with Slack interactivity. That's why I am more comfortable with integration with Slack in HTTP.

### Prevent from 'double click' and 'double update' for concurrency

- to prevent `double update`, we apply [Redis optimistic locking](/images/screenshot_redis_optimistic_locking.png) which is using WATCH, MULTI and EXEC commands which provide check-and-set (CAS) semantics without blocking other clients.  We only modify the refund request when its status is `wait_for_manual_review`.
- to prevent `double click`, we will send Slack interactivity replacement w/o any button and `reason` input box plus acknowledge text. [Slack interactive replacement plus acknowledge](/images/screenshot_post_interactive_text.png) so that a CSR can tell a refund request being reviewed by his/ her colleague from the one not yet reviewed.

## To be or not to be: main:app and slack_webhook:app as separate apps or slack_webhook as an APIRouter to main:app

I made a decision to have slack_webhook as a separate FastAPI app (endpoint `/webhook/slack/interactive`) and start it at a different port for the following reason:

- They serve very different purposes. main:app provides all customer-support-agents APIs and slack_webhook only provides a webhook to the slack app.
- I want slack_webhook isolated.  I don't want customer-support-agents APIs being affected if slack_webhook went down for some reasons
- slack_webhook in dev is exposed as a public URL by `ngrok` and I like the security risk as limited as possible

## Store refund requests in Redis or persistent stores like Postgres

The decision that I set up slack_webhook as a separate FastAPI app has an unexpected impact. main:app and slack_webhook:app live in separate memory spaces.  `slack_webhook.py` won't be able to see any refund request that `main.py` store in memory.  I have to resort to an external persistent store or a cache to communicate between main:app and slack_webhook:app.  I chose Redis over persistent stores like Postgres:

- I will simply serialize Pydantic RefundRequest BaseModel into Redis cache as a value and deserialized it back to parse and or modify it.  I am NOT using sophisticated RDBM modeling or referential intetrity.
- I am using demo data to dynamically adjust orders to meet refund request criteria. I also need to periodically clean up refund requests as a temporary storage for demo purpose. It is pretty easy to use redis-cli to retrieve the data to verify or clean up data.
- Redis is well adopted in industries.  I found that it is very easy to implement retrieve, insert, update, update with optimistic locking plus seconday index.

## Refund request lifecycle and cancel

A CSA refund request is created `pending` by `/return_refund/init` (one per order; a `pending` one is adopted instead of inserting another). From `pending` the customer either processes it (`auto_approve`, `auto_reject` or `wait_for_manual_review`, then a CSR's `manual_*` in Slack) or cancels it (`canceled`, by the return screen's Cancel button or its Exit dialog; the order screen only offers "Resume return request", so "Cancel" is never mistaken for canceling the order). Every status change out of `pending` or `wait_for_manual_review` is a compare-and-set on the expected status, so a double click, a concurrent /process or a late Slack click never overwrites a decision. A canceled request stays in Redis as an audit trail but every read hides it (`exclude_canceled=True`), so the order can be returned again. Redis is the source of truth, read in the nodes rather than pre-checked by the services: the init node enforces one request per order and adopts a pending one (so after a re-login, Resume brings the request back into the thread's `rr_id_in_process`), and /process and /cancel read it once, in their compare-and-set. A node that raises leaves its input flags in the checkpoint, so `REQUEST_FLAG_RESETS` resets the process and cancel flags on every request. Details: [CSA-33](impl/CSA-33-rr-cancel.md)

## Conversation summaries run in the background

`summarize_node` compresses a thread's messages into `summary` and long-term memory. Request flows never wait for it: they end at `mark_summarize_due_node`, and the service runs the summary on the same thread in a background `asyncio` task after the response is returned. A per-thread `asyncio.Lock` makes the next request (or Exit) on that thread wait for an unfinished summary, so two runs never write one thread's checkpoint at the same time. Exit summarizes too, and skips the LLM when nothing is new. Details, rejected options and measurements: [CSA-30](impl/CSA-30-background-summary.md)

## Chat replies are streamed

Both chats have a streaming twin, `/order/continue/stream` and `/return_refund/chat/stream`, that send the reply as Server-Sent Events (`delta` while the LLM writes, then `final`: the same JSON as the non-streaming endpoint, or `error`). The nodes do not change: the service runs the graph with `astream(stream_mode=["messages", "values"])` under the same thread lock and Langfuse scope as `ainvoke`, and LangGraph streams the node's LLM call. A per-node `ChatStreamSpec` says which node's tokens to read and when its `response` may be shown; the order chat waits until `escalate` is read as false, because an escalated reply is replaced by a fixed message; the return/refund chat streams at once. The graph runs in its own task, so a client that goes away never leaves a question without its answer. The UI falls back to the non-streaming endpoint when the stream cannot start or fails before any text. Details: [CSA-28](impl/CSA-28-streaming.md)

## Deployment: two containers plus Redis

`docker compose up` (or `scripts/start-<os>.sh`) runs three services on the compose network:

```mermaid
flowchart LR
    Browser -->|":8000"| CS["customer-support<br/>Dockerfile.main<br/>main:app + frontend/out"]
    Slack -->|"ngrok → :8080"| WH["slack-webhook<br/>Dockerfile.slack_webhook<br/>slack_webhook:app"]
    CS -->|"redis:6379"| R[("redis<br/>refund requests")]
    WH -->|"redis:6379"| R
    CS --- V[("memory_data volume<br/>/app/data: checkpoints.sqlite, stores.sqlite")]
    WH --- V
    CS -->|"Slack API"| Slack
```

- **One image per app.** This follows the decision above to keep `slack_webhook:app` separate from `main:app`. `Dockerfile.main` builds the Next.js static export and serves it with the API on `:8000`. `Dockerfile.slack_webhook` has no frontend stage and copies only what the webhook imports (`slack_webhook.py`, `shared/`, `adapters/`, `models/slack_model.py`, `models/customer_support_model.py`), so the public-facing container carries the least code.
- **Shared code lives in `backend/shared/`** (`paths.py`, `memory.py`, `text_safety.py`, `helper.py`, `serde_registry.py`), so the webhook never imports `main` or the workflows.
- **Redis is reached by service name.** `.env` keeps `REDIS_URL=...@localhost:6379` for running the apps separately in dev and for tests. Compose overrides it with `REDIS_URL=...@redis:6379` for both app containers, because inside a container `localhost` is the container itself.
- **The two apps share the LangGraph store.** The webhook writes the CSR's decision into long-term memory (`human_review`), and `main:app` reads it on the customer's next visit. Both containers mount the `memory_data` named volume at `/app/data`, where `shared/paths.py` resolves `CHECKPOINT_DB`/`STORE_DB`. SQLite needs file locking that works across the two processes, and a named volume (a real Linux filesystem inside Docker) provides that reliably, unlike a macOS bind mount. In production this is replaced by Postgres (`AsyncPostgresSaver`/`AsyncPostgresStore`), and the volume goes away.
- **Checkpoint serializer.** Every saver is built with `shared/serde_registry.get_checkpoint_serde()`. Its explicit allow-list makes deserialization strict: a model or enum in graph state that is not registered comes back from a checkpoint as a plain `dict`. Only the model held directly in a state field, and enums at any depth, are checked; nested models are rebuilt by their parent's validation. `tests/test_serde_registry.py` fails when a new state type is missing.

Details and gotchas: [CSA-32](impl/CSA-32-restructure-dockers.md)
