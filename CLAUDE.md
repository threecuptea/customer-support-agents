# [](https://)[](https://)CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

**customer-support-agents** covers general/ FAQ inquiries, order inquiries, and more importantly, automate refund request process, escalating to a human review when a request is outside the agent's authority. It aims to demonstrate how human-in-the-loop can be combined with AI workflow automation to improve business efficiency and efficacy.

## Development process

When instructed to build a feature:

1. Use your Atlassian tools to read the feature instructions from Jira
2. Develop the feature - do not skip any step from the feature-dev 7 step process
3. Always use `uv sync` with `pyproject.toml` instead of `pip install` with `requirements.txt` for backend build
4. Thoroughly test the feature with unit tests and integration tests and fix any issues
5. Write the ticket's implementation note in `docs/impl/CSA-<n>-<short-name>.md` (why, design, rejected options, measurements, gotchas). Ticket notes are history: never rewrite an old one; when a later ticket overrides it, add `Superseded by CSA-<m>` at its top. Do NOT put implementation notes in CLAUDE.md: only commands, the architecture/data-flow summary and one-line [Invariants](#invariants) with a link to the note. If the ticket changes the current design, update `docs/architecture.md` and the Invariants list (rewrite, don't append)
6. Submit a PR using your github tools

## Commands

### Backend (run from `backend/`)

```bash
USE_MOCK_LLM=true uv run pytest -v   # run all backend tests
RUN_LLM_TESTS=1 uv run pytest -m llm -s # for LLM harness tests
# Variants, (default temperature 0; LLM_TRIALS=20 for fewer flukes, and default model is gpt-4.1-mini ),  
LLM_MODEL=gpt-4.1 [LLM_TEMPERATURE=0.7] [LLM_TRIALS=5] RUN_LLM_TESTS=1 uv run pytest -m llm -s  
# Token usage/ cost of the chat nodes (see "LLM cost harness and prompt caching" below): write a per-node summary,
# then diff two summaries (e.g. before vs. after a prompt change, or model A vs. model B)
LLM_MODEL=gpt-4.1-mini LLM_TRIALS=10 LLM_COST_OUT=../data/llm_cost/after_gpt-4.1-mini.json RUN_LLM_TESTS=1 uv run pytest -m llm -s
uv run python scripts/compare_llm_cost.py ../data/llm_cost/before_gpt-4.1-mini.json ../data/llm_cost/after_gpt-4.1-mini.json
RUN_LLM_TESTS=1 uv run pytest -m llm -s -k prompt_cache   # real-API prompt-cache hit test only

uv run uvicorn main:app --reload     # dev server on :8000
uv run uvicorn --port 8080 slack_webhook:app --reload # slack_webhook on :8080
```

### Frontend (run from `frontend/`)

```bash
npm run dev          # dev server on :3000 (hot reload, proxies /api to :8000)
npm run build        # static export to frontend/out/
npm test             # vitest run (single pass)
npm run test:watch   # vitest watch mode
# npm run lint         # eslint — not yet configured (next lint prompts interactively; no eslint config committed)
```

### Start customer-support-agents integrated with Slack separately in dev

```bash
uv run uvicorn --timeout-keep-alive 75 main:app --reload
npm run dev
uv run uvicorn --port 8080 slack_webhook:app --reload
ngrok http 8080 --url https://uncloak-aviator-cradling.ngrok-free.dev # ngrok requires setting up secret key, adjust with your URL.
```

### Start customer-support-agents integrated with Slack using Docker (run from repo root)

```bash
scripts/start-mac.sh   # docker compose up --build -d
ngrok http 8080 --url https://uncloak-aviator-cradling.ngrok-free.dev # This should run separately and only need to run in dev 
scripts/stop-mac.sh    # docker compose down
```

### Start two docker containers: customer-support and slack-webhook using docker compose
```bash
# it starts customer-support built on Dockerfile.main, slack_webhook built on Dockerfile.slack_webhook and redis services
docker compose up -d
``` 

### START redis server via docker if it is not running or in dev environment

```bash
docker compose up redis -d
```

### START redis-cli to verify refund_request data and purge data for testing

