"""Ops command API and read endpoints (JSON under /api/ops). Thin layer: parse -> one service call -> map the typed
result code to an HTTP status. No booking, stage or priority rule lives here.

Auth: anonymous -> 401; STAFF on an ops-only route -> 403; unsafe methods need the CSRF header.
Every command needs an `Idempotency-Key` header (client-generated per form render).
Every handler tells the tracing middleware the shipment id, so the request's root span carries it.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from setuhaul import capacity as cap
from setuhaul import ops_views
from setuhaul.api import schemas as m
from setuhaul.api.deps import (
    any_staff, clock_of, engine_of, idempotency_key, ops_only, settings_of, trace_path_shipment,
)
from setuhaul.api.localtime import parse_local
from setuhaul.api.errors import http_status
from setuhaul.api.middleware import note_shipment
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from setuhaul.db import sqlstate

from setuhaul.auth import User
from setuhaul.errors import InputError
from setuhaul.capacity.reschedule import priority_reschedule
from setuhaul.facility import FacilityActor
from setuhaul.facility import service as facility
from setuhaul.ops import commands as cmd
from setuhaul.ops_views.timeline import to_plain
from setuhaul.orders.importer import (
    CarrierAssignment, CarrierDriver, CarrierVehicle, PlanningOrder, import_carrier, import_planning,
)
from setuhaul.api.suggest_models import SlotPicker, SlotSuggestions
from setuhaul.scheduling import propose_priority_moves
from setuhaul.scheduling.suggest import slot_picker, suggest_slots

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": m.Problem, "description": "Not signed in"},
    403: {"model": m.Problem, "description": "Role, facility, CSRF or Origin refused"},
    422: {"model": m.Problem, "description": "Invalid request"},
}

router = APIRouter(prefix="/ops", tags=["ops"], dependencies=[Depends(trace_path_shipment)], responses=ERRORS)


# ------------------------------------------------------------------------------------------------ helpers

def respond(result, response: Response) -> dict:
    """Typed service result -> JSON body, HTTP status from the result code."""
    response.status_code = http_status(result.outcome)
    return to_plain(result)


def facility_actor(user: User) -> FacilityActor:
    return FacilityActor(str(user.user_id), user.role, user.facility_id)


def scope_facility(user: User, facility_id: str | None) -> str | None:
    """STAFF only ever see / act on their own facility."""
    if user.role == "STAFF":
        if facility_id and facility_id != user.facility_id:
            raise HTTPException(403, {"outcome": "NOT_YOUR_FACILITY"})
        return user.facility_id
    return facility_id


# ------------------------------------------------------------------------------------------------ request models

class ImportPlanning(BaseModel):
    orders: list[PlanningOrder]


class ImportCarrier(BaseModel):
    assignments: list[CarrierAssignment] = []
    drivers: list[CarrierDriver] = []
    vehicles: list[CarrierVehicle] = []


class GenerateSlots(BaseModel):
    facility_id: str
    from_date: date
    days: int = Field(ge=1, le=31)


class BookInitial(BaseModel):
    shipment_id: str
    start_slot_id: str
    slot_count: int | None = Field(default=None, ge=1, le=24, description=(
        "Manual run length chosen by ops. Omit for the computed minimum. Shorter than the load needs is refused "
        "(UNLOAD_EXCEEDS_SLOT), longer than max_run_slots is refused (RUN_EXCEEDS_MAX_SLOTS)."))


class Confirm(BaseModel):
    target_start_slot_id: str | None = None


def _non_blank(v: str) -> str:
    if not v or not v.strip():
        raise ValueError("a reason is required")
    return v.strip()


class Reject(BaseModel):
    reason: str

    _check = field_validator("reason")(_non_blank)


class AssignDock(BaseModel):
    target_start_slot_id: str
    reason: str
    slot_count: int | None = Field(default=None, ge=1, le=24, description=(
        "Manual run length for a CONFIRMED booking (the shipment page's Modify). Omit for the computed minimum."))

    _check = field_validator("reason")(_non_blank)


class CancelBooking(BaseModel):
    reason: str

    _check = field_validator("reason")(_non_blank)


class DeleteShipment(BaseModel):
    reason: str = Field(max_length=500)
    confirm_shipment_id: str

    _check = field_validator("reason")(_non_blank)


class PriorityReschedule(BaseModel):
    priority_shipment_id: str
    moved_claim_id: str
    alternative_slot_id: str | None = None
    reason: str | None = None


class MarkPickup(BaseModel):
    shipment_id: str
    departure_ts: AwareDatetime | None = None
    departure_local: str | None = Field(
        default=None, description="YYYY-MM-DDTHH:MM in the destination facility's time zone (instead of departure_ts)")
    reported_order_reference: str | None = None


class FacilityStep(BaseModel):
    shipment_id: str
    step: str
    facility_id: str | None = None
    dock_id: str | None = None
    event_ts: AwareDatetime | None = None
    event_local: str | None = Field(
        default=None, description="YYYY-MM-DDTHH:MM in the facility's time zone (instead of event_ts)")
    late_reason: str | None = None
    dock_reason: str | None = None


class UndoStep(BaseModel):
    shipment_id: str


class FacilityCatchUp(BaseModel):
    shipment_id: str
    facility_id: str | None = None
    target_step: str = Field(description="UNLOAD_END (delivered) or GATE_OUT (truck left)")
    event_ts: AwareDatetime | None = None
    event_local: str | None = Field(
        default=None, description="YYYY-MM-DDTHH:MM in the facility's time zone (instead of event_ts)")
    reason: str | None = None
    dock_id: str | None = Field(default=None, description="Only when not the booked dock (the reason covers it)")


class UnexpectedTruck(BaseModel):
    facility_id: str
    shipment_id: str | None = None
    details: dict[str, str] = {}


class Resolve(BaseModel):
    resolution_code: str
    note: str | None = None


# ------------------------------------------------------------------------------------------------ imports / slots

@router.post("/imports/planning", response_model=m.ImportSummaryOut)
def import_planning_route(body: ImportPlanning, request: Request, user: User = Depends(ops_only)) -> dict:
    with engine_of(request).begin() as conn:
        summary = import_planning(conn, clock_of(request), body.orders)
    return asdict(summary)


@router.post("/imports/carrier", response_model=m.ImportSummaryOut)
def import_carrier_route(body: ImportCarrier, request: Request, user: User = Depends(ops_only)) -> dict:
    with engine_of(request).begin() as conn:
        summary = import_carrier(conn, clock_of(request), body.assignments, drivers=body.drivers,
                                 vehicles=body.vehicles)
    return asdict(summary)


@router.post("/slots/generate", response_model=m.CommandResult)
def generate_slots_route(body: GenerateSlots, request: Request, response: Response,
                         user: User = Depends(ops_only)) -> dict:
    return respond(cmd.generate_facility_slots(engine_of(request), clock_of(request), settings_of(request), user=user,
                                               facility_id=body.facility_id, from_date=body.from_date,
                                               days=body.days), response)


# ------------------------------------------------------------------------------------------------ bookings

@router.post("/bookings/book-initial", response_model=m.CommandResult)
def book_initial(body: BookInitial, request: Request, response: Response, user: User = Depends(ops_only),
                 key: str = Depends(idempotency_key)) -> dict:
    note_shipment(request.scope, body.shipment_id)
    engine, clock = engine_of(request), clock_of(request)
    r = cap.book_initial(engine, clock, settings_of(request), actor=cmd.ops_actor(user), idempotency_key=key,
                         shipment_id=body.shipment_id, start_slot_id=body.start_slot_id, slot_count=body.slot_count)
    if cmd.metered(r, ("CONFIRMED",)):
        cmd.meter_after(engine, clock, shipment_id=r.shipment_id,
                        opened_at=cmd._order_waiting_since(engine, body.shipment_id), queue="book_first")
    return respond(r, response)


@router.post("/bookings/{claim_id}/confirm", response_model=m.CommandResult)
def confirm(claim_id: str, body: Confirm, request: Request, response: Response, user: User = Depends(ops_only),
            key: str = Depends(idempotency_key)) -> dict:
    engine, clock = engine_of(request), clock_of(request)
    sid, opened = cmd._requested_at(engine, claim_id)
    note_shipment(request.scope, sid)
    r = cap.confirm_booking(engine, clock, settings_of(request), actor=cmd.ops_actor(user), idempotency_key=key,
                            claim_id=claim_id, target_start_slot_id=body.target_start_slot_id)
    if cmd.metered(r, ("CONFIRMED",)):
        cmd.meter_after(engine, clock, shipment_id=r.shipment_id, opened_at=opened, queue="request")
    return respond(r, response)


@router.post("/bookings/{claim_id}/reject", response_model=m.CommandResult)
def reject(claim_id: str, body: Reject, request: Request, response: Response, user: User = Depends(ops_only),
           key: str = Depends(idempotency_key)) -> dict:
    engine, clock = engine_of(request), clock_of(request)
    sid, opened = cmd._requested_at(engine, claim_id)
    note_shipment(request.scope, sid)
    r = cap.reject_booking(engine, clock, settings_of(request), actor=cmd.ops_actor(user), idempotency_key=key,
                           claim_id=claim_id, reason=body.reason)
    if cmd.metered(r, ("REJECTED",)):
        cmd.meter_after(engine, clock, shipment_id=r.shipment_id, opened_at=opened, queue="request")
    return respond(r, response)


def _assign(claim_id: str, body: AssignDock, request: Request, response: Response, user: User, key: str) -> dict:
    sid, _ = cmd._requested_at(engine_of(request), claim_id)
    note_shipment(request.scope, sid)
    return respond(cmd.assign_dock(engine_of(request), clock_of(request), settings_of(request), user=user,
                                   claim_id=claim_id, target_start_slot_id=body.target_start_slot_id,
                                   reason=body.reason, idempotency_key=key,
                                   slot_count=body.slot_count), response)


@router.post("/bookings/{claim_id}/assign-dock", response_model=m.CommandResult)
def assign_dock(claim_id: str, body: AssignDock, request: Request, response: Response,
                user: User = Depends(ops_only), key: str = Depends(idempotency_key)) -> dict:
    return _assign(claim_id, body, request, response, user, key)


@router.post("/bookings/{claim_id}/cancel", response_model=m.CommandResult)
def cancel_booking(claim_id: str, body: CancelBooking, request: Request, response: Response,
                   user: User = Depends(ops_only), key: str = Depends(idempotency_key)) -> dict:
    """Ops cancels a booking: every slot of the run is freed in one locked transaction (audit + outbox like other ops
    changes). A written reason is required; refused (409 INVALID_STATE) once unloading started or finished."""
    sid, _ = cmd._requested_at(engine_of(request), claim_id)
    note_shipment(request.scope, sid)
    return respond(cmd.cancel_booking(engine_of(request), clock_of(request), settings_of(request), user=user,
                                      claim_id=claim_id, reason=body.reason, idempotency_key=key), response)


@router.post("/bookings/{claim_id}/reroute", response_model=m.CommandResult)
def reroute(claim_id: str, body: AssignDock, request: Request, response: Response, user: User = Depends(ops_only),
            key: str = Depends(idempotency_key)) -> dict:
    """Same locked path as assign-dock; the target slot is at another facility (B4 re-routes the shipment)."""
    return _assign(claim_id, body, request, response, user, key)


@router.post("/shipments/{shipment_id}/delete", response_model=m.CommandResult)
def delete_shipment(shipment_id: str, body: DeleteShipment, request: Request, response: Response,
                    user: User = Depends(ops_only), key: str = Depends(idempotency_key)) -> dict:
    """Permanently delete a shipment and every row that belongs to it (OPS and OPS_LEAD; one locked transaction; slots
    are freed; audit + tracing history is kept; a tombstone stops the seed loader from re-creating it). The body must
    repeat the shipment id (422 `CONFIRMATION_MISMATCH` otherwise). Works at any stage, also while the
    truck is at the gate or unloading: its gate / dock record goes with it."""
    if body.confirm_shipment_id != shipment_id:
        raise HTTPException(422, {"outcome": "CONFIRMATION_MISMATCH"})
    return respond(cmd.delete_shipment(engine_of(request), clock_of(request), user=user, shipment_id=shipment_id,
                                       reason=body.reason, idempotency_key=key), response)


# ------------------------------------------------------------------------------------------------ priority

@router.post("/priority/reschedule", response_model=m.CommandResult)
def reschedule(body: PriorityReschedule, request: Request, response: Response, user: User = Depends(ops_only),
               key: str = Depends(idempotency_key)) -> dict:
    note_shipment(request.scope, body.priority_shipment_id)
    r = priority_reschedule(engine_of(request), clock_of(request), settings_of(request), actor=cmd.ops_actor(user),
                            idempotency_key=key, priority_shipment_id=body.priority_shipment_id,
                            moved_claim_id=body.moved_claim_id, alternative_slot_id=body.alternative_slot_id,
                            reason=body.reason)
    return respond(r, response)


@router.get("/priority/{shipment_id}/proposals", response_model=m.PriorityProposal)
def priority_proposals(shipment_id: str, request: Request, facility_id: str | None = None,
                       user: User = Depends(ops_only)) -> dict:
    clock = clock_of(request)
    with engine_of(request).connect() as conn:
        fac = facility_id or conn.exec_driver_sql(
            "SELECT destination_facility_id FROM shipments WHERE shipment_id = %s", (shipment_id,)).scalar_one_or_none()
        if fac is None:
            raise HTTPException(404, {"outcome": "SHIPMENT_NOT_FOUND"})
        return to_plain(propose_priority_moves(conn, shipment_id, fac, clock.now(), settings_of(request)))


# ------------------------------------------------------------------------------------------------ pickups

@router.post("/pickups", response_model=m.CommandResult)
def mark_pickup(body: MarkPickup, request: Request, response: Response, user: User = Depends(ops_only),
                key: str = Depends(idempotency_key)) -> dict:
    note_shipment(request.scope, body.shipment_id)
    departure_ts = body.departure_ts
    if departure_ts is None:
        with engine_of(request).connect() as conn:
            tz = conn.execute(text("SELECT f.timezone FROM shipments s JOIN facilities f ON f.facility_id = "
                                   "s.destination_facility_id WHERE s.shipment_id = :s"),
                              {"s": body.shipment_id}).scalar_one_or_none()
        departure_ts = parse_local(body.departure_local, tz, settings_of(request).default_timezone)
        if departure_ts is None:
            raise InputError("departure_ts or departure_local is required")
    return respond(cmd.mark_pickup(engine_of(request), clock_of(request), user=user, shipment_id=body.shipment_id,
                                   departure_ts=departure_ts,
                                   reported_order_reference=body.reported_order_reference, idempotency_key=key),
                   response)


# ------------------------------------------------------------------------------------------------ escalations

@router.get("/escalations", response_model=list[m.Escalation])
def escalations(request: Request, facility_id: str | None = None, trigger_code: str | None = None,
                status: str | None = Query(default=None, pattern="^(OPEN|IN_PROGRESS)$"),
                user: User = Depends(ops_only)) -> list[dict]:
    with engine_of(request).connect() as conn:
        return to_plain(ops_views.escalation_queue(conn, clock_of(request).now(), facility_id=facility_id,
                                                   trigger_code=trigger_code, status=status))


@router.post("/escalations/{escalation_id}/take", response_model=m.CommandResult)
def take_escalation(escalation_id: str, request: Request, response: Response, user: User = Depends(ops_only),
                    key: str = Depends(idempotency_key)) -> dict:
    return respond(cmd.take_escalation(engine_of(request), clock_of(request), user=user, escalation_id=escalation_id,
                                       idempotency_key=key), response)


@router.post("/escalations/{escalation_id}/resolve", response_model=m.CommandResult)
def resolve_escalation(escalation_id: str, body: Resolve, request: Request, response: Response,
                       user: User = Depends(ops_only), key: str = Depends(idempotency_key)) -> dict:
    return respond(cmd.resolve_escalation(engine_of(request), clock_of(request), user=user,
                                          escalation_id=escalation_id, resolution_code=body.resolution_code,
                                          note=body.note, idempotency_key=key), response)


# ------------------------------------------------------------------------------------------------ takeover, handover code (B10)

class OpsMessage(BaseModel):
    message: str


@router.post("/threads/{thread_id}/takeover", response_model=m.CommandResult)
def take_over_thread(thread_id: str, request: Request, response: Response, user: User = Depends(ops_only),
                     key: str = Depends(idempotency_key)) -> dict:
    return respond(cmd.take_over_thread(engine_of(request), clock_of(request), user=user, thread_id=thread_id,
                                        idempotency_key=key), response)


@router.post("/threads/{thread_id}/release", response_model=m.CommandResult)
def release_thread(thread_id: str, request: Request, response: Response, user: User = Depends(ops_only),
                   key: str = Depends(idempotency_key)) -> dict:
    return respond(cmd.release_thread(engine_of(request), clock_of(request), user=user, thread_id=thread_id,
                                      idempotency_key=key), response)


@router.post("/threads/{thread_id}/messages", response_model=m.CommandResult)
def ops_send_message(thread_id: str, body: OpsMessage, request: Request, response: Response,
                     user: User = Depends(ops_only), key: str = Depends(idempotency_key)) -> dict:
    return respond(cmd.ops_send_message(engine_of(request), clock_of(request), settings_of(request), user=user,
                                        thread_id=thread_id, message=body.message, idempotency_key=key), response)


class Regenerate(BaseModel):
    reason: str

    _check = field_validator("reason")(_non_blank)


def _refused(res) -> None:
    """A refused secret command is an `application/problem+json` error with its outcome and reasons."""
    if res.outcome != "OK":
        raise HTTPException(http_status(res.outcome), {"outcome": res.outcome, "reasons": list(res.reasons)})


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _read_secret(request: Request, response: Response, user: User, shipment_id: str, kind: str) -> dict:
    _no_store(response)
    try:
        cur = cmd.view_secret(engine_of(request), clock_of(request), settings_of(request), user=user,
                              shipment_id=shipment_id, kind=kind)
    except LookupError:
        raise HTTPException(404, {"outcome": "SHIPMENT_NOT_FOUND"}) from None
    if cur is None:
        return {"shipment_id": shipment_id, "active": False}
    return {"shipment_id": shipment_id, "active": True, "value": cur["value"], "viewable": cur["value"] is not None,
            "generated_by": cur["generated_by"], "generated_at": cur["generated_at"]}


@router.get("/shipments/{shipment_id}/handover-code", response_model=m.SecretView)
def read_handover_code(shipment_id: str, request: Request, response: Response, user: User = Depends(ops_only)) -> dict:
    """The CURRENT handover code in plain text (OPS / OPS_LEAD only; audited; never cached). `viewable: false` = the code
    was issued before codes were kept viewable: regenerate it to see it."""
    return _read_secret(request, response, user, shipment_id, "handover")


@router.post("/shipments/{shipment_id}/handover-code", response_model=m.CommandResult)
def generate_handover_code(shipment_id: str, request: Request, response: Response, user: User = Depends(ops_only),
                           key: str = Depends(idempotency_key)) -> dict:
    """Issue the first code. 409 `ALREADY_ACTIVE` when one exists (use `/regenerate`). The plain code is in the response
    body once; later it is read with GET."""
    _no_store(response)
    res = cmd.generate_handover_code(engine_of(request), clock_of(request), settings_of(request), user=user,
                                     shipment_id=shipment_id, idempotency_key=key)
    _refused(res)
    return respond(res, response)


@router.post("/shipments/{shipment_id}/handover-code/regenerate", response_model=m.CommandResult)
def regenerate_handover_code(shipment_id: str, body: Regenerate, request: Request, response: Response,
                             user: User = Depends(ops_only), key: str = Depends(idempotency_key)) -> dict:
    """Replace the code (written reason required): the old code and the shipment's open driver sessions are revoked."""
    _no_store(response)
    res = cmd.generate_handover_code(engine_of(request), clock_of(request), settings_of(request), user=user,
                                     shipment_id=shipment_id, idempotency_key=key, regenerate_reason=body.reason)
    _refused(res)
    return respond(res, response)


