from __future__ import annotations

import asyncio
from typing import Any
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from fastapi import Request, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
import os
from langchain_core.messages import HumanMessage
from langfuse import propagate_attributes
from models.customer_support_model import ExchangeOrReturnOutput, GeneralSupportRequest, OrderInitRequest, OrderInitResponse, \
    GenericChatInput, SummarizeOnExit, OrderToReturn, Order, ExchangeOrReturnInput, GenericResponse, InitialReturnRefundResponse, RefundRequest, \
    ReturnRefundProcessRequest, ReturnRefundProcessResponse, ReturnRefundChatResponse, ReturnRefundCancelRequest
from services.ownership import check_context_owner, check_thread_owner, owns_refund_request, session_email
import uuid
import logging
from workflows.customer_support_utils import check_if_order_to_return_in_valid_state, group_memory, blank_return_refund_state
from langfuse.langchain import CallbackHandler
from shared.helper import sse_wrapper
from workflows.reply_stream import ORDER_CHAT_STREAM, RETURN_REFUND_CHAT_STREAM, ChatStreamSpec, ResponseStreamer, \
    chunk_text


logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

integrate_slack = os.getenv("INTEGRATE_SLACK", "false").lower() == "true"
LANGFUSE_CSA_TRACE_NAME = "CS-Agents"


# invoke_from values of the two summary runs: Exit (invoke_summarize_on_exit) and the background run (CSA-30).
SUMMARIZE_INVOKES = frozenset({"summarize_on_exit", "summarize_due"})
# Flags a request flow's input always resets, so one left in the checkpoint never routes the run (a flag is in the
# checkpoint as soon as a run starts, even when its node then fails). The flow's own input wins.
REQUEST_FLAG_RESETS = {"summarize_due": False, "summarize_on_exit": False,
                       "proceed_to_process_return_refund": False, "proceed_to_cancel_return_refund": False}
# CSA-28: receives every (message, metadata) a streamed graph run emits.
MessageHandler = Callable[[Any, dict], None]


async def _run_graph(request: Request, graph_input: dict, config: dict, *, run_name: str, tags: list[str],
                         invoke_from: str, on_message: MessageHandler | None = None) -> dict:
    """Run the customer-support graph for a request and return its final state (see `_locked_ainvoke`).
    A request flow's input resets REQUEST_FLAG_RESETS. When its run ends in `mark_summarize_due_node` (CSA-30),
    `summarize_node` is scheduled in the background on the same thread: the response is returned now, the summary is
    written ~2-3 s later.
    CSA-28: with `on_message`, the graph is streamed (`_locked_astream`) instead, for a streaming chat endpoint."""
    if invoke_from not in SUMMARIZE_INVOKES:
        graph_input = {**REQUEST_FLAG_RESETS, **graph_input}
    user_id = session_email(request)
    run = dict(run_name=run_name, tags=tags, invoke_from=invoke_from, user_id=user_id)
    # 'A' will finish `mark_summarize_due_node` and return response immediately. The background summary 'S' will be scheduled in the following line.
    # It's possible that 'B' invocation for the same thread arrives and acquire the thread lock before 'S' does, 'S' will summarize including 'B''s messages.
    # It might be out of order, but nothing is lost. The chance is slim ('B' got to arrive pretty fast)
    if on_message is None:
        state = await _locked_ainvoke(request.app, graph_input, config, **run)
    else:
        state = await _locked_astream(request.app, graph_input, config, on_message=on_message, **run)
    if state.get("summarize_due") and invoke_from not in SUMMARIZE_INVOKES:
        # app and user_id, not request: the task outlives the request.
        request.app.state.graph_tasks.schedule(_background_summarize(request.app, config, user_id))
    return state


