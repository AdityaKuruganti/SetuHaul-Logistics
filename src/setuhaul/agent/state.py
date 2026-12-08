"""Graph state (dev plan 5a). Only plain JSON types plus LangChain messages, so the Postgres checkpointer can store it.

Booking facts here are a cache for guards: `load_context` re-reads them from the database at the start of every turn
and the guards never treat this state as the truth about a booking.
"""
from __future__ import annotations

from typing import Annotated, Any, TypedDict

from langgraph.graph.message import add_messages


class AgentState(TypedDict, total=False):
    messages: Annotated[list, add_messages]
    # ---- identity (set per message by the runner)
    driver_id: str
    thread_id: str
    message_id: str
    driver_text: str  # the raw driver message of THIS turn (explicit-yes is checked on it)
    # ---- conversation state that survives between turns
    shipment_id: str | None  # the load the thread is bound to (or the driver's only open load); None until chosen
    shown_options: dict[str, str]  # option_id -> ISO time it was read. Nothing is reserved by showing it
    last_offered_options: list[dict[str, Any]]  # the last numbered offer list (code-built); mapped to option_ids next turn
    active_hold: dict[str, str] | None  # {claim_id, expires_at}, re-derived from the DB every turn
    pending_cancel: dict[str, str] | None  # {token, expires_at, message_id of the turn that asked}
    # ---- read from the DB by load_context every turn
    takeover: bool
    loads: list[dict[str, Any]]
    needs_shipment_choice: bool
    context: dict[str, Any]  # what the system prompt shows the LLM (times are facility local)
    snapshot_facts: dict[str, list[str]]  # times / docks / statuses present in the DB snapshot
    # ---- per turn (reset by the runner)
    route: str
    reply: str | None
    reply_is_template: bool
    outcome: str | None  # REPLIED | ESCALATED | TAKEOVER_FORWARDED | INPUT_TOO_LONG
    escalation: dict[str, Any] | None  # {trigger_code, summary_code, facts}: why the escalate node runs
    escalation_id: str | None
    tool_calls_turn: int
    agent_iterations: int
    guard_fails: int
    offered_options: list[dict[str, Any]]  # THIS turn's numbered offer list (n, option_id, dock_code, window_*, slot_count, timezone)
    tool_results_this_turn: list[dict[str, Any]]
    turn_facts: dict[str, list[str]]
    pending_calls: list[dict[str, Any]]
    tool_log: list[dict[str, Any]]  # [{tool, outcome, blocked}] of this turn, for tests / evals / the run view


def turn_input(*, driver_id: str, thread_id: str, message_id: str, text: str) -> dict[str, Any]:
    """Everything that resets for a new driver message. `messages` is not reset: it is the thread's history."""
    return {
        "driver_id": driver_id, "thread_id": thread_id, "message_id": message_id, "driver_text": text,
        "route": "", "reply": None, "reply_is_template": False, "outcome": None, "escalation": None,
        "escalation_id": None, "tool_calls_turn": 0, "agent_iterations": 0, "guard_fails": 0,
        "tool_results_this_turn": [], "offered_options": [], "turn_facts": {"times": [], "docks": [], "statuses": []},
        "pending_calls": [], "tool_log": [],
    }