# ------------------------------------------------------------------------------------------------ read models

@router.get("/board", response_model=list[m.BoardRow])
def board(request: Request, facility_id: str | None = None, status: str | None = None, alert: str | None = None,
          user: User = Depends(any_staff)) -> list[dict]:
    """Orders and pickups board. STAFF: read-only, their facility only."""
    fac = scope_facility(user, facility_id)
    with engine_of(request).connect() as conn:
        rows = to_plain(ops_views.orders_board(conn, clock_of(request).now(), settings_of(request), facility_id=fac,
                                               status=status, alert=alert))
        if user.role in ("OPS", "OPS_LEAD"):  # one batch read; STAFF never get tracking ids
            _add_tracking_ids(conn, rows, settings_of(request))
        return rows


def _add_tracking_ids(conn, rows: list[dict], settings) -> None:
    """Batch-decrypt the active tracking ids (the id is not PII, Q14 follow-up). `tracking_id` None with
    `tracking_legacy` true = issued before ciphertext existed (issued before ciphertext existed)."""
    from sqlalchemy import text
    from setuhaul.auth import secretbox
    from setuhaul.portal.tracking import cipher_context
    if not rows:
        return
    found = {r["shipment_id"]: r["id_cipher"] for r in conn.execute(text(
        "SELECT shipment_id, id_cipher FROM order_tracking_ids WHERE shipment_id = ANY(:ids)"),
        {"ids": [r["shipment_id"] for r in rows]}).mappings()}
    for r in rows:
        sid = r["shipment_id"]
        r["tracking_id"] = secretbox.unseal(found.get(sid), cipher_context(sid), settings) if sid in found else None
        r["tracking_legacy"] = sid in found and r["tracking_id"] is None


