"""FastAPI server exposing the LangGraph human-in-the-loop research workflow.

No secrets are hardcoded here; configure everything through environment
variables (see ``.env.example``).
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
import threading

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from collections.abc import AsyncGenerator
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from workflows.approval import build_approval_graph
from workflows.customer_support import CustomerSupportAgent
from routes.approval import router as approval_router  # noqa: E402
from routes.customer_support import router as chat_router # noqa: E402
from routes.auth import router as auth_router # noqa: E402
from starlette.middleware.sessions import SessionMiddleware
from adapters.redis_adapter import RefundRequestRedisAdapter
from services.graph_tasks import GraphTasks
from langfuse import get_client
from shared.serde_registry import get_checkpoint_serde


load_dotenv(override=True)
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

from shared.paths import BACKEND_DIR, DATA_DIR, resolve_db_path as _resolve_db_path  # shared with slack_webhook.py


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Compile the graphs with a checkpointer (+ store for long-term memory) and attach them to the app state for use in the route handlers."""
    """ Connect to Redis for refund request cache so that both main.py and slack_webhook.py can access the same refund request processing state."""
    """Add LangFuse tracing observability configuration if available."""
    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379")
    app.state.redis_adapter = RefundRequestRedisAdapter(redis_url=redis_url)
    await app.state.redis_adapter.connect()

    # Initialize LangFuse client if available
    langfuse_tracing_enabled = os.getenv("LANGFUSE_TRACING_ENABLED", "false").lower() == "true"
    if langfuse_tracing_enabled:
        langfuse = get_client()
        if langfuse.auth_check():
            app.state.langfuse = langfuse
            logger.info("LangFuse client initialized successfully.")
        else:
            logger.info("Failed to authenticate LangFuse client.")
            app.state.langfuse = None
    else:
        # The SDK (used by @observe, e.g. determine_order_situation) treats unset/empty as enabled, so make it agree.
        os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
        logger.info("LangFuse tracing disabled.")
        app.state.langfuse = None

    # CSA-30: per-thread locks + background tasks (summaries; CSA-28 streamed chat turns). Pending tasks are drained after each `yield` below,
    # while the checkpointer/ store are still open and before LangFuse is shut down.
    app.state.graph_tasks = GraphTasks()
    summary_drain_timeout = float(os.getenv("SUMMARY_DRAIN_TIMEOUT", "30"))

    demo_mode = os.getenv("DEMO_MODE", "false").lower() == "true" # we are using demo mode in dev environment.
    checkpoint_db = _resolve_db_path(os.getenv("CHECKPOINT_DB"))
    store_db = _resolve_db_path(os.getenv("STORE_DB"))
    connection_url = os.getenv("CONNECTION_URL")
    if demo_mode and checkpoint_db and store_db:
        # We are not persistinh any business entities in demo_mode (local)
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        from langgraph.store.sqlite.aio import AsyncSqliteStore
        with threading.Lock():
            DATA_DIR.mkdir(parents=True, exist_ok=True)
        async with AsyncSqliteSaver.from_conn_string(checkpoint_db) as saver:
            async with AsyncSqliteStore.from_conn_string(store_db) as store:
                # AsyncSqliteSaver.from_conn_string takes no serde (unlike AsyncPostgresSaver's), so set it here.
                saver.serde = get_checkpoint_serde()
                logger.info("In demo mode, initializing durable AsyncSqliteSaver at %s", checkpoint_db)
                logger.info("In demo mode, initializing durable AsyncSqliteStore at %s", store_db)
                app.state.approval_graph = build_approval_graph(checkpointer=saver)
                app.state.support_graph = CustomerSupportAgent(checkpointer=saver, store=store, redis_adapter=app.state.redis_adapter).build_support_graph()
                yield
                await app.state.graph_tasks.drain(summary_drain_timeout)

    elif not demo_mode and connection_url:
        from langgraph.checkpoint.postgres import AsyncPostgresSaver
        from langgraph.store.postgres import AsyncPostgresStore
        # not testing the connection here in production
        async with AsyncPostgresSaver.from_conn_string(f'{connection_url}/checkpointer', serde=get_checkpoint_serde()) as saver:
            async with AsyncPostgresStore.from_conn_string(f'{connection_url}/store') as store:
                app.state.approval_graph = build_approval_graph(checkpointer=saver)
                app.state.support_graph = CustomerSupportAgent(checkpointer=saver, store=store, redis_adapter=app.state.redis_adapter).build_support_graph()
                yield
                await app.state.graph_tasks.drain(summary_drain_timeout)

    else:
        logger.info("Using in-memory MemorySaver and InMemoryStore")
        saver = InMemorySaver(serde=get_checkpoint_serde())
        store = InMemoryStore()
        app.state.approval_graph = build_approval_graph(checkpointer=saver)
        app.state.support_graph = CustomerSupportAgent(checkpointer=saver, store=store, redis_adapter=app.state.redis_adapter).build_support_graph()
        yield
        await app.state.graph_tasks.drain(summary_drain_timeout)

    await app.state.redis_adapter.disconnect()
    if app.state.langfuse:
        app.state.langfuse.shutdown()
        logger.info("LangFuse client closed successfully.")