@asynccontextmanager
async def _graph_run_scope(app, config: dict, *, run_name: str, tags: list[str], invoke_from: str,
                           user_id: str | None) -> AsyncIterator[dict]:
    """The scope every customer-support graph run (`_locked_ainvoke`, `_locked_astream`) happens in; yields the config
    to run with. The run holds the thread's lock (CSA-30), so a request and a background summary never write the same
    thread's checkpoint at the same time.
    Traced in LangFuse when `app.state.langfuse` is set (see main.py lifespan). One CallbackHandler per run, as
    LangFuse advises. No flush here: the SDK exports in the background and main.py's lifespan calls `shutdown()` on
    exit, so a request never waits on LangFuse."""
    thread_id = config["configurable"]["thread_id"]
    # If a summary task and the next request for the same thread arrive, the lock ensures they don't interfere with each other.
    # it is locked in `async with entry.lock` within the `thread_lock` context manager instead of the whole `thread_lock` function
    async with app.state.graph_tasks.thread_lock(thread_id):
        if not app.state.langfuse:
            yield config
            return
        config = {**config, "callbacks": [CallbackHandler()], "run_name": run_name}
        with propagate_attributes(
            trace_name=LANGFUSE_CSA_TRACE_NAME,
            user_id=user_id,
            session_id=thread_id,
            tags=tags,
            metadata={"graph": "customer_support", "invoke_from": invoke_from},
        ):
            yield config


async def _locked_ainvoke(app, graph_input: dict, config: dict, *, run_name: str, tags: list[str],
                          invoke_from: str, user_id: str | None) -> dict:
    """Invoke the customer-support graph inside `_graph_run_scope` (thread lock + LangFuse)."""
    async with _graph_run_scope(app, config, run_name=run_name, tags=tags, invoke_from=invoke_from,
                                user_id=user_id) as run_config:
        return await app.state.support_graph.ainvoke(graph_input, run_config)


async def _locked_astream(app, graph_input: dict, config: dict, *, run_name: str, tags: list[str],
                          invoke_from: str, user_id: str | None, on_message: MessageHandler) -> dict:
    """CSA-28: `_locked_ainvoke`, streamed. Every LLM token piece and message of the run goes to `on_message`
    (message, metadata); returns the final state, the same dict `ainvoke` returns. The nodes are unchanged: under
    stream_mode="messages", LangGraph streams their `ainvoke` LLM calls."""
    state = None
    async with _graph_run_scope(app, config, run_name=run_name, tags=tags, invoke_from=invoke_from,
                                user_id=user_id) as run_config:
        async for part in app.state.support_graph.astream(graph_input, run_config, stream_mode=["messages", "values"],
                                                          version="v2"):
            if part["ns"]:  # no subgraphs today; never mistake one's state or tokens for ours
                continue
            if part["type"] == "messages":
                on_message(*part["data"])
            elif part["type"] == "values":
                state = part["data"]
    if state is None:
        raise RuntimeError(f"Graph run {run_name} returned no state")
    return state


STREAM_TAG = "stream"


def _stream_chat_turn(request: Request, graph_input: dict, config: dict, *, spec: ChatStreamSpec, run: dict,
                      build_final: Callable[[dict], Awaitable[BaseModel]], error_msg: str,
                      value_error_status: int = 500) -> StreamingResponse:
    """CSA-28: the streaming twin of a chat endpoint, as Server-Sent Events:
    `delta` {text} while the LLM writes the reply (per `spec`), then `final` (the endpoint's non-streaming response,
    built by `build_final` from the final state) or `error` {detail, status}. `status` is what the non-streaming
    endpoint would answer: `value_error_status` for a ValueError (a node's Redis check), else 500.
    The graph runs in its own task (kept and drained by app.state.graph_tasks) that completes even if the client goes
    away, so the checkpoint never holds a question without its answer. Call it only after the endpoint's pre-checks:
    those must stay HTTP errors, and once the stream has started the status is 200."""
    queue: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue()
    streamer = ResponseStreamer(spec)

    def on_message(message, metadata: dict) -> None:
        if text := streamer.feed(chunk_text(spec, message, metadata)):
            queue.put_nowait(("delta", {"text": text}))

    async def produce() -> None:
        try:
            # The `stream` tag tells a streamed turn from a non-streamed one in Langfuse (same trace and run names).
            state = await _run_graph(request, graph_input, config, on_message=on_message,
                                         **{**run, "tags": [*run["tags"], STREAM_TAG]})
            queue.put_nowait(("final", (await build_final(state)).model_dump(mode="json")))
        except Exception as exc:
            logger.exception(error_msg)
            status = value_error_status if isinstance(exc, ValueError) else 500
            queue.put_nowait(("error", {"detail": f"{error_msg}: {exc}", "status": status}))
        finally:
            queue.put_nowait(None)

    request.app.state.graph_tasks.schedule(produce())

    async def events() -> AsyncIterator[tuple[str, dict]]:
        while (event := await queue.get()) is not None:
            yield event

    return sse_wrapper(events())


