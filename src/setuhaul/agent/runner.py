"""Run one driver message through the graph: thread bookkeeping, a per-thread lease, replay safety, the root trace span.

`run_turn` is the entry B10 (driver app) and B11 (notification channel) call. The message id must be globally unique
(it is the chat_messages primary key and the idempotency anchor of every write tool); one is generated when the
channel has none. Sending the same message id twice returns the first reply and changes nothing.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text

from setuhaul import db, leases
from setuhaul.agent.graph import build_graph
from setuhaul.agent.nodes import Deps
from setuhaul.agent.state import turn_input
from setuhaul.metering import record_usage
from setuhaul.tracing import start_root_span

log = logging.getLogger(__name__)


@dataclass
class TurnResult:
    reply: str | None
    outcome: str
    request_id: str
    message_id: str
    thread_id: str
    shipment_id: str | None = None
    tool_log: list[dict[str, Any]] = field(default_factory=list)
    escalation_id: str | None = None
    replayed: bool = False


def make_checkpointer(engine, *, setup: bool = True):
    """Postgres checkpointer on the same database. Returns (saver, pool); close the pool on shutdown."""
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    conninfo = engine.url.render_as_string(hide_password=False).replace("+psycopg", "", 1)
    pool = ConnectionPool(conninfo, max_size=10, open=True,
                          kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
    saver = PostgresSaver(pool)
    if setup:
        saver.setup()
    return saver, pool


def ensure_thread(engine, clock, *, thread_id: str, driver_id: str) -> None:
    with db.transaction(engine) as conn:
        conn.execute(text(
            "INSERT INTO chat_threads (thread_id, driver_id, opened_at, thread_status, thread_intent) "
            "VALUES (:t, :d, :now, 'OPEN', 'UNKNOWN') ON CONFLICT (thread_id) DO NOTHING"),
            {"t": thread_id, "d": driver_id, "now": clock.now()})
        owner = conn.execute(text("SELECT driver_id FROM chat_threads WHERE thread_id = :t"), {"t": thread_id}).scalar_one()
    if owner != driver_id:
        raise PermissionError("thread belongs to another driver")


def run_turn(deps: Deps, graph, *, driver_id: str, thread_id: str, text_in: str, message_id: str | None = None,
             request_id: str | None = None) -> TurnResult:
    engine, clock = deps.engine, deps.clock
    message_id = message_id or f"MSG-D-{uuid.uuid4().hex}"
    ensure_thread(engine, clock, thread_id=thread_id, driver_id=driver_id)
    st = deps.settings
    # one run at a time per conversation (the checkpoint is per thread): a lease row, not a held connection
    with leases.lease(engine, f"chat:{thread_id}", ttl_s=st.chat_turn_lease_seconds, wait_s=st.chat_turn_wait_seconds,
                      poll_ms=st.chat_turn_poll_ms):
        return _run_locked(deps, graph, driver_id, thread_id, text_in, message_id, request_id)


def _run_locked(deps, graph, driver_id, thread_id, text_in, message_id, request_id) -> TurnResult:
    engine, clock = deps.engine, deps.clock
    with engine.connect() as conn:
        prior = conn.execute(text(
            "SELECT m.message_text, m.chat_message_id FROM chat_messages m WHERE m.thread_id = :t "
            "AND m.sender_type = 'AGENT' AND m.external_message_id = :e"),
            {"t": thread_id, "e": f"reply-to:{message_id}"}).first()
    if prior is not None:
        return TurnResult(reply=prior.message_text, outcome="REPLAYED", request_id=request_id or "", message_id=message_id,
                          thread_id=thread_id, replayed=True)
    config = {"configurable": {"thread_id": thread_id}}
    with start_root_span("chat.run", kind="chat", request_id=request_id, thread_id=thread_id,
                         message_id=message_id[:64]) as root:
        rid = root.attributes["request_id"]
        final = graph.invoke(turn_input(driver_id=driver_id, thread_id=thread_id, message_id=message_id, text=text_in),
                             config)
        outcome = final.get("outcome") or "UNKNOWN"
        root.set_attribute("outcome", outcome)
        root.set_attribute("tool_calls", int(final.get("tool_calls_turn") or 0))
        root.set_attribute("llm_calls", int(final.get("agent_iterations") or 0))
        if final.get("shipment_id"):
            root.set_attribute("shipment_id", final["shipment_id"])
        try:
            with db.transaction(engine) as conn:
                record_usage(conn, clock, component="agent_graph", unit="graph_run", quantity=1,
                             shipment_id=final.get("shipment_id"), thread_id=thread_id,
                             attributes={"graph_run_id": rid, "request_id": rid, "status": outcome})
        except Exception:  # noqa: BLE001 - metering never breaks a reply, but is never silent
            log.error("graph_run metering failed (trace_id=%s request_id=%s thread_id=%s)", final.get("shipment_id"), rid,
                      thread_id, exc_info=True)
    return TurnResult(reply=final.get("reply"), outcome=outcome, request_id=rid, message_id=message_id,
                      thread_id=thread_id, shipment_id=final.get("shipment_id"), tool_log=list(final.get("tool_log") or []),
                      escalation_id=final.get("escalation_id"))


def build_runner(deps: Deps, checkpointer=None):
    """-> (graph, run) where run(driver_id=, thread_id=, text_in=, message_id=None) -> TurnResult."""
    graph = build_graph(deps, checkpointer)

    def run(**kw) -> TurnResult:
        return run_turn(deps, graph, **kw)

    return graph, run