# FastAPI lifespan manages application startup (before taking the first request)and shutdown logic (after taking the final request). 
# It requires an asynchronouscontextmanager where code before yield statement runs when the app starts, 
# and code after the yield runs when the app stops. . Under the hood, FastAPI relies on Starlettet which expects this object to 
# implement the standard Python async context manager protocol (having __aenter__ and __aexit__ methods)
# FastAPI depends upon lifespan. lifespan depends upon FastAPI parameter app. 
# Without from __future__ import annotations, the app parameter would be evaluated at runtime, which would cause a circular import error.
app = FastAPI(title="Custom Support Agent", lifespan=lifespan)  # noqa: E402
app.add_middleware(SessionMiddleware, secret_key=os.getenv("FASTAPI_SECRET_KEY", "my personality is my integrity"))
# not app.add_route(...)
app.include_router(approval_router)
app.include_router(chat_router)
app.include_router(auth_router)


_allowed_origins = os.getenv("CORS_ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in _allowed_origins],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Static frontend (Next.js `output: "export"` build) ---------------------
# In the single-container image, `frontend/out` is copied next to this file
# (see Dockerfile.main). It won't exist when running the backend standalone in dev
# (`npm run dev` serves the frontend separately in that case).
FRONTEND_DIR = BACKEND_DIR.parent / "frontend" / "out"

if (FRONTEND_DIR / "_next").is_dir():
    app.mount("/_next", StaticFiles(directory=FRONTEND_DIR / "_next"), name="next-static")


@app.get("/api/health")
async def health():
    return {"status": "ok"}


# --- Static frontend catch-all ----------------------------------------------
# Registered last so every /api/* route above always wins the match first.
# Guards against shadowing /api/* explicitly too, in case that ordering ever
# changes.
@app.get("/{full_path:path}", include_in_schema=False)
async def serve_frontend(full_path: str):
    if full_path == "api" or full_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not Found")

    root = FRONTEND_DIR.resolve()

    def _resolve(*parts: str) -> Path | None:
        candidate = (root.joinpath(*parts)).resolve()
        if candidate.is_relative_to(root) and candidate.is_file():
            return candidate
        return None

    for candidate in (
        _resolve(full_path) if full_path else None,
        _resolve(f"{full_path}.html") if full_path else None,
        _resolve(full_path, "index.html") if full_path else None,
        _resolve("index.html") if not full_path else None,
    ):
        if candidate is not None:
            return FileResponse(candidate)

    not_found = _resolve("404.html")
    if not_found is not None:
        return FileResponse(not_found, status_code=404)
    raise HTTPException(status_code=404, detail="Not Found")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
