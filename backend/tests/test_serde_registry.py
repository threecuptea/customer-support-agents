"""CSA-32: the checkpoint serializer in shared/serde_registry.py.

`get_checkpoint_serde()` passes an explicit `allowed_msgpack_modules`, which makes LangGraph's serializer strict
whatever LANGGRAPH_STRICT_MSGPACK says: a type missing from the list is NOT just warned about, it is blocked and
comes back from the checkpoint as a plain dict, so `state["customer_context"].latest_orders` raises AttributeError.
These tests pin both halves: every type graph state can hold is registered, and registered types come back as
themselves, through the serializer directly and through a real checkpointer (in-memory and sqlite, like demo mode).
"""
import asyncio
import typing
import uuid
from datetime import datetime, timezone
from enum import Enum

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel

from models.customer_support_model import (
    CustomerContext,
    CustomerSupportState,
    ExchangeOrReturnInput,
    ExchangeReturnReason,
    ItemToReturn,
    Order,
    OrderItem,
    OrderRefundStatus,
    OrderToReturn,
    ReturnRefundInitialDecision,
)
from shared.serde_registry import get_checkpoint_serde

THREAD_ID = "serde-thread"
DELIVERED = datetime(2026, 11, 20, 15, 30, tzinfo=timezone.utc)


def _order() -> Order:
    return Order(
        order_id=1001,
        order_date=datetime(2026, 11, 15, 9, 0, tzinfo=timezone.utc),
        total_amount_incl_tax=108.25,
        tax_applied_rate=0.0825,
        status="delivered",
        delivery_date=DELIVERED,
        items=[
            OrderItem(product_id="P-1", product_name="Rain jacket", supplier_name="Acme", unit_price=60.0, number_units=1),
            OrderItem(product_id="P-2", product_name="Wool socks", supplier_name="Acme", unit_price=20.0, number_units=2,
                      nonrefundable_item=True, nonrefundable_reason="intimate item"),
        ],
    )


def _customer_context() -> CustomerContext:
    return CustomerContext(customer_id=7, title="Ms.", first_name="Ada", last_name="Lovelace",
                           email="ada@example.com", latest_orders=[_order()])


def _order_to_return() -> OrderToReturn:
    return OrderToReturn(thread_id=THREAD_ID, items=[ItemToReturn(product_id="P-1", qty=1)])


def _state_values() -> dict:
    """The model-typed values a return/refund thread puts in CustomerSupportState."""
    return {
        "customer_context": _customer_context(),
        "target_order": _order(),
        "order_to_return": _order_to_return(),
        "exchange_return_reason": ExchangeOrReturnInput(
            thread_id=THREAD_ID, reason_option=ExchangeReturnReason.WRONG_SIZE_OR_FIT),
        "initial_return_refund_decision": ReturnRefundInitialDecision(
            order_refund_status=OrderRefundStatus.ORDER_AUTO_REFUNDABLE),
    }


def _assert_round_tripped(values: dict) -> None:
    """Same type (not a dict) and same content as what went in, including nested models and tz-aware datetimes."""
    expected = _state_values()
    for key, original in expected.items():
        assert type(values[key]) is type(original), f"{key} came back as {type(values[key]).__name__}"
        assert values[key] == original, key
    # Attribute access is what the workflow does; a blocked type would fail exactly here.
    ctx = values["customer_context"]
    assert isinstance(ctx.latest_orders[0], Order)
    assert isinstance(ctx.latest_orders[0].items[0], OrderItem)
    assert ctx.latest_orders[0].delivery_date == DELIVERED
    assert isinstance(values["order_to_return"].items[0], ItemToReturn)
    assert values["exchange_return_reason"].reason_option is ExchangeReturnReason.WRONG_SIZE_OR_FIT
    assert values["initial_return_refund_decision"].order_refund_status is OrderRefundStatus.ORDER_AUTO_REFUNDABLE


# ---------------------------------------------------------------------------------------------------------------------
# The allow-list covers graph state
# ---------------------------------------------------------------------------------------------------------------------