@router.get("/approval-queue", response_model=m.ApprovalQueue)
def approval_queue(request: Request, facility_id: str | None = None, user: User = Depends(ops_only)) -> dict:
    """The queue WITHOUT slot options (those cost a slot search each): the screen fetches them per item, lazily."""
    with _read_conn(request) as conn:
        return to_plain(ops_views.approval_queue(conn, clock_of(request).now(), settings_of(request),
                                                 facility_id=facility_id, with_options=False))


@contextmanager
def _read_conn(request: Request):
    """Short read-only connection with a server-side statement timeout (config `ops_read_statement_timeout_ms`)."""
    ms = int(settings_of(request).ops_read_statement_timeout_ms)
    with engine_of(request).connect() as conn:
        if ms > 0:
            conn.execute(text(f"SET LOCAL statement_timeout = {ms}"))
        try:
            yield conn
        except DBAPIError as e:
            if sqlstate(e) == "57014":  # query_canceled (statement_timeout)
                raise HTTPException(503, {"outcome": "READ_TIMEOUT"})
            raise


@router.get("/approval-queue/orders/{shipment_id}/options", response_model=m.SlotOptionList)
def approval_book_first_options(shipment_id: str, request: Request, response: Response,
                                user: User = Depends(ops_only)) -> dict:
    """Ranked free feasible runs for ONE unbooked order (the old embedded `options`). Read-only; reserves nothing."""
    response.headers["Cache-Control"] = "no-store"
    note_shipment(request.scope, shipment_id)
    with _read_conn(request) as conn:
        if conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s"), {"s": shipment_id}).first() is None:
            raise HTTPException(404, {"outcome": "SHIPMENT_NOT_FOUND"})
        return {"options": to_plain(ops_views.slot_options(conn, shipment_id, clock_of(request).now(),
                                                          settings_of(request)))}


