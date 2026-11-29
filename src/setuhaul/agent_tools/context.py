"""What every tool call is given. Built by code (B9's graph), never by the LLM."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Engine

from setuhaul.clock import Clock
from setuhaul.config import Settings


@dataclass(frozen=True)
class ToolContext:
    engine: Engine
    clock: Clock
    settings: Settings
    driver_id: str  # the authenticated driver of this thread (channel / auth, B10); never from the LLM
    thread_id: str
    message_id: str  # the driver message that started this turn (idempotency anchor)
    turn_call_index: int = 0
    # Set by the graph's tool_guard from the CURRENT driver message with `is_explicit_yes`. Never by the LLM.
    explicit_yes: bool = False
    # The cancel token B9 took from a prepare_cancel result (graph state). cancel_booking takes no token argument.
    pending_cancel_token: str | None = None
    # The load this conversation is bound to once the driver chose one ("which load?").
    shipment_id: str | None = None
    # Small summaries of this turn's earlier tool results ({"tool", "outcome", "reasons"}), for escalation hand-offs.
    recent_tool_results: tuple[dict[str, Any], ...] = field(default_factory=tuple)