async def _background_summarize(app, config: dict, user_id: str | None) -> None:
    """CSA-30: the coroutine run by `asyncio.create_task` after a request flow marked `summarize_due`. It invokes the
    graph directly (route_branch -> summarize_node), in its own LangFuse trace (input `{"summarize_due": True}`;
    Exit's is `{"summarize_on_exit": True}`). Errors are logged, never raised: the customer already has the response,
    and the next summary trigger or Exit summarizes the same messages again."""
    try:
        # It got to go through _locked_ainvoke, otherwise it neither acquire the thread lock for synchronization nor log langfuse trace
        await _locked_ainvoke(app, {"summarize_due": True}, config, run_name="summarize_due",
                              tags=["summarize", "background"], invoke_from="summarize_due", user_id=user_id)
    except Exception:
        logger.exception("Background summary failed for thread %s", config["configurable"]["thread_id"])


async def invoke_general_others_workflow(support: GeneralSupportRequest, request: Request) -> GenericResponse:
    graph = request.app.state.support_graph
    check_context_owner(request, support.customer_context)
    if support.thread_id:
        await check_thread_owner(graph, support.thread_id, request)
    thread_id = support.thread_id if support.thread_id else str(uuid.uuid4())
    config = {"configurable": {"thread_id": thread_id}}
    initial_state = {
            # general_inquiry is the content of the latest HumanMessage, there is no need to keep it in the state.
            "messages": [HumanMessage(content= support.general_inquiry)],
            "customer_context": support.customer_context,
            "support_category": "general_others",
            "general_issue_escalated": False,
            "escalation_reason": None,
            "general_issue_resolved": False,
    }
    # {history, human_reviews}
    memory_dict = await group_memory(store= graph.store, user_id= support.customer_context.customer_id, thread_id= support.thread_id)
    # Remove history as SystemMessage so that summary won't include history
    if memory_dict:
        initial_state.update(memory_dict)
    try:
        customer_support_state = await _run_graph(request, initial_state, config, run_name="general_others",
            tags=["general_others"], invoke_from="general_others")
        return GenericResponse(
           thread_id=thread_id,
           response=customer_support_state["response"],
        )

    except Exception as exc:
        error_msg = "Error starting customer-support general-inquiry"
        logger.exception(error_msg)
        raise HTTPException(status_code=500, detail=f"{error_msg}: {exc}")
    
async def invoke_order_init_workflow(support: OrderInitRequest, request: Request) -> OrderInitResponse:
    graph = request.app.state.support_graph
    check_context_owner(request, support.customer_context)
    if support.thread_id:
        await check_thread_owner(graph, support.thread_id, request)
    thread_id = support.thread_id if support.thread_id else str(uuid.uuid4())
    config = {"configurable": {"thread_id": thread_id}}
            
    # We can add "human_escalates" later. history is pretty steady. However, external human_reviews and human_escalates can come any time.
    memory_dict = await group_memory(store= graph.store, user_id= support.customer_context.customer_id, thread_id= support.thread_id)
    # Remove history as SystemMessage so that summary won't include history
    initial_state = {
            "messages": [HumanMessage(content= f"Order inquiry: {support.order_number_provided}")],
            "customer_context": support.customer_context,
            "support_category": "order_inquiry",
            "order_number_provided": support.order_number_provided,
            "target_order": None,
            "order_is_revisit": False,
            "order_has_refund_request": False,
            "order_issue_escalated": False,
            "order_issue_resolved": False,
            "order_turns": 0,
            "order_prior_topic": None,
            "escalation_reason": None,
            "summarize_on_exit": False,
    }
    if memory_dict:
        initial_state.update(memory_dict)
    try:
        customer_support_state = await _run_graph(request, initial_state, config, run_name="order_inquiry",
            tags=["order_inquiry", "init"], invoke_from="order_init")
        return OrderInitResponse(
            thread_id=thread_id,
            target_order= customer_support_state["target_order"],
            response=customer_support_state["response"],
        )
    except Exception as exc:
        error_msg = "Error initializing customer-support order_inquiry"
        logger.exception(error_msg)
        raise HTTPException(status_code=500, detail=f"{error_msg}: {exc}")
    