def _checked_types(tp, seen: set, top_level: bool) -> set[type]:
    """The types the allow-list is consulted for, reachable from a state field's annotation.

    LangGraph stores a Pydantic value as (module, class, model_dump()). model_dump() turns NESTED models into plain
    dicts (the outer class rebuilds them by validation), so only the model held directly in a state field is checked.
    Enum members survive model_dump(), so enums are checked at any depth.
    """
    found: set[type] = set()
    if isinstance(tp, Enum):  # Literal[SomeEnum.MEMBER]
        tp = type(tp)
    if isinstance(tp, type) and tp.__module__.startswith("models."):
        if issubclass(tp, Enum):
            found.add(tp)
        elif issubclass(tp, BaseModel):
            if top_level:
                found.add(tp)
            if tp not in seen:  # nested models are not checked themselves, but their enums are
                seen.add(tp)
                for field in tp.model_fields.values():
                    found |= _checked_types(field.annotation, seen, top_level=False)
        return found
    for arg in typing.get_args(tp):  # list[...], X | None, Literal[...], Annotated[...]
        found |= _checked_types(arg, seen, top_level)
    return found


def test_every_model_and_enum_in_graph_state_is_registered():
    """Adding a new model/enum field to CustomerSupportState without registering it fails here, not in production."""
    allowed = get_checkpoint_serde()._allowed_msgpack_modules
    seen: set = set()
    in_state: set[type] = set()
    for annotation in typing.get_type_hints(CustomerSupportState).values():
        in_state |= _checked_types(annotation, seen, top_level=True)

    # Exactly what a real checkpoint consults (probed with a spy on the allow-list, CSA-32).
    assert in_state == {CustomerContext, Order, OrderToReturn, ExchangeOrReturnInput, ReturnRefundInitialDecision,
                        ExchangeReturnReason, OrderRefundStatus}
    missing = sorted(f"('{t.__module__}', '{t.__name__}')" for t in in_state if (t.__module__, t.__name__) not in allowed)
    assert not missing, f"Add to shared/serde_registry.py: {', '.join(missing)}"


def test_unregistered_type_is_blocked_and_comes_back_as_dict():
    """Documents why the registry matters: the explicit allow-list is strict, so a missing type silently becomes a dict."""
    class NotRegistered(BaseModel):
        x: int = 1

    serde = get_checkpoint_serde()
    out = serde.loads_typed(serde.dumps_typed({"v": NotRegistered()}))
    assert out == {"v": {"x": 1}}


# ---------------------------------------------------------------------------------------------------------------------
# Round trips
# ---------------------------------------------------------------------------------------------------------------------

def test_serde_round_trips_customer_context_and_order_to_return():
    serde = get_checkpoint_serde()
    _assert_round_tripped(serde.loads_typed(serde.dumps_typed(_state_values())))


def _build_graph(checkpointer):
    """One node that writes the model-typed state values, so they are saved in a real checkpoint."""
    def write_models(state: CustomerSupportState) -> dict:
        return _state_values()

    builder = StateGraph(CustomerSupportState)
    builder.add_node("write_models", write_models)
    builder.add_edge(START, "write_models")
    builder.add_edge("write_models", END)
    return builder.compile(checkpointer=checkpointer)


async def _write_then_read(checkpointer) -> dict:
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    await _build_graph(checkpointer).ainvoke({"messages": []}, config)
    # A fresh graph over the same checkpointer reads the checkpoint back, as the next request on a thread does.
    snapshot = await _build_graph(checkpointer).aget_state(config)
    return snapshot.values


def test_in_memory_checkpoint_round_trips_state_models():
    """main.py's non-demo, non-Postgres path: InMemorySaver(serde=get_checkpoint_serde())."""
    _assert_round_tripped(asyncio.run(_write_then_read(InMemorySaver(serde=get_checkpoint_serde()))))


def test_sqlite_checkpoint_round_trips_state_models(tmp_path):
    """main.py's demo-mode path: AsyncSqliteSaver with the serde assigned after construction, read back from disk."""
    db = str(tmp_path / "checkpoints.sqlite")

    async def run() -> dict:
        async with AsyncSqliteSaver.from_conn_string(db) as saver:
            saver.serde = get_checkpoint_serde()
            config = {"configurable": {"thread_id": str(uuid.uuid4())}}
            await _build_graph(saver).ainvoke({"messages": []}, config)
        # New connection, as after a restart: the values must come from the sqlite file, not from memory.
        async with AsyncSqliteSaver.from_conn_string(db) as saver:
            saver.serde = get_checkpoint_serde()
            return (await _build_graph(saver).aget_state(config)).values

    _assert_round_tripped(asyncio.run(run()))