@router.get("/approval-queue/requests/{claim_id}/alternatives", response_model=m.SlotOptionList)
def approval_request_alternatives(claim_id: str, request: Request, response: Response,
                                  user: User = Depends(ops_only)) -> dict:
    """Other free feasible runs for ONE requested booking (the old embedded `alternatives`). Read-only."""
    response.headers["Cache-Control"] = "no-store"
    with _read_conn(request) as conn:
        found = ops_views.request_alternatives(conn, claim_id, clock_of(request).now(), settings_of(request))
    if found is None:
        raise HTTPException(404, {"outcome": "REQUEST_NOT_FOUND"})
    return {"options": to_plain(found)}


@router.get("/timeline", response_model=m.Timeline)
def timeline(request: Request, facility_id: str, day: date | None = None, user: User = Depends(ops_only)) -> dict:
    clock = clock_of(request)
    with engine_of(request).connect() as conn:
        try:
            return to_plain(ops_views.dock_timeline(conn, facility_id, day or clock.now().date(), clock.now(),
                                                    settings_of(request)))
        except LookupError:
            raise HTTPException(404, {"outcome": "NOT_FOUND", "reasons": ["FACILITY_NOT_FOUND"]})


@router.get("/facility/{facility_id}/gate", response_model=m.Gate)
def gate(facility_id: str, request: Request, user: User = Depends(any_staff)) -> dict:
    scope_facility(user, facility_id)
    with engine_of(request).connect() as conn:
        try:
            return to_plain(ops_views.gate_and_docks(conn, facility_id, clock_of(request).now(), settings_of(request)))
        except LookupError:
            raise HTTPException(404, {"outcome": "NOT_FOUND", "reasons": ["FACILITY_NOT_FOUND"]})