ORDER_CONTINUE_RUN = dict(run_name="order_inquiry", tags=["order_inquiry", "chat"], invoke_from="order_continue")
ORDER_CONTINUE_ERROR = "Error continuing customer-support order_inquiry"


async def invoke_order_continue_workflow(support: GenericChatInput, request: Request) -> GenericResponse:
    config, initial_state = await _prepare_order_continue(support, request)
    try:
        customer_support_state = await _run_graph(request, initial_state, config, **ORDER_CONTINUE_RUN)
        return await _order_continue_response(support.thread_id, customer_support_state)
    except Exception as exc:
        logger.exception(ORDER_CONTINUE_ERROR)
        raise HTTPException(status_code=500, detail=f"{ORDER_CONTINUE_ERROR}: {exc}")


async def stream_order_continue_workflow(support: GenericChatInput, request: Request) -> StreamingResponse:
    """CSA-28: `invoke_order_continue_workflow` as Server-Sent Events; `final` is its GenericResponse."""
    config, initial_state = await _prepare_order_continue(support, request)
    return _stream_chat_turn(request, initial_state, config, spec=ORDER_CHAT_STREAM, run=ORDER_CONTINUE_RUN,
                             build_final=lambda state: _order_continue_response(support.thread_id, state),
                             error_msg=ORDER_CONTINUE_ERROR)


async def _order_continue_response(thread_id: str, state: dict) -> GenericResponse:
    # async because a chat's `build_final` may read Redis (the return/ refund chat's rr_in_process).
    return GenericResponse(thread_id=thread_id, response=state["response"])


async def _prepare_order_continue(support: GenericChatInput, request: Request) -> tuple[dict, dict]:
    """The checks (HTTP errors) and the graph input of an order chat turn: (config, initial_state)."""
    graph = request.app.state.support_graph
    thread_id = support.thread_id
    await check_thread_owner(graph, thread_id, request)
    config = {"configurable": {"thread_id": thread_id}}

    # Guard against a thread_id that was never initialized via /order/init (or whose init failed to find
    # an order): route_branch/order_continue_chat_node assume target_order is already populated, so without
    # this check a stale/uninitialized thread_id would crash the graph instead of returning a clear error.
    existing_state = await graph.aget_state(config)
    if not existing_state.values.get("target_order") or not existing_state.values.get("customer_context"):
        raise HTTPException(
            status_code=400,
            detail="Order inquiry session not found or expired. Please restart from the order selection screen.",
        )
    initial_state = {
        "messages": [HumanMessage(content= support.user_conversation)],
        # Every endpoint sets its own category (route_branch dispatches on it). Without this, a thread that last
        # visited the exchange/return or return/refund screens would route an order chat message to that flow.
        "support_category": "order_inquiry",
    }

    # history is pretty steady and has been captured in initial states. We like to capture only the latest external human_reviews and human_escalates.
    memory_dict = await group_memory(store= graph.store, user_id= existing_state.values.get("customer_context").customer_id, thread_id= thread_id, include_history=False)
    if memory_dict:
        initial_state.update(memory_dict)
    return config, initial_state

async def invoke_exchange_return_recommendation_workflow(exchange_return_reason: ExchangeOrReturnInput, request: Request) -> ExchangeOrReturnOutput:
    graph = request.app.state.support_graph
    thread_id = exchange_return_reason.thread_id
    await check_thread_owner(graph, thread_id, request)
    config = {"configurable": {"thread_id": thread_id}}

    # Guard against a thread_id that was never initialized via /order/init: this node reads
    # state["order_number_provided"] without a fallback, so a missing/stale thread_id would
    # otherwise crash the graph instead of returning a clear error.
    existing_state = await graph.aget_state(config)
    if not existing_state.values.get("target_order"):
        raise HTTPException(
            status_code=400,
            detail="Order inquiry session not found or expired. Please restart from the order selection screen.",
        )
    messages = []
    messages.append(HumanMessage(content= f"The customers' exchange/ return reason: {exchange_return_reason.reason_option.value}"))
    initial_state = {
        "messages": messages,
        "support_category": "exchange_or_return",
        "exchange_return_reason": exchange_return_reason,
        "special_exchange_handling": False,
        "escalation_reason": None,   
    }     
    try:
        customer_support_state = await _run_graph(request, initial_state, config, run_name="exchange_or_return",
            tags=["exchange_or_return"], invoke_from="exchange_return_recommendation")
        return ExchangeOrReturnOutput(
            thread_id=thread_id,
            response=customer_support_state["response"],
            special_exchange_handling=customer_support_state["special_exchange_handling"],
        )
    except Exception as exc:
        error_msg = "Error getting exchange or return recommendation based upon the given reason"
        logger.exception(error_msg)
        raise HTTPException(status_code=500, detail=f"{error_msg}: {exc}")


