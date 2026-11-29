"""Tool registry and the one entry point B9 calls: `call_tool(ctx, name, raw_args)`.

`TOOLS` maps tool name -> ToolSpec. `json_schemas()` gives the LLM-facing definitions (name, description, JSON schema of
the input model; the model never sees driver id, tokens, yes flags or keys because the input models have none).
`call_tool` validates (SCHEMA_ERROR instead of an exception), runs the tool in a span, meters it and never raises:
an unexpected error becomes outcome TOOL_ERROR (reason INTERNAL_ERROR, nothing about the cause leaks to the driver).
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

from setuhaul import db
from setuhaul.agent_tools import schemas as S
from setuhaul.agent_tools import tools as T
from setuhaul.agent_tools.context import ToolContext
from setuhaul.metering import record_usage
from setuhaul.tracing import start_span

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description_for_llm: str
    input_model: type[S.ToolInput]
    output_model: type[S.ToolOutput]
    fn: Callable[[ToolContext, Any], S.ToolOutput]
    writes: bool
    hidden_output_fields: tuple[str, ...] = ()  # kept for the graph, removed from what the LLM reads


def _spec(name, desc, inp, out, fn, writes, hidden=()):
    return name, ToolSpec(name, desc, inp, out, fn, writes, tuple(hidden))


TOOLS: dict[str, ToolSpec] = dict([
    _spec("get_driver_context",
          "List this driver's open loads (order reference, destination, status, current booking). Says when the driver "
          "has several open loads so you must ask which one.",
          S.GetDriverContextIn, S.GetDriverContextOut, T.get_driver_context, False),
    _spec("get_booking_status",
          "Current booking of a load: state, window, arrive-by time, dock (only once confirmed), latest ETA, waiting-list "
          "place or offer, and whether a cancel question is open.",
          S.GetBookingStatusIn, S.GetBookingStatusOut, T.get_booking_status, False),
    _spec("confirm_pickup",
          "Record that the driver has picked up the load and left, with the departure time and optionally the order "
          "reference read from the paperwork.",
          S.ConfirmPickupIn, S.ConfirmPickupOut, T.confirm_pickup, True),
    _spec("record_eta_update",
          "Record the driver's new arrival time, either as a time or as minutes late against the original plan, with a "
          "reason. Returns the new ETA and whether the current booking is at risk.",
          S.RecordEtaUpdateIn, S.RecordEtaUpdateOut, T.record_eta_update, True),
    _spec("check_booking_risk",
          "Check whether the current booking still works with the latest ETA. Reads only.",
          S.CheckBookingRiskIn, S.CheckBookingRiskOut, T.check_booking_risk, False),
    _spec("search_window_options",
          "Find the best free windows (dock, date, start-end, number of slots, short reasons) for this load at its "
          "destination, best first; best_option_id is rank 1. Reads only: nothing is reserved or booked. Use hold_window "
          "with an option_id next; operations still confirm every booking.",
          S.SearchWindowOptionsIn, S.SearchWindowOptionsOut, T.search_window_options, False),
    _spec("hold_window",
          "Pin one of the options returned by search_window_options for a few minutes. A hold is not a confirmation.",
          S.HoldWindowIn, S.HoldWindowOut, T.hold_window, True),
    _spec("request_booking",
          "Send the held window to the operations team for confirmation. Nothing is confirmed until they confirm.",
          S.RequestBookingIn, S.RequestBookingOut, T.request_booking, True),
    _spec("release_hold",
          "Let go of a held window the driver no longer wants.",
          S.ReleaseHoldIn, S.ReleaseHoldOut, T.release_hold, True),
    _spec("prepare_cancel",
          "Start a cancel: shows what cancelling would change. Cancels nothing; the driver must then answer yes.",
          S.PrepareCancelIn, S.PrepareCancelOut, T.prepare_cancel, True, hidden=("token",)),
    _spec("cancel_booking",
          "Cancel the booking the driver was just asked about. Takes no arguments; it only works after prepare_cancel and "
          "the driver's explicit yes.",
          S.CancelBookingIn, S.CancelBookingOut, T.cancel_booking, True),
    _spec("join_waitlist",
          "Put the driver in line for a window that is taken right now. Use an option_id of that window.",
          S.JoinWaitlistIn, S.JoinWaitlistOut, T.join_waitlist, True),
    _spec("accept_offer",
          "Accept a waiting-list offer; it becomes a hold, still to be confirmed by operations.",
          S.AcceptOfferIn, S.AcceptOfferOut, T.accept_offer, True),
    _spec("report_facility_status",
          "Note what the driver says about the gate or dock (gate in, dock in, delivered). It is shared with the "
          "operations team and does not change the official record.",
          S.ReportFacilityStatusIn, S.ReportFacilityStatusOut, T.report_facility_status, True),
    _spec("escalate_to_ops",
          "Hand the case to the operations team with a short code and structured facts; use when no window works, "
          "something is unsafe, data conflicts, or the driver asks for a person. Call it ONCE. Required arguments: "
          "trigger_code (E4 no window works or start after 21:00; E5 safety or breakdown; E7 conflicting data or order "
          "mismatch; E10 driver asks for a person or objects; AGENT_UNRESOLVED otherwise) and summary_code (UPPER_SNAKE, "
          "3+ characters, for example NO_FEASIBLE_WINDOW, DRIVER_ASKED_FOR_PERSON). Leave facts and options_tried out unless needed: "
          "facts keys may only be reason_code, delay_minutes, declared_eta_ts, breakdown_fixed, driver_asked_for_person, "
          "objection_to_move, conflicting_field, facility_close_passed, after_hours; string values and options_tried "
          "entries must be single short tokens with no spaces (for example search_window_options).",
          S.EscalateToOpsIn, S.EscalateToOpsOut, T.escalate_to_ops, True),
])


def json_schemas() -> list[dict[str, Any]]:
    """Provider-neutral tool definitions: {name, description, parameters (JSON schema)}."""
    return [{"name": t.name, "description": t.description_for_llm, "parameters": t.input_model.model_json_schema()}
            for t in TOOLS.values()]


def llm_view(name: str, output: S.ToolOutput) -> dict[str, Any]:
    """What the LLM reads: the output as JSON without the fields only code may hold (e.g. the cancel token)."""
    return json.loads(output.model_dump_json(exclude=set(TOOLS[name].hidden_output_fields)))


def _meter(ctx: ToolContext, name: str, outcome: str, shipment_id: str | None) -> None:
    try:
        with db.transaction(ctx.engine) as conn:
            record_usage(conn, ctx.clock, component="agent_tool", unit="tool_call", quantity=1, shipment_id=shipment_id,
                         thread_id=ctx.thread_id, attributes={"tool": name, "status": outcome})
    except Exception:  # metering must never break a tool call
        log.warning("agent_tool metering failed for %s", name, exc_info=True)


def call_tool(ctx: ToolContext, name: str, raw_args: dict[str, Any] | str | None) -> S.ToolOutput:
    spec = TOOLS.get(name)
    if spec is None:
        return S.ToolOutput(outcome="UNKNOWN_TOOL", reasons=["UNKNOWN_TOOL"])
    with start_span(f"agent_tool.{name}", shipment_id=ctx.shipment_id,
                    tool=name, thread_id=ctx.thread_id, turn_call_index=ctx.turn_call_index, writes=spec.writes) as span:
        started = time.perf_counter()
        try:
            if isinstance(raw_args, str):
                raw_args = json.loads(raw_args) if raw_args.strip() else {}
            args = spec.input_model.model_validate(raw_args or {})
        except (ValidationError, ValueError) as exc:
            errors = exc.errors(include_url=False, include_input=False) if isinstance(exc, ValidationError) else [{"loc": (), "type": "json_invalid"}]
            out = spec.output_model(outcome="SCHEMA_ERROR", field_errors=S.error_payload(list(errors)))
        else:
            try:
                out = spec.fn(ctx, args)
            except Exception:
                log.exception("agent tool %s failed", name)
                out = spec.output_model(outcome="TOOL_ERROR", reasons=["INTERNAL_ERROR"])
        span.set_attribute("outcome", out.outcome)
        span.set_attribute("replayed", bool(out.replayed))
        span.set_attribute("duration_ms", round((time.perf_counter() - started) * 1000, 2))
        shipment_id = getattr(out, "shipment_id", None) or ctx.shipment_id  # verified sources only
    _meter(ctx, name, out.outcome, shipment_id)
    return out