@router.get("/facility/find", response_model=list[m.TruckHit])
def find_truck(request: Request, q: str, facility_id: str | None = None, user: User = Depends(any_staff)) -> list[dict]:
    with engine_of(request).connect() as conn:
        return facility.find_truck(conn, q, facility_id=scope_facility(user, facility_id))


# ------------------------------------------------------------------------------------------------ facility commands

@router.post("/facility/steps", response_model=m.CommandResult)
def facility_step(body: FacilityStep, request: Request, response: Response, user: User = Depends(any_staff),
                  key: str = Depends(idempotency_key)) -> dict:
    note_shipment(request.scope, body.shipment_id)
    event_ts = body.event_ts
    if event_ts is None and body.event_local:
        fac = scope_facility(user, body.facility_id) or body.facility_id
        if not fac:
            raise InputError("facility_id is required with event_local")
        with engine_of(request).connect() as conn:
            tz = conn.execute(text("SELECT timezone FROM facilities WHERE facility_id = :f"),
                              {"f": fac}).scalar_one_or_none()
        if tz is None:
            raise HTTPException(404, {"outcome": "NOT_FOUND", "reasons": ["FACILITY_NOT_FOUND"]})
        event_ts = parse_local(body.event_local, tz, settings_of(request).default_timezone)
    return respond(facility.record_step(
        engine_of(request), clock_of(request), settings_of(request), actor=facility_actor(user),
        shipment_id=body.shipment_id, step=body.step, idempotency_key=key, facility_id=body.facility_id,
        dock_id=body.dock_id, event_ts=event_ts, late_reason=body.late_reason, dock_reason=body.dock_reason),
        response)