async def invoke_return_refund_init_workflow(order_to_return: OrderToReturn, request: Request) -> InitialReturnRefundResponse:
    graph = request.app.state.support_graph
    thread_id = order_to_return.thread_id
    await check_thread_owner(graph, thread_id, request)
    config = {"configurable": {"thread_id": thread_id}}
    existing_state = await graph.aget_state(config)       
    try:
        # verify if the target order and order to return are in a valid state to start a return refund.
        target_order: Order = existing_state.values.get("target_order")
        check_if_order_to_return_in_valid_state(order_to_return, target_order)
        # One CSA refund request per order: initial_return_refund_decision_node raises ValueError (400) if the order's
        # request has left `pending`, and adopts a `pending` one.
        initial_state = {
            "messages": [HumanMessage(content= f"Initialize return refund: {target_order.order_id}")],
            "support_category": "return_refund",
            "order_to_return": order_to_return,
            **blank_return_refund_state(),
        }
        memory_dict = await group_memory(store= graph.store, user_id= existing_state.values.get("customer_context").customer_id, thread_id= thread_id, include_history=False)
        if memory_dict:
            initial_state.update(memory_dict)
        customer_support_state = await _run_graph(request, initial_state, config, run_name="return_refund",
            tags=["return_refund", "init"], invoke_from="return_refund_init")

        rr_in_process = await request.app.state.redis_adapter.retrieve_refund_request(customer_support_state["rr_id_in_process"])
        return InitialReturnRefundResponse(
            thread_id = thread_id,
            response = customer_support_state["response"],
            initial_return_refund_decision = customer_support_state["initial_return_refund_decision"],
            rr_in_process = rr_in_process,
            rr_being_processed = customer_support_state["rr_being_processed"],
        )
    except ValueError as verr:
        error_msg = f"Error start a return refund request for thread: {order_to_return.thread_id}"
        logger.exception(error_msg)
        raise HTTPException(status_code=400, detail=f"{error_msg}: {verr}")
    except Exception as exc:
        error_msg = f"Error start a return refund request for thread: {order_to_return.thread_id}"
        logger.exception(error_msg)
        raise HTTPException(status_code=500, detail=f"{error_msg}: {exc}")

async def invoke_return_refund_process_workflow(request_to_process: ReturnRefundProcessRequest, request: Request) -> ReturnRefundProcessResponse:
    graph = request.app.state.support_graph
    thread_id = request_to_process.thread_id
    await check_thread_owner(graph, thread_id, request)
    config = {"configurable": {"thread_id": thread_id}}
    existing_state = await graph.aget_state(config)
    rr_id_in_process = existing_state.values.get("rr_id_in_process")
    if not rr_id_in_process:
        raise HTTPException(
            status_code=400,
            detail="Return/ refund session not found or expired. Please Exit and re-login.",
        )
    if existing_state.values.get("rr_being_processed"):
        raise HTTPException(
            status_code=400,
            detail="This return/ refund request has already been processed.",
        )
    try:
        message = HumanMessage(content= f"Please process return refund for order id: {existing_state.values.get('order_number_provided')}")
        initial_state = {
            "messages": [message],
            "proceed_to_process_return_refund": True,
            "notes_for_human_review_override": request_to_process.notes_for_human_review_override
        }
        customer_support_state = await _run_graph(request, initial_state, config, run_name="return_refund",
            tags=["return_refund", "process"], invoke_from="return_refund_process")
        
        rr_in_process = await request.app.state.redis_adapter.retrieve_refund_request(customer_support_state["rr_id_in_process"])
        turn_off_slack_integration_for_test = request_to_process.turn_off_slack_integration_for_test
        if rr_in_process and rr_in_process.status == "wait_for_manual_review" and integrate_slack and not turn_off_slack_integration_for_test:
            from adapters.slack_adapter import send_interactive_blocks_payload
            await send_interactive_blocks_payload(rr_in_process)
        # rr_in_process is a snapshot: it can change after a CSR presses Approve/Reject/Flag in Slack
        # while the status is wait_for_manual_review.
        return ReturnRefundProcessResponse(
            thread_id = thread_id,
            response = customer_support_state["response"],
            rr_in_process = rr_in_process,
            rr_being_processed = customer_support_state["rr_being_processed"],
        )
    except Exception as exc:
        error_msg = f"Error process a return refund request for the order: {existing_state.values.get('order_number_provided')}"
        logger.exception(error_msg)
        # ValueError: the node found the request gone from Redis or no longer `pending`.
        raise HTTPException(status_code=400 if isinstance(exc, ValueError) else 500, detail=f"{error_msg}: {exc}")