```bash
redis-cli --askpass -n 0   # redis-cli will prompt you to key in your redis password, DB=0 is for dev, DB=15 is for unit test
127.0.0.1:6379> GET "rr:1" # to retrieve refund request ID=1
127.0.0.1:6379> DEL "rr:1" # to delete refund request ID=1
127.0.0.1:6379> FLUSHDB.   # to clean up the database
```

## AI design

Part of codes are originated from [langgraph-interrupt-workflow-template](https://github.com/KirtiJha/langgraph-interrupt-workflow-template) which is designed calling AI models agostically (tag along with LangChain's `init_chat_model`) and also pluged in with mocked LLM implementation in case LLM calling failed.
There is an OPENAI_API_KEY in the .env file in the project root.

## Technical design

The entire project is packaged into two Docker containers: `customer-support` and `slack-webhook`.

The backend is in `backend/` — a `uv` project (Python 3.12) using FastAPI.  I follow a consistent architect design across all my projects.  All sub-domains: `auth`, `approval` and `customer_support` are organized into `routes` and `services` and `models` folders. I also added a `workflows` folder that all LangGraph workflows: `approval.py` and `customer_support.py` reside in.

There are two FastAPI apps: `main.py` and `slack_webhook.py`. The former is the major APIs supports all customers' support functions and   CSR's draft `approval` function. `slack_webhook.py` is for Slack to postback interactive payload then update the refund request status accordingly. To support apps, I added `adapters` folder that contains `slack_adapter.py` and `redis_adapter.py`

The frontend is in `frontend/` — Next.js 16, React 19, Tailwind 4. It will be statically exported (`next.config.ts` → `output: "export"`) to `frontend/out/`.

`customer-support` docker container is built upon `Dockerfile.main` which icludes `main.py`. In Dockerfile.main,  `main:app` API build will copy static output `frontend/out/` from `frontend-build` to its build and mount it so that FastAPI `main:app` can serve them at runtime at port `:8000`. 

`slack-webhook` is built upon `Dockerfile.slack_webhook` which include slack_webhook.py. `slack_webhook:app` will host at port `:8080` and receive interactive payload postback from Slack.

Those two containers can be started with `scripts/start-xxxx.sh` (`xxxx` is a placehold).  In dev, it's easier to deploy `backend (customer-support)`, `frontend` and `slack-webhook` separately. Start backend `uv run uvicorn --timeout-keep-alive 75 main:app --reload` at the backend folder and start `npm run dev` at the frontend folder. Use `localhost:3000` Next.js port to proxy to`localhost:8000` FastAPI port. Start slack-webhook with `uv run uvicorn --port 8080 slack_webhook:app --reload` at the backend folder in the third window. In either cases, you do need to start `ngrok http 8080 --url https://uncloak-aviator-cradling.ngrok-free.dev` in a separate window in dev environment.

I decide to build `customer-support-agents` in DEMO_MODE because return refund involves the product return window. The data in database will be stale and not testable.  I dynamically adjust data in memory in DEMO mode so that they always be testable.  In a real-world, customer, order, inventory, return, and refund should be in the company's persistent stores.

```mermaid
sequenceDiagram
    participant UI
    participant API Route
    participant Service
	participant LangGraph customer-support Workflow


    UI->>API Route: POST /api/support/... 
    API Route->>Service : Delegate
    Service->>LangGraph customer-support Workflow : Invoke 
    LangGraph customer-support Workflow-->>Service: Merged final graph state 
    Service->>API Route: Pydantic response object or HTTP Error
	API Route->>UI: Serialized HTTP response + HTTP reponse code 200 or HTTP error response code 

```
In general, a customer-support request flows through the system following the above path.

- UI: React combined with Next.js for the frontend and enforce RBAC (role-based access control)
- API Route: build with FastAPI async, expose API endpoints and enforce RBAC
- Service: validate workflow in a valid `state`, equipped with domain knowledge, then invoke LangGraph `customer-support` workflow
- LangGraph customer-support Workflow: routes to the execution node based upon the graph `state`, retrieve and update data, execute function, LLM calling, and update the graph `state`

**customer-support-agents** workflows are built upon LangGraph framework. Short-term `state` management/ **checkpoint** and long-term memory are cross-cutting fundamentals to a LangGraph workflow. A session is called `thread` in LangGraph.  When the customer start a customer-support session, we new a `thread_id` for the first request and a workflow(graph) `state` will be created to be associated with that `thread_id`.  Whatever graph nodes that the request traverse, `state` variable updated, messages created would be stored in `state` management.

A following request invokes the workflow using the same `thread_id` can retrieve the existing `state` and know what node to route to.  That's how multi-step workflow work in LangGraph and **its human-in-the-loop interrupt and Command resume is built upon (checkpoint)**. We will periodically summarize in the background recent conversations/ messages and store in the long-term memory.  When the customer exit/ logout, re-login, we will know what the previous conversation is about so that we can fine-tune the prompt accordingly and LLM can strike an intelligent conversation with the customer.

The main workflow will be like: a customer login in with his/ her account email address. We will lookup the customer and pre-retrieve recent orders if he/ she is a valid customer.  I call it `CustomerContext`.  **customer-support-agents** is an intelligent and friendly application and we do not require the customer to provide the order number to proceed.

`CustomerContext` helps **customer-support-agents** in the following aspects:
- enlist recent orders and their summaries so that the customer can choose the target order that the customer is concerned about.
- retrieve the details of the target order so that LLM have the full context: order context plus recent conversations from short-term state management and the previous conversations from long-term memory for an intelligent chat
- prefill items and quantities for the target order so that the customer can select and adjust if the customer like to return

**Automate return for refund request process amended with human reviews** of requests that can not be automatically authorized are important features of **customer-support-agents**.

It automate refund request pre-process:
- create a return/ refund request, return order and return order item(s) based upon the customer's itemized input
- calculate total refund amount plus tax
- pre-determine the eligibility/ status of the return for refund request: `auto_approve`, `auto_reject` and `wait_for_manual_review` if the customer decide to process.

A pre-determined eligibility/ status is decided by rules (can be customized) like if the refund amount exceeds the predefined AMOUNT_THRESHOLD_AUTO or if the request passes DAYS_THRESHOLD_AUTO (so called return window). For requests that are pre-determined to `auto_reject`, the customer can request one-time human review of the request via a chat with the AI agent and those requests will be changed to `wait_for_manual_review`.

**customer-support-agents** will automatically send `wait_for_manual_review` requests to Slack.  The Slack interactive request will be equipped with `Approve`, `Reject`, and `Flag` buttons and optional `reason` input box [Slack Interactive request](/images/screenshot_slack_interactive_payload.png).  Once a CSR (Customer Support Representative) presses a button with or w/o a `reason`, a Slack interactive payload will post back to the `slack_webhook` hosted by the app. It will update the refund request with the new status `manual_approve`, `manual_reject` or `manual_flag` and an optional reason and the CSR who made the decision etc. It also made the best effort to prevent `double click` and `double update` for concurrency reasons.

It has integrated with **Slack** for human reviews of requests outside the agent's authority. It integrates with **Redis** to store/ update/ retrieve serialized RefundRequests, It also integrates with **LangFuse** for workflow tracing and LLM-specific tracing and observability. **LangFuse helps us keep track of LLM token usages & breakdowns, cost and latency. Help us answer the question if we make use of prompt caching on LLM callings**.

See [Architecture design details & trade-off](/docs/architecture.md) for on human-in-the-loop and other topics.

### Routing guard

The single-container image serves both the API and the Next.js static export (`frontend/out`) from one FastAPI app (`backend/main.py`):

- All API routes are registered under `/api/*` and are added to the router before the catch-all, so they always match first.
- `/_next` is mounted via `StaticFiles` (guarded by an `is_dir()` check, since `frontend/out` won't exist when running the backend standalone in dev).
- A catch-all `GET /{full_path:path}`, registered last, serves the rest of `frontend/out`: it 404s immediately if `full_path` starts with `api/` (explicit guard, on top of registration order already protecting this), then tries the exact file, `{full_path}.html`, `{full_path}/index.html`, and — only for the empty path (`/`) — `index.html`. Any other unmatched path falls through to the export's own `404.html` (status 404), so typos/dead links don't silently render the homepage with a 200.
- Path traversal is blocked by resolving each candidate and checking `candidate.is_relative_to(FRONTEND_DIR)` before serving it.

### Sqlite persistence paths

`CHECKPOINT_DB` and `STORE_DB` (used in demo mode for durable `AsyncSqliteSaver`/`AsyncSqliteStore`) are configured as relative filenames, but `sqlite3`/`aiosqlite` resolve relative paths against the process's **current working directory at connect time** — not against `.env`'s or `main.py`'s location. Launching `uvicorn`/`pytest` from `backend/` vs. the repo root used to produce sqlite files in different places for the exact same `.env` (and `STORE_DB` needed a `../data/` prefix hack just to land next to `CHECKPOINT_DB` at all).

Fixed by anchoring both at `DATA_DIR = BACKEND_DIR.parent / "data"` in `main.py` (`BACKEND_DIR = Path(__file__).resolve().parent`), via a `_resolve_db_path()` helper:

- A relative filename (e.g. `checkpoints.sqlite`) always resolves under `DATA_DIR` — the repo root's `data/` locally, `/app/data` in the container (Docker's `WORKDIR` puts `main.py` at `/app/backend`, so `BACKEND_DIR.parent` is `/app`), matching the `./data:/app/data` volume mount in `docker-compose.yml`.
- An absolute path is used as-is (an operator override).

`.env`/`.env.example` now just use bare filenames (`checkpoints.sqlite`, `stores.sqlite`); leaving both unset still falls back to in-memory `MemorySaver`/`InMemoryStore` as before.

### LLM Test Harness

We implement LLM test harness: `test/llm_haness` and `tests/test_chat_nodes.py`.  We add a lot of test cases for both `order_llm_for_inquiry_chat` and `return_refund_llm`. We now have a tool to automate evaluating LLM output quality and ensuring its stability.  Please run LLM test harness whenever we add new test cases against `gpt-4o-mini` as well as `gpt-4.1-mini` with at least 10 trials to make sure all test cases pass 80% passing threshold. I also gear toward making use of prompt caching as possible.

## Invariants

Rules future code must keep. One line each; the ticket note (`docs/impl/`) has the why and the measurements. When a ticket changes a rule, update or remove its line here.

- **Chat-node prompts are `[SystemMessage(static), SystemMessage(per-call), HumanMessage(latest)]`. Never put a per-call value into a static prompt** (one changed character loses OpenAI's prompt cache). Do not use OpenAI's `prompt_cache_key` (cache hits dropped with it). Harness per-call data must stay unique (`_UNIQUE` in `tests/llm_harness/cases.py`). Update `PRICES` in `tests/llm_harness/usage.py` when prices or models change. → [CSA-26](docs/impl/CSA-26-prompt-caching.md). Exception: general_faq_llm_match_node is [SystemMessage(static), HumanMessage(latest)]: it has no per-call prompt, so its harness cases need no _UNIQUE. → [CSA-34](docs/impl/CSA-34-faq-harness-streaming.md) 
- **Both chat nodes pick ONE situation in code** (`determine_order_situation`, `determine_return_refund_situation`, each a Langfuse span) before calling the LLM. → [CSA-26](docs/impl/CSA-26-prompt-caching.md)
- **`get_llm()` always sets a timeout and retries** (`LLM_TIMEOUT` 30 s, `LLM_MAX_RETRIES` 2). Output length is the latency lever we control, so keep chat replies short. OpenAI priority tier was rejected. Read Langfuse data with the v2 observations API (v1 traces endpoint removed). → [CSA-27](docs/impl/CSA-27-llm-latency.md)
- **Every customer-support graph run goes through `_locked_ainvoke` or `_locked_astream`** (`services/customer_support_service.py`), both inside `_graph_run_scope`: the thread's `asyncio.Lock` (`app.state.graph_tasks`, never a `threading.Lock`) plus the Langfuse scope. Request flows end at `mark_summarize_due_node`; the summary runs in a background task; request inputs reset `REQUEST_FLAG_RESETS` (the summary flags and the process/ cancel flags, which a failed node leaves in the checkpoint). API tests that read the checkpoint use `TaskDrainingTestClient`. → [CSA-30](docs/impl/CSA-30-background-summary.md)
- **A streamed chat reply is declared by a `ChatStreamSpec` (`workflows/reply_stream.py`); the nodes keep calling `ainvoke`.** A spec's `skip_if` field must precede `response` in its output model (`OrderStructuredOutput`: `escalation_reason, escalate` first; `escalate` before the reason broke gpt-4o-mini). The stream's `final` is the non-streaming endpoint's JSON; the graph runs in its own task and is never canceled on disconnect; endpoint checks run before the stream starts. → [CSA-28](docs/impl/CSA-28-streaming.md)
- **Any Pydantic model or enum stored in graph state must be added to shared/serde_registry.py** to prevent LANGGRAPH_STRICT_MSGPACK warning coming back. See CSA-32 implementation notes for the details.
- **Only a `pending` refund request can be canceled, and a canceled one stays in Redis but is hidden from every read** (`exclude_canceled=True` default; only tests pass `False`). Refund-request status changes are compare-and-set on the expected status (`update_refund_request_if_status`). Refund-request checks against Redis live in the nodes (a `ValueError` the service maps to 400), not in service pre-checks. → [CSA-33](docs/impl/CSA-33-rr-cancel.md)

## Color Scheme

- Accent Yellow: `#ecad0a`
- Blue Primary: `#209dd7`
- Purple Secondary: `#753991` (submit buttons)
- Dark Navy: `#032147` (headings)
- Gray Text: `#888888`

### Current API Endpoints

- `GET /api/health` — liveness check
- `POST /api/approval/start` — draft content for a task, pauses for human review (HITL interrupt)
- `POST /api/approval/decide` — resume the approval workflow with `approve` / `edit` / `reject`
- `POST/api/auth` - authorize role: `csr` (customer-support representative) or `customer`.  Users of different role access different screen
- `POST /api/support/general` — general/others FAQ inquiry (fuzzy/LLM match, escalate on low confidence); optional `thread_id` in the request/response resumes the same LangGraph thread across rounds
- `POST /api/support/order/init` - initialize order inquiry by passing in `order_number_provided` from UI and the backend retrieve the `target_order` and start the `order_inquery` conversation
- `POST /api/support/order/continue` - UI calls this endpoint after the customer starts his/ her `order_inquery` and the endpoint can be called multiple time for each new input from the customer
- `POST /api/support/order/continue/stream` - the same turn as `/order/continue`, streamed as Server-Sent Events: `delta` {text}, then `final` (the `/order/continue` JSON) or `error` {detail, status}; the UI uses it and falls back to `/order/continue`
- `POST /api/support/exchange_return/recommend` - take the survey of the customer's choice why he/ she want to exchange/ return and give recommendation and the instruction what's the next step; the response includes `special_exchange_handling` (True for damaged/defective/wrong item, which the UI must not route into the normal return/refund flow)
- `POST /api/support/return_refund/init` - take item(s) to return to put together a RefundRequest and generate ReturnRefundInitialDecision with OrderRefundStatus enum that can be mapped to status of RefundRequest when processing
- `POST /api/support/return_refund/process` - take ReturnRefundInitialDecision plus `request_human_review_return_refund` into consideration when processing the RefundRequest
- `POST /api/support/return_refund/chat` - engage conversation with the customer for his/ her RefundRequest and set `request_human_review_return_refund` flag upon his/ her request; the response also carries the latest `rr_in_process` from Redis
- `POST /api/support/return_refund/chat/stream` - the same turn as `/return_refund/chat`, streamed as Server-Sent Events like `/order/continue/stream` (`final` is the `/return_refund/chat` JSON; `error` status 400 when the request is gone from Redis); the UI uses it and falls back to `/return_refund/chat`
- `POST /api/support/return_refund/cancel` - cancel the thread's `pending` refund request (`rr_id_in_process`; after a re-login, Resume adopts it first); status becomes `canceled` and the thread's return/ refund session is reset; 400 if nothing is in process or it is no longer `pending`
- `GET /api/support/return_refund/{refund_request_id}` - retrieve a refund request by refund request id (customer role; `null` unless it belongs to the signed-in customer, or if it is `canceled`)
- `GET /api/support/return_refund/by_order/{order_id}` - retrieve refund requests by order id (customer role; only the signed-in customer's own, `canceled` ones excluded)
- `POST /api/support/exit` - UI calls this end when the customer press `Exit` button
- `GET /{full_path:path}` — catch-all serving the Next.js static export (`frontend/out`); see [Routing guard](#routing-guard)
- `POST /webhook/slack/interactive` - Slack post interactive payload to the endpoint after CSR review the refund request and press `Approve/ Reject/ Flag` buttons.  The full path is configured as `Request URL` in `Interactivity & Shortcuts` window of SlackAPI. Signature-verified (`X-Slack-Signature`); there is no test-only variant of this route.