@router.post("/facility/steps/undo", response_model=m.CommandResult)
def facility_undo(body: UndoStep, request: Request, response: Response, user: User = Depends(any_staff),
                  key: str = Depends(idempotency_key)) -> dict:
    note_shipment(request.scope, body.shipment_id)
    return respond(facility.undo_step(engine_of(request), clock_of(request), settings_of(request),
                                      actor=facility_actor(user), shipment_id=body.shipment_id,
                                      idempotency_key=key), response)


@router.post("/facility/steps/catch-up", response_model=m.CommandResult)
def facility_catch_up(body: FacilityCatchUp, request: Request, response: Response, user: User = Depends(ops_only),
                      key: str = Depends(idempotency_key)) -> dict:
    """Ops only: record every missing step up to UNLOAD_END or GATE_OUT in one transaction, each as a late entry at the
    given real time with the written reason. Refused (nothing recorded): NO_BOOKING, TARGET_ALREADY_DONE,
    LATE_TIME_INVALID, REASON_REQUIRED, SHIPMENT_CANCELLED."""
    note_shipment(request.scope, body.shipment_id)
    event_ts = body.event_ts
    if event_ts is None:
        if not body.event_local:
            raise InputError("event_local or event_ts is required")
        with engine_of(request).connect() as conn:
            fac = body.facility_id or conn.execute(
                text("SELECT destination_facility_id FROM shipments WHERE shipment_id = :s"),
                {"s": body.shipment_id}).scalar_one_or_none()
            tz = conn.execute(text("SELECT timezone FROM facilities WHERE facility_id = :f"),
                              {"f": fac}).scalar_one_or_none() if fac else None
        event_ts = parse_local(body.event_local, tz, settings_of(request).default_timezone)
    return respond(facility.catch_up(
        engine_of(request), clock_of(request), settings_of(request), actor=facility_actor(user),
        shipment_id=body.shipment_id, target_step=body.target_step, idempotency_key=key,
        facility_id=body.facility_id, event_ts=event_ts, reason=body.reason, dock_id=body.dock_id), response)