RETURN_REFUND_CHAT_RUN = dict(run_name="return_refund", tags=["return_refund", "chat"], invoke_from="return_refund_chat")


def _return_refund_chat_error(thread_id: str) -> str:
    return f"Error chat about a return refund request for thread: {thread_id}"


async def invoke_return_refund_chat_workflow(support: GenericChatInput, request: Request) -> ReturnRefundChatResponse:
    config, initial_state, rr_id_in_process = await _prepare_return_refund_chat(support, request)
    try:
        customer_support_state = await _run_graph(request, initial_state, config, **RETURN_REFUND_CHAT_RUN)
        return await _return_refund_chat_response(request, support.thread_id, rr_id_in_process, customer_support_state)
    except Exception as exc:
        error_msg = _return_refund_chat_error(support.thread_id)
        logger.exception(error_msg)
        # ValueError: the node found the request gone from Redis.
        raise HTTPException(status_code=400 if isinstance(exc, ValueError) else 500, detail=f"{error_msg}: {exc}")


async def stream_return_refund_chat_workflow(support: GenericChatInput, request: Request) -> StreamingResponse:
    """CSA-28: `invoke_return_refund_chat_workflow` as Server-Sent Events; `final` is its ReturnRefundChatResponse."""
    config, initial_state, rr_id_in_process = await _prepare_return_refund_chat(support, request)
    return _stream_chat_turn(
        request, initial_state, config, spec=RETURN_REFUND_CHAT_STREAM, run=RETURN_REFUND_CHAT_RUN,
        build_final=lambda state: _return_refund_chat_response(request, support.thread_id, rr_id_in_process, state),
        error_msg=_return_refund_chat_error(support.thread_id), value_error_status=400)


async def _return_refund_chat_response(request: Request, thread_id: str, rr_id_in_process: int,
                                       state: dict) -> ReturnRefundChatResponse:
    # Re-read after the graph: a Slack decision may have changed the status, and the UI shows this copy.
    rr_in_process = await request.app.state.redis_adapter.retrieve_refund_request(rr_id_in_process)
    return ReturnRefundChatResponse(
        thread_id=thread_id,
        response=state["response"],
        request_human_review_return_refund=state["request_human_review_return_refund"],
        rr_in_process=rr_in_process,
    )


async def _prepare_return_refund_chat(support: GenericChatInput, request: Request) -> tuple[dict, dict, int]:
    """The checks (HTTP errors) and the graph input of a return/ refund chat turn: (config, initial_state,
    rr_id_in_process)."""
    graph = request.app.state.support_graph
    thread_id = support.thread_id
    await check_thread_owner(graph, thread_id, request)
    config = {"configurable": {"thread_id": thread_id}}
    existing_state = await graph.aget_state(config)
    rr_id_in_process = existing_state.values.get("rr_id_in_process")
    if not rr_id_in_process:
        raise HTTPException(
            status_code=400,
            detail="Return/ refund session not found or expired. Please Exit and re-login.",
        )
    initial_state = {
        "messages": [HumanMessage(content=support.user_conversation)],
        "desire_to_chat_return_refund": True,
    }
    memory_dict = await group_memory(store=graph.store, user_id=existing_state.values.get("customer_context").customer_id,
                                     thread_id=thread_id, include_history=False)
    if memory_dict:
        initial_state.update(memory_dict)
    return config, initial_state, rr_id_in_process

async def invoke_return_refund_cancel_workflow(cancel: ReturnRefundCancelRequest, request: Request) -> GenericResponse:
    graph = request.app.state.support_graph
    thread_id = cancel.thread_id
    await check_thread_owner(graph, thread_id, request)
    config = {"configurable": {"thread_id": thread_id}}
    existing_state = await graph.aget_state(config)
    rr_id_in_process = existing_state.values.get("rr_id_in_process")
    # State-only guards, answered 400 before the try (an HTTPException inside it would turn into a 500). Redis is read
    # once, by the node's compare-and-set on `pending`.
    if not rr_id_in_process:
        raise HTTPException(status_code=400, detail="Return/ refund session not found or expired. Please Exit and re-login.")
    if existing_state.values.get("rr_being_processed"):
        raise HTTPException(status_code=400, detail="Only a return/ refund request that has not been processed can be canceled.")
    error_msg = f"Error cancel the return refund request #{rr_id_in_process}"
    try:
        initial_state = {
            "messages": [HumanMessage(content=f"Please cancel my return refund request #{rr_id_in_process}")],
            "support_category": "return_refund",
            "proceed_to_cancel_return_refund": True,
        }
        customer_support_state = await _run_graph(request, initial_state, config, run_name="return_refund",
            tags=["return_refund", "cancel"], invoke_from="return_refund_cancel")
        return GenericResponse(thread_id=thread_id, response=customer_support_state["response"])
    except Exception as exc:
        logger.exception(error_msg)
        # ValueError: the request is gone from Redis, or it left `pending` (a Slack decision, a concurrent /process).
        raise HTTPException(status_code=400 if isinstance(exc, ValueError) else 500, detail=f"{error_msg}: {exc}")

async def retrieve_refund_request(refund_request_id: int, request: Request) -> RefundRequest | None:
    session_email(request)  # 401 if not signed in (before touching Redis)
    try:
        refund_request = await request.app.state.redis_adapter.retrieve_refund_request(refund_request_id, csa_only=True)
    except Exception as exc:
        error_msg = f"Error retrieving refund request by ID: {refund_request_id}"
        logger.exception(error_msg)
        raise HTTPException(status_code=500, detail=f"{error_msg}: {exc}")
    # Ids are sequential and guessable: someone else's request looks exactly like a missing one (null),
    # so the endpoint cannot be used to discover which ids exist.
    if refund_request is None or not owns_refund_request(request, refund_request):
        return None
    return refund_request

async def retrieve_refund_requests_by_order(order_id: int, request: Request) -> list[RefundRequest]:
    session_email(request)
    try:
        refund_requests = await request.app.state.redis_adapter.retrieve_refund_requests_by_order(order_id, csa_only=True)
    except Exception as exc:
        error_msg = f"Error retrieving refund requests by order ID: {order_id}"
        logger.exception(error_msg)
        raise HTTPException(status_code=500, detail=f"{error_msg}: {exc}")
    return [rr for rr in refund_requests if owns_refund_request(request, rr)]
       
async def invoke_summarize_on_exit(support: SummarizeOnExit, request: Request):
    graph = request.app.state.support_graph
    thread_id = support.thread_id
    await check_thread_owner(graph, thread_id, request)
    config = {"configurable": {"thread_id": thread_id}}
    try:
        await _run_graph(request, {"summarize_on_exit": True}, config, run_name="summarize_on_exit",
            tags=["summarize"], invoke_from="summarize_on_exit")
    except Exception as exc:
        error_msg = "Error summarize on exit"
        logger.exception(error_msg)
        raise HTTPException(status_code=500, detail=f"{error_msg}: {exc}")
                
    
        
# Will Reducer rules of GraphState apply to Langgraph invoke action?
# Yes, reducer rules defined in your graph state absolutely apply when calling the invoke action 
# (as well as ainvoke, stream, and update_state)
# In another word, API calls can append HumanMessage and update a few state variable at the same time.