@router.post("/facility/unexpected-truck", response_model=m.CommandResult)
def unexpected_truck(body: UnexpectedTruck, request: Request, response: Response, user: User = Depends(any_staff),
                     key: str = Depends(idempotency_key)) -> dict:
    note_shipment(request.scope, body.shipment_id)
    return respond(facility.record_unexpected_truck(
        engine_of(request), clock_of(request), settings_of(request), actor=facility_actor(user),
        facility_id=body.facility_id, shipment_id=body.shipment_id, details=body.details, idempotency_key=key),
        response)


# ------------------------------------------------------------------------------------------------ B16 views and commands

@router.get("/facilities", response_model=list[m.Facility])
def facilities(request: Request, user: User = Depends(any_staff)) -> list[dict]:
    """Facility pickers (id, name, time zone). STAFF: only their own facility."""
    with engine_of(request).connect() as conn:
        return ops_views.list_facilities(conn, role=user.role, user_facility_id=user.facility_id)


@router.get("/views/shipment/{shipment_id}", response_model=m.ShipmentView)
def shipment_view(shipment_id: str, request: Request, response: Response, user: User = Depends(ops_only)) -> dict:
    """The ops shipment page: header, and when a handover code / tracking id was issued (never their values)."""
    response.headers["Cache-Control"] = "no-store"
    with engine_of(request).connect() as conn:
        view = ops_views.shipment_view(conn, shipment_id, settings_of(request))
    if view is None:
        raise HTTPException(404, {"outcome": "SHIPMENT_NOT_FOUND"})
    return view


@router.get("/shipments/{shipment_id}/tracking-id", response_model=m.SecretView)
def read_tracking_id(shipment_id: str, request: Request, response: Response, user: User = Depends(ops_only)) -> dict:
    """The CURRENT customer tracking id in plain text (OPS / OPS_LEAD only; audited; never cached)."""
    return _read_secret(request, response, user, shipment_id, "tracking")


@router.post("/shipments/{shipment_id}/tracking-id", response_model=m.TrackingIdIssued)
def generate_tracking_id(shipment_id: str, request: Request, response: Response, user: User = Depends(ops_only),
                         key: str = Depends(idempotency_key)) -> dict:
    """Issue the shipment's one tracking id (there is no regenerate). 409 `ALREADY_ISSUED` when one was ever issued. The
    id is in the body once (null on a replay of the same Idempotency-Key); later it is read with GET. Audited."""
    _no_store(response)
    res = cmd.generate_tracking_id(engine_of(request), clock_of(request), settings_of(request), user=user,
                                   shipment_id=shipment_id, idempotency_key=key)
    _refused(res)
    return {"outcome": res.outcome, "shipment_id": res.shipment_id, "tracking_id": (res.detail or {}).get("tracking_id"),
            "replayed": res.replayed, "reasons": list(res.reasons)}


@router.get("/views/gate-card/{shipment_id}", response_model=m.GateCardView)
def gate_card(shipment_id: str, facility_id: str, request: Request, user: User = Depends(any_staff)) -> dict:
    """One truck's gate card plus the facility's docks. A truck found by search that has no card yet comes back
    uncarded (`card.uncarded`) with `next_step` GATE_IN."""
    scope_facility(user, facility_id)
    with engine_of(request).connect() as conn:
        try:
            found = ops_views.gate_card(conn, facility_id, shipment_id, clock_of(request).now(), settings_of(request))
        except LookupError:
            raise HTTPException(404, {"outcome": "NOT_FOUND", "reasons": ["FACILITY_NOT_FOUND"]})
    if found is None:
        raise HTTPException(404, {"outcome": "NOT_FOUND", "reasons": ["TRUCK_NOT_FOUND"]})
    card, docks = found
    return {"card": to_plain(card), "docks": docks}


@router.get("/views/facility-panel/{shipment_id}", response_model=m.FacilityPanelView)
def facility_panel_view(shipment_id: str, request: Request, response: Response, user: User = Depends(any_staff)) -> dict:
    """The shipment page's "Delivery and truck exit" panel read. STAFF: only a shipment at their own facility."""
    response.headers["Cache-Control"] = "no-store"
    with engine_of(request).connect() as conn:
        panel = ops_views.facility_panel(conn, shipment_id, clock_of(request).now(), settings_of(request))
    if panel is None:
        raise HTTPException(404, {"outcome": "SHIPMENT_NOT_FOUND"})
    scope_facility(user, panel["facility_id"])
    return to_plain(panel)


@router.get("/views/escalations", response_model=m.EscalationView)
def escalation_view(request: Request, facility_id: str | None = None, trigger: str | None = None,
                    user: User = Depends(ops_only)) -> dict:
    """The escalation queue and, per escalation, its chat thread with the takeover flag and the last messages."""
    with engine_of(request).connect() as conn:
        queue = to_plain(ops_views.escalation_queue(conn, clock_of(request).now(), facility_id=facility_id or None,
                                                    trigger_code=trigger or None))
        return {"queue": queue, "threads": to_plain(ops_views.escalation_threads(conn, queue)) if queue else {}}


# ------------------------------------------------------------------------------------------------ slot suggestions (read-only)
# "Suggest best slot": ranked free feasible runs for one shipment. Reserves NOTHING; ops books with /bookings/book-initial.

@router.get("/shipments/{shipment_id}/slot-suggestions", response_model=SlotSuggestions)
def slot_suggestions(shipment_id: str, request: Request, response: Response, limit: int = Query(default=5, ge=1, le=10),
                     user: User = Depends(ops_only)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    note_shipment(request.scope, shipment_id)
    with engine_of(request).connect() as conn:
        found = suggest_slots(conn, shipment_id, clock_of(request).now(), settings_of(request), limit=limit,
                              distinct_starts=True)  # one row per start time, on its best-ranked dock
    if not found:
        raise HTTPException(404, {"outcome": "SHIPMENT_NOT_FOUND"})
    return found


@router.get("/orders/{order_reference}/slot-suggestions", response_model=SlotSuggestions)
def slot_suggestions_by_order(order_reference: str, request: Request, response: Response,
                              limit: int = Query(default=5, ge=1, le=10), user: User = Depends(ops_only)) -> dict:
    """Same answer as `/shipments/{id}/slot-suggestions`, found by order reference. Read-only; reserves nothing.
    404 ORDER_NOT_FOUND, or 409 ORDER_REFERENCE_AMBIGUOUS when several shipments share the reference."""
    response.headers["Cache-Control"] = "no-store"
    with engine_of(request).connect() as conn:
        ids = conn.execute(text("SELECT shipment_id FROM shipments WHERE order_reference = :r ORDER BY shipment_id LIMIT 2"),
                           {"r": order_reference}).scalars().all()
        if not ids:
            raise HTTPException(404, {"outcome": "ORDER_NOT_FOUND"})
        if len(ids) > 1:
            raise HTTPException(409, {"outcome": "ORDER_REFERENCE_AMBIGUOUS"})
        note_shipment(request.scope, ids[0])
        found = suggest_slots(conn, ids[0], clock_of(request).now(), settings_of(request), limit=limit,
                              distinct_starts=True)
    if not found:
        raise HTTPException(404, {"outcome": "ORDER_NOT_FOUND"})
    return found


@router.get("/shipments/{shipment_id}/slot-picker", response_model=SlotPicker)
def slot_picker_route(shipment_id: str, request: Request, response: Response, day: date | None = None,
                      user: User = Depends(ops_only)) -> dict:
    """Free OPEN slots per dock of the shipment's destination facility for one local day (manual picker). Read-only."""
    response.headers["Cache-Control"] = "no-store"
    note_shipment(request.scope, shipment_id)
    with engine_of(request).connect() as conn:
        found = slot_picker(conn, shipment_id, clock_of(request).now(), settings_of(request), day=day)
    if not found:
        raise HTTPException(404, {"outcome": "SHIPMENT_NOT_FOUND"})
    return found
