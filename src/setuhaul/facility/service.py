"""Facility events service (B7): the official gate / yard / dock record.

Who records: facility STAFF (their own facility only) or OPS / OPS_LEAD. Driver reports
(`driver_facility_reports`) are NEVER read here to move anything: only a staff / ops tap moves a stage.

Steps, strictly in this order, one valid next step per truck:
    GATE_IN -> SEND_TO_DOCK -> DOCK_IN -> UNLOAD_START -> UNLOAD_END -> GATE_OUT
(YARD_QUEUE is recorded together with GATE_IN: the truck is in the yard until it is sent to a dock.)

Every write is ONE database transaction: the facility event(s), the `facility_checkins` current-state row,
the shipment stage and - for DOCK_IN / UNLOAD_END - the claim transition through B4's `*_in_tx` layer
(`start_unloading_in_tx`, `complete_in_tx`; undo through `undo_start_unloading_in_tx` / `undo_complete_in_tx`).
Lock order follows B4: shipment row first, then claim / slot locks inside B4's functions.

Rules
* Time is the server clock at the tap. A past time (>= the previous step's time, <= now) is a late entry and
  needs a reason (LATE_REASON_REQUIRED). The DB also has a CHECK for it.
* GATE_IN of a truck with no CONFIRMED / IN_PROGRESS booking at this facility today is an UNEXPECTED TRUCK:
  the unbooked gate-in is recorded (is_unbooked), escalation E11 is raised, nothing else moves and no booking
  is ever created from the gate.
* A dock other than the booked / sent one needs a reason; if another active claim on that dock overlaps now,
  the step is still recorded (the truck is physically there) and E11 is raised.
* Undo: the latest recorded step only, by the same user or ops, within `undo_window_min` of the tap.
Refusals are typed results (`FacilityResult.outcome`); nothing is written for them.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, Engine, text

from setuhaul import idempotency
from setuhaul.capacity import (
    Actor as CapActor, OPS, SYSTEM, Refusal, complete_in_tx, start_unloading_in_tx, undo_complete_in_tx,
    undo_start_unloading_in_tx,
)
from setuhaul.capacity.states import ACTIVE_CLAIM_STATUSES
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.escalations import raise_escalation
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.tracing import start_span

STEPS = ("GATE_IN", "SEND_TO_DOCK", "DOCK_IN", "UNLOAD_START", "UNLOAD_END", "GATE_OUT")
NEXT_STEP: dict[str | None, str | None] = {
    None: "GATE_IN", "GATE_IN": "SEND_TO_DOCK", "SEND_TO_DOCK": "DOCK_IN", "DOCK_IN": "UNLOAD_START",
    "UNLOAD_START": "UNLOAD_END", "UNLOAD_END": "GATE_OUT", "GATE_OUT": None,
}
STAFF, OPS_ROLE, OPS_LEAD = "STAFF", "OPS", "OPS_LEAD"
_ACTIVE = ",".join(f"'{s}'" for s in ACTIVE_CLAIM_STATUSES)
LATE_TOLERANCE = timedelta(seconds=1)

# shipment stage after the latest recorded step
_STAGE = {"GATE_IN": "AT_GATE", "SEND_TO_DOCK": "AT_GATE", "DOCK_IN": "IN_DOCK", "UNLOAD_START": "IN_DOCK",
          "UNLOAD_END": "COMPLETED", "GATE_OUT": "COMPLETED"}
_QUEUE = {"SEND_TO_DOCK": "CALLED_TO_DOCK", "DOCK_IN": "IN_DOCK", "UNLOAD_START": "IN_DOCK",
          "UNLOAD_END": "COMPLETED", "GATE_OUT": "COMPLETED"}

# outcomes
RECORDED, UNEXPECTED_TRUCK, UNDONE = "RECORDED", "UNEXPECTED_TRUCK", "UNDONE"
OUT_OF_ORDER, LATE_REASON_REQUIRED, LATE_TIME_INVALID = "OUT_OF_ORDER", "LATE_REASON_REQUIRED", "LATE_TIME_INVALID"
WRONG_DOCK_REASON_REQUIRED, INVALID_DOCK = "WRONG_DOCK_REASON_REQUIRED", "INVALID_DOCK"
NOT_YOUR_FACILITY, SHIPMENT_NOT_FOUND, NO_ACTIVE_BOOKING = "NOT_YOUR_FACILITY", "SHIPMENT_NOT_FOUND", "NO_ACTIVE_BOOKING"
NOTHING_TO_UNDO, UNDO_NOT_ALLOWED, UNDO_WINDOW_PASSED = "NOTHING_TO_UNDO", "UNDO_NOT_ALLOWED", "UNDO_WINDOW_PASSED"
IDEMPOTENCY_KEY_REUSED, UNKNOWN_STEP = "IDEMPOTENCY_KEY_REUSED", "UNKNOWN_STEP"
FINAL_OUTCOMES = {RECORDED, UNEXPECTED_TRUCK, UNDONE}


@dataclass(frozen=True)
class FacilityActor:
    """user_id: ops_users.user_id (as text). role: STAFF / OPS / OPS_LEAD. facility_id: staff's facility."""
    user_id: str
    role: str
    facility_id: str | None = None

    @property
    def source(self) -> str:
        return "FACILITY_STAFF" if self.role == STAFF else "OPS_MANUAL"

    @property
    def is_ops(self) -> bool:
        return self.role in (OPS_ROLE, OPS_LEAD)

    @property
    def audit_type(self) -> str:
        return "STAFF" if self.role == STAFF else "OPS"

    def capacity_actor(self) -> CapActor:
        return CapActor(OPS, self.user_id) if self.is_ops else CapActor(SYSTEM, self.user_id)


@dataclass(frozen=True)
class FacilityResult:
    outcome: str
    shipment_id: str | None = None
    step: str | None = None
    facility_id: str | None = None
    event_id: int | None = None
    event_ts: datetime | None = None
    dock_id: str | None = None
    dock_code: str | None = None
    is_late_entry: bool = False
    escalation_id: str | None = None
    shipment_status: str | None = None
    claim_status: str | None = None
    next_step: str | None = None
    reasons: tuple[str, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FacilityResult":
        d = dict(d)
        d["reasons"] = tuple(d.get("reasons", ()))
        return cls(**d)


class FacilityRefusal(Exception):
    """Raised inside the transaction when nothing may persist; `result` is the typed answer."""

    def __init__(self, result: FacilityResult):
        super().__init__(result.outcome)
        self.result = result


def _refuse(outcome: str, **kw) -> FacilityRefusal:
    reasons = kw.pop("reasons", (outcome,))
    return FacilityRefusal(FacilityResult(outcome, reasons=tuple(reasons), **kw))


def next_step_for(last_step: str | None) -> str | None:
    return NEXT_STEP[last_step]


# ------------------------------------------------------------------------------------------------ reads

def _chain(conn: Connection, shipment_id: str) -> list[dict]:
    """The shipment's live (not undone, booked) steps in recording order, YARD_QUEUE excluded."""
    return [dict(r) for r in conn.execute(
        text("SELECT id, facility_id, event_type, dock_id, event_ts, recorded_at, source, recorded_by, "
             "is_late_entry, late_reason, details FROM facility_events "
             "WHERE shipment_id = :s AND undone_at IS NULL AND NOT is_unbooked AND event_type <> 'YARD_QUEUE' "
             "ORDER BY id"), {"s": shipment_id}).mappings().all()]


def _active_booking(conn: Connection, shipment_id: str) -> dict | None:
    row = conn.execute(
        text("""SELECT c.claim_id::text AS claim_id, c.status, c.facility_id, c.window_start, s.dock_id,
                       d.dock_code, c.slot_id,
                       (SELECT max(x.window_end) FROM capacity_claims x WHERE x.booking_ref = c.booking_ref) AS run_end
                FROM capacity_claims c JOIN appointment_slots s ON s.slot_id = c.slot_id
                JOIN docks d ON d.dock_id = s.dock_id
                WHERE c.shipment_id = :s AND c.run_index = 0 AND c.status IN ('CONFIRMED','IN_PROGRESS')"""),
        {"s": shipment_id}).mappings().first()
    return dict(row) if row else None


def _checkin_stage(conn: Connection, shipment_id: str, facility_id: str | None) -> int:
    """Index in STEPS of the latest step the current-state row (facility_checkins) shows, -1 when none. Seeded rows
    and any other writer are respected: a step may never move a truck backwards."""
    row = conn.execute(text("SELECT gate_in_ts, dock_in_ts, unload_start_ts, unload_end_ts, gate_out_ts "
                            "FROM facility_checkins WHERE shipment_id = :s"), {"s": shipment_id}).mappings().first()
    if row is None:
        return -1
    if row["gate_out_ts"]:
        return STEPS.index("GATE_OUT")
    if row["unload_end_ts"]:
        return STEPS.index("UNLOAD_END")
    if row["unload_start_ts"]:
        return STEPS.index("UNLOAD_START")
    if row["dock_in_ts"]:
        return STEPS.index("DOCK_IN")
    return STEPS.index("GATE_IN") if row["gate_in_ts"] else -1


def _dock(conn: Connection, dock_id: str) -> dict | None:
    row = conn.execute(text("SELECT dock_id, dock_code, facility_id FROM docks WHERE dock_id = :d"),
                       {"d": dock_id}).mappings().first()
    return dict(row) if row else None


def _facility(conn: Connection, facility_id: str) -> dict:
    return dict(conn.execute(
        text("SELECT facility_id, timezone, checkin_grace_min FROM facilities WHERE facility_id = :f"),
        {"f": facility_id}).mappings().one())


def _clash(conn: Connection, dock_id: str, shipment_id: str, ts: datetime) -> dict | None:
    row = conn.execute(
        text(f"""SELECT c.shipment_id, c.claim_id::text AS claim_id, c.status FROM capacity_claims c
                 JOIN appointment_slots s ON s.slot_id = c.slot_id
                 WHERE s.dock_id = :d AND c.status IN ({_ACTIVE}) AND c.shipment_id <> :s
                   AND c.window_start <= :ts AND c.window_end > :ts ORDER BY c.window_start LIMIT 1"""),
        {"d": dock_id, "s": shipment_id, "ts": ts}).mappings().first()
    return dict(row) if row else None


def _local_date(ts: datetime, tz: str):
    return ts.astimezone(ZoneInfo(tz)).date()


# ------------------------------------------------------------------------------------------------ helpers

def _check_actor(actor: FacilityActor) -> None:
    if actor.role not in (STAFF, OPS_ROLE, OPS_LEAD):
        raise ValueError(f"unknown facility actor role {actor.role!r}")
    if not actor.user_id or not str(actor.user_id).strip():
        raise ValueError("facility actor needs a user_id")
    if actor.role == STAFF and not actor.facility_id:
        raise ValueError("a STAFF actor needs a facility_id")


def _scope(actor: FacilityActor, facility_id: str | None, shipment_id: str | None) -> None:
    if actor.role == STAFF and facility_id != actor.facility_id:
        raise _refuse(NOT_YOUR_FACILITY, shipment_id=shipment_id, facility_id=facility_id)


def _insert_event(conn: Connection, clock: Clock, *, shipment_id: str | None, facility_id: str, event_type: str,
                  dock_id: str | None, ts: datetime, actor: FacilityActor, late: bool, late_reason: str | None,
                  unbooked: bool = False, details: dict | None = None) -> int:
    return conn.execute(
        text("""INSERT INTO facility_events (shipment_id, facility_id, event_type, dock_id, event_ts, recorded_at,
                source, recorded_by, is_late_entry, late_reason, is_unbooked, details)
                VALUES (:s, :f, :t, :d, :ts, :now, :src, :by, :late, :why, :ub, CAST(:det AS jsonb)) RETURNING id"""),
        {"s": shipment_id, "f": facility_id, "t": event_type, "d": dock_id, "ts": ts, "now": clock.now(),
         "src": actor.source, "by": actor.user_id, "late": late, "why": late_reason if late else None,
         "ub": unbooked, "det": json.dumps(idempotency.enc(details or {}), default=str)}).scalar_one()


def _stage_from_chain(chain: list[dict], fallback: str | None) -> str | None:
    return _STAGE[chain[-1]["event_type"]] if chain else fallback


def _rebuild_checkin(conn: Connection, shipment_id: str, facility_id: str, now: datetime) -> None:
    """Recompute facility_checkins from the events (record AND undo use this, so they can't drift).

    A column is overwritten only for a step this shipment has events for (live -> its time, all undone -> NULL).
    A step with no events at all keeps whatever the row already holds, so a rebuild can never wipe a time it did not
    derive. The facility-wide queue_position renumbering below runs under a per-facility advisory lock taken FIRST
    (after the shipment row lock the caller already holds, so the order is shipment -> facility queue), before this
    transaction touches any facility_checkins row: two taps in one facility serialise instead of deadlocking."""
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"facility-queue:{facility_id}"})
    existing = conn.execute(text("SELECT * FROM facility_checkins WHERE shipment_id = :s FOR UPDATE"),
                            {"s": shipment_id}).mappings().first() or {}
    ever = set(conn.execute(text("SELECT DISTINCT event_type FROM facility_events WHERE shipment_id = :s "
                                 "AND NOT is_unbooked"), {"s": shipment_id}).scalars().all())
    chain = _chain(conn, shipment_id)
    by_type = {e["event_type"]: e for e in chain}
    gate_in = by_type.get("GATE_IN")
    yard = conn.execute(
        text("SELECT event_ts FROM facility_events WHERE shipment_id = :s AND undone_at IS NULL AND NOT is_unbooked "
             "AND event_type = 'YARD_QUEUE' ORDER BY id DESC LIMIT 1"), {"s": shipment_id}).scalar_one_or_none()
    send, dock_in = by_type.get("SEND_TO_DOCK"), by_type.get("DOCK_IN")

    def keep(step: str, column: str, derived):
        """derived value for a step with live events, NULL when all its events were undone, else what the row has."""
        if derived is not None:
            return derived
        return None if step in ever else existing.get(column)

    actual_dock = keep("DOCK_IN" if "DOCK_IN" in ever else "SEND_TO_DOCK", "actual_dock_id",
                       (dock_in or send or {}).get("dock_id"))
    arrival = keep("GATE_IN", "arrival_state", (gate_in["details"] or {}).get("arrival_state") if gate_in else None)
    last = chain[-1]["event_type"] if chain else None
    queue_state = existing.get("queue_state") or "NOT_QUEUED"
    if last == "GATE_IN":
        queue_state = {"EARLY": "WAITING_EARLY", "LATE": "WAITING_LATE"}.get(arrival, "NOT_QUEUED")
    elif last:
        queue_state = _QUEUE[last]
    elif ever:
        queue_state = "NOT_QUEUED"

    def ts_of(name: str, column: str):
        return keep(name, column, by_type[name]["event_ts"] if name in by_type else None)

    conn.execute(
        text("""INSERT INTO facility_checkins (checkin_id, shipment_id, facility_id, gate_in_ts, yard_queue_enter_ts,
                dock_in_ts, unload_start_ts, unload_end_ts, gate_out_ts, arrival_state, queue_state, actual_dock_id,
                updated_at)
                VALUES (:id, :s, :f, :gi, :yq, :di, :us, :ue, :go, :arr, :qs, :ad, :now)
                ON CONFLICT (shipment_id) DO UPDATE SET facility_id = EXCLUDED.facility_id,
                  gate_in_ts = EXCLUDED.gate_in_ts, yard_queue_enter_ts = EXCLUDED.yard_queue_enter_ts,
                  dock_in_ts = EXCLUDED.dock_in_ts, unload_start_ts = EXCLUDED.unload_start_ts,
                  unload_end_ts = EXCLUDED.unload_end_ts, gate_out_ts = EXCLUDED.gate_out_ts,
                  arrival_state = EXCLUDED.arrival_state, queue_state = EXCLUDED.queue_state,
                  actual_dock_id = EXCLUDED.actual_dock_id, updated_at = EXCLUDED.updated_at"""),
        {"id": f"CHK-{shipment_id}", "s": shipment_id, "f": facility_id, "gi": ts_of("GATE_IN", "gate_in_ts"),
         "yq": keep("YARD_QUEUE", "yard_queue_enter_ts", yard), "di": ts_of("DOCK_IN", "dock_in_ts"),
         "us": ts_of("UNLOAD_START", "unload_start_ts"), "ue": ts_of("UNLOAD_END", "unload_end_ts"),
         "go": ts_of("GATE_OUT", "gate_out_ts"),
         "arr": arrival, "qs": queue_state, "ad": actual_dock, "now": now})
    # queue position among trucks waiting in this facility's yard (informational)
    conn.execute(text("UPDATE facility_checkins SET queue_position = NULL WHERE facility_id = :f "
                      "AND queue_position IS NOT NULL AND (dock_in_ts IS NOT NULL OR gate_in_ts IS NULL "
                      "OR gate_out_ts IS NOT NULL)"), {"f": facility_id})
    conn.execute(
        text("""WITH r AS (SELECT shipment_id, row_number() OVER (ORDER BY gate_in_ts, shipment_id) AS rn
                           FROM facility_checkins WHERE facility_id = :f AND gate_in_ts IS NOT NULL
                             AND dock_in_ts IS NULL AND gate_out_ts IS NULL AND gate_in_ts >= :since)
                UPDATE facility_checkins c SET queue_position = r.rn FROM r WHERE c.shipment_id = r.shipment_id"""),
        {"f": facility_id, "since": now - timedelta(days=1)})


def _e11(conn: Connection, clock: Clock, *, shipment_id: str | None, driver_id: str | None, dedupe: str,
         summary: str, facts: dict) -> str:
    return raise_escalation(
        conn, clock, trigger_code="E11", trigger_detail=summary, shipment_id=shipment_id, driver_id=driver_id,
        dedupe_key=dedupe, handoff={"summary_code": summary, "facts": facts, "options_tried": []})


_DETAIL_KEYS = ("truck_registration", "order_reference", "carrier_name", "driver_name")


def _clean_details(details: dict | None) -> dict:
    return {k: str(v).strip()[:64] for k, v in (details or {}).items() if k in _DETAIL_KEYS and v and str(v).strip()}


def _unbooked_reason(booking: dict | None, facility_id: str, ts: datetime, tz: str) -> str:
    """Why a truck at this gate is not expected: the first rule that fits (HAS_BOOKING_TODAY = it is expected after
    all; the button was pressed for a truck that can simply be gated in)."""
    if booking is None:
        return "NO_BOOKING"
    if booking["facility_id"] != facility_id:
        return "BOOKED_AT_OTHER_FACILITY"
    if _local_date(booking["window_start"], tz) != _local_date(ts, tz):
        return "BOOKED_FOR_OTHER_DAY"
    return "HAS_BOOKING_TODAY"


def _record_unbooked(conn: Connection, clock: Clock, actor: FacilityActor, *, facility_id: str,
                     shipment_id: str | None, driver_id: str | None, reason: str, details: dict,
                     ts: datetime, extra_facts: dict, daily_cap: int = 20) -> FacilityResult:
    """Unbooked gate-in: the fact is recorded (so the gate has a record), ops gets E11; nothing else moves."""
    ev = _insert_event(conn, clock, shipment_id=shipment_id, facility_id=facility_id, event_type="GATE_IN",
                       dock_id=None, ts=ts, actor=actor, late=False, late_reason=None, unbooked=True,
                       details={"unbooked_reason": reason, "identity": details})
    day = _local_date(ts, _facility(conn, facility_id)["timezone"])
    ident = shipment_id or "|".join(f"{k}={details[k].upper()}" for k in sorted(details)) or f"EVENT{ev}"
    if shipment_id is None:
        # trucks nobody could identify: after `daily_cap` of them in a facility-local day, fold the rest into one
        # escalation (the events are still all recorded)
        start = datetime.combine(day, datetime.min.time(), tzinfo=ZoneInfo(_facility(conn, facility_id)["timezone"]))
        today = conn.execute(
            text("SELECT count(*) FROM facility_events WHERE facility_id = :f AND is_unbooked AND shipment_id IS NULL "
                 "AND undone_at IS NULL AND event_ts >= :a AND event_ts < :b AND id <> :ev"),
            {"f": facility_id, "a": start, "b": start + timedelta(days=1), "ev": ev}).scalar_one()
        if today >= daily_cap:
            ident = "OVERFLOW"
    esc = _e11(conn, clock, shipment_id=shipment_id, driver_id=driver_id,
               dedupe=f"B7:E11:UNBOOKED:{ident}:{facility_id}:{day}", summary="UNEXPECTED_TRUCK",
               facts={"reason": reason, "facility_id": facility_id, "identity": details,
                      "gate_event_id": ev, **extra_facts})
    write_audit(conn, clock, action="FACILITY_UNEXPECTED_TRUCK", entity_type="facility_event", entity_id=str(ev),
                shipment_id=shipment_id, actor_type=actor.audit_type, actor_ref=actor.user_id,
                after={"reason": reason, "escalation_id": esc})
    return FacilityResult(UNEXPECTED_TRUCK, shipment_id=shipment_id, step="GATE_IN", facility_id=facility_id,
                          event_id=ev, event_ts=ts, escalation_id=esc, next_step=None, reasons=(reason,),
                          detail={"identity": details})


# ------------------------------------------------------------------------------------------------ record

def record_step_in_tx(
    conn: Connection, clock: Clock, settings: Settings, *, actor: FacilityActor, shipment_id: str, step: str,
    facility_id: str | None = None, dock_id: str | None = None, event_ts: datetime | None = None,
    late_reason: str | None = None, dock_reason: str | None = None,
) -> FacilityResult:
    """Record one step in the caller's transaction. Raises FacilityRefusal / capacity Refusal when nothing may
    persist (the caller rolls back). Returns RECORDED or UNEXPECTED_TRUCK (both keep what was written)."""
    _check_actor(actor)
    if step not in STEPS:
        raise _refuse(UNKNOWN_STEP, shipment_id=shipment_id, step=step)
    ship = conn.execute(
        text("SELECT shipment_id, driver_id, current_status, destination_facility_id FROM shipments "
             "WHERE shipment_id = :s FOR UPDATE"), {"s": shipment_id}).mappings().first()
    if ship is None:
        raise _refuse(SHIPMENT_NOT_FOUND, shipment_id=shipment_id, step=step)
    now = clock.now()
    chain = _chain(conn, shipment_id)
    last = chain[-1] if chain else None
    expected = NEXT_STEP[last["event_type"] if last else None]
    booking = _active_booking(conn, shipment_id)

    if step == "GATE_IN":
        facility_id = facility_id or (actor.facility_id if actor.role == STAFF else None) or (
            booking["facility_id"] if booking else ship["destination_facility_id"])
    else:
        facility_id = last["facility_id"] if last else (
            facility_id or (actor.facility_id if actor.role == STAFF else None)
            or (booking["facility_id"] if booking else ship["destination_facility_id"]))
    _scope(actor, facility_id, shipment_id)
    ahead = _checkin_stage(conn, shipment_id, facility_id)
    behind = STEPS.index(last["event_type"]) if last else -1
    if ahead > behind:  # the facility_checkins row already shows a later stage than the recorded steps
        nxt = STEPS[ahead + 1] if ahead + 1 < len(STEPS) else None
        raise _refuse(OUT_OF_ORDER, shipment_id=shipment_id, step=step, facility_id=facility_id, next_step=nxt,
                      reasons=(OUT_OF_ORDER, "CHECKIN_AHEAD"),
                      detail={"expected_step": nxt, "last_step": STEPS[ahead], "from": "facility_checkins"})
    if step != expected:
        raise _refuse(OUT_OF_ORDER, shipment_id=shipment_id, step=step, facility_id=facility_id,
                      next_step=expected, detail={"expected_step": expected,
                                                  "last_step": last["event_type"] if last else None})
    fac = _facility(conn, facility_id)

    # time: server clock unless a (late) past time is given
    ts, late = now, False
    if event_ts is not None:
        if event_ts.tzinfo is None:
            raise ValueError("event_ts must be timezone-aware")
        prev = last["event_ts"] if last else None
        if event_ts > now or (prev is not None and event_ts < prev):
            raise _refuse(LATE_TIME_INVALID, shipment_id=shipment_id, step=step, facility_id=facility_id,
                          detail={"previous_step_ts": prev, "now": now})
        ts, late = event_ts, (now - event_ts) >= LATE_TOLERANCE
        if late and not (late_reason and late_reason.strip()):
            raise _refuse(LATE_REASON_REQUIRED, shipment_id=shipment_id, step=step, facility_id=facility_id)
    late_reason = late_reason.strip()[:200] if late and late_reason else None

    # unexpected truck: no confirmed booking here, today
    if step == "GATE_IN":
        why = _unbooked_reason(booking, facility_id, ts, fac["timezone"])
        if why != "HAS_BOOKING_TODAY":
            with start_span("facility.unexpected_truck", shipment_id=shipment_id, facility_id=facility_id):
                return _record_unbooked(
                    conn, clock, actor, facility_id=facility_id, shipment_id=shipment_id,
                    driver_id=ship["driver_id"], reason=why, details={}, ts=ts,
                    extra_facts={"booked_facility_id": booking["facility_id"] if booking else None},
                    daily_cap=settings.unexpected_trucks_per_day_max)

    # docks
    event_dock = None
    dock_code = None
    details: dict[str, Any] = {}
    claim_status = booking["status"] if booking else None
    if step in ("SEND_TO_DOCK", "DOCK_IN"):
        if booking is None:
            raise _refuse(NO_ACTIVE_BOOKING, shipment_id=shipment_id, step=step, facility_id=facility_id)
        sent = next((e["dock_id"] for e in reversed(chain) if e["event_type"] == "SEND_TO_DOCK"), None)
        reference = booking["dock_id"] if step == "SEND_TO_DOCK" else sent
        event_dock = dock_id or reference
        d = _dock(conn, event_dock) if event_dock else None
        if d is None or d["facility_id"] != facility_id:
            raise _refuse(INVALID_DOCK, shipment_id=shipment_id, step=step, facility_id=facility_id)
        if event_dock != reference:
            if not (dock_reason and dock_reason.strip()):
                raise _refuse(WRONG_DOCK_REASON_REQUIRED, shipment_id=shipment_id, step=step,
                              facility_id=facility_id, dock_id=event_dock,
                              detail={"expected_dock_id": reference})
            details["dock_reason"] = dock_reason.strip()[:200]
            details["expected_dock_id"] = reference
        dock_code = d["dock_code"]

    # claim transitions (same transaction, B4's connection-level layer)
    cap = actor.capacity_actor()
    if step == "DOCK_IN":
        claim_status = start_unloading_in_tx(conn, clock, settings, actor=cap, claim_id=booking["claim_id"]).status
    elif step == "UNLOAD_END":
        if booking is None:
            raise _refuse(NO_ACTIVE_BOOKING, shipment_id=shipment_id, step=step, facility_id=facility_id)
        claim_status = complete_in_tx(conn, clock, settings, actor=cap, claim_id=booking["claim_id"]).status

    if step == "GATE_IN":
        wstart = booking["window_start"]
        grace = timedelta(minutes=fac["checkin_grace_min"])
        details["arrival_state"] = "EARLY" if ts < wstart - grace else "LATE" if ts > wstart + grace else "ON_TIME"
        details["window_start"] = wstart
    details["prev_status"] = ship["current_status"]
    details["claim_id"] = booking["claim_id"] if booking else None

    with start_span(f"facility.{step.lower()}", shipment_id=shipment_id, facility_id=facility_id, step=step):
        ev = _insert_event(conn, clock, shipment_id=shipment_id, facility_id=facility_id, event_type=step,
                           dock_id=event_dock, ts=ts, actor=actor, late=late, late_reason=late_reason,
                           details=details)
        if step == "GATE_IN":
            _insert_event(conn, clock, shipment_id=shipment_id, facility_id=facility_id, event_type="YARD_QUEUE",
                          dock_id=None, ts=ts, actor=actor, late=late, late_reason=late_reason,
                          details={"companion_of": ev})
        _rebuild_checkin(conn, shipment_id, facility_id, now)
        stage = _stage_from_chain(_chain(conn, shipment_id), ship["current_status"])
        conn.execute(text("UPDATE shipments SET current_status = :st, updated_at = :now WHERE shipment_id = :s"),
                     {"st": stage, "now": now, "s": shipment_id})

        escalation_id = None
        if event_dock and booking and event_dock != booking["dock_id"]:
            clash = _clash(conn, event_dock, shipment_id, ts)
            if clash:
                escalation_id = _e11(
                    conn, clock, shipment_id=shipment_id, driver_id=ship["driver_id"],
                    dedupe=f"B7:E11:DOCK_CLASH:{shipment_id}:{event_dock}:{step}", summary="WRONG_DOCK_CLASH",
                    facts={"facility_id": facility_id, "step": step, "dock_id": event_dock,
                           "booked_dock_id": booking["dock_id"], "clashing_shipment_id": clash["shipment_id"],
                           "clashing_claim_id": clash["claim_id"], "facility_event_id": ev})
        write_audit(conn, clock, action=f"FACILITY_{step}", entity_type="facility_event", entity_id=str(ev),
                    shipment_id=shipment_id, actor_type=actor.audit_type, actor_ref=actor.user_id,
                    reason=late_reason or details.get("dock_reason"),
                    before={"shipment_status": ship["current_status"]},
                    after={"shipment_status": stage, "dock_id": event_dock, "late": late, "source": actor.source,
                           "escalation_id": escalation_id})
        write_outbox(conn, clock, event_type="FACILITY_STEP_RECORDED", aggregate_type="facility_event",
                     aggregate_id=str(ev), shipment_id=shipment_id,
                     payload={"step": step, "facility_id": facility_id, "dock_id": event_dock, "dock_code": dock_code,
                              "event_ts": ts, "is_late_entry": late}, dedupe_key=f"FACILITY_STEP_RECORDED:{ev}")
        if step == "SEND_TO_DOCK":
            write_outbox(conn, clock, event_type="DRIVER_SEND_TO_DOCK", aggregate_type="facility_event",
                         aggregate_id=str(ev), shipment_id=shipment_id,
                         payload={"dock_code": dock_code, "facility_id": facility_id},
                         dedupe_key=f"DRIVER_SEND_TO_DOCK:{ev}")
        elif step == "UNLOAD_END":
            write_outbox(conn, clock, event_type="DRIVER_UNLOAD_DONE", aggregate_type="facility_event",
                         aggregate_id=str(ev), shipment_id=shipment_id, payload={"facility_id": facility_id},
                         dedupe_key=f"DRIVER_UNLOAD_DONE:{ev}")
        reasons = ["LATE_ENTRY"] if late else []
        if escalation_id:
            reasons.append("WRONG_DOCK_CLASH")
        return FacilityResult(RECORDED, shipment_id=shipment_id, step=step, facility_id=facility_id, event_id=ev,
                              event_ts=ts, dock_id=event_dock, dock_code=dock_code, is_late_entry=late,
                              escalation_id=escalation_id, shipment_status=stage, claim_status=claim_status,
                              next_step=NEXT_STEP[step], reasons=tuple(reasons),
                              detail={"arrival_state": details.get("arrival_state")} if step == "GATE_IN" else {})


def _wrap(op: str, engine: Engine, clock: Clock, actor: FacilityActor, key: str, request: dict,
          body) -> FacilityResult:
    def on_refusal(exc):
        if isinstance(exc, FacilityRefusal):
            return exc.result
        r = exc.result  # capacity Refusal
        return FacilityResult(r.outcome, shipment_id=r.shipment_id, reasons=tuple(r.reasons or (r.outcome,)),
                              claim_status=r.status, detail={"capacity_outcome": r.outcome, **(r.detail or {})})

    return idempotency.run_idempotent(
        engine, clock, op=op, key=key, actor=f"{actor.role}:{actor.user_id}", request=request, body=body,
        to_dict=lambda r: r.to_dict(), from_dict=FacilityResult.from_dict,
        store=lambda r: r.outcome in FINAL_OUTCOMES, refusal_types=(FacilityRefusal, Refusal),
        on_refusal=on_refusal, reused=lambda: FacilityResult(IDEMPOTENCY_KEY_REUSED),
        mark_replay=lambda r: replace(r, replayed=True))


def record_step(engine: Engine, clock: Clock, settings: Settings, *, actor: FacilityActor, shipment_id: str,
                step: str, idempotency_key: str, facility_id: str | None = None, dock_id: str | None = None,
                event_ts: datetime | None = None, late_reason: str | None = None,
                dock_reason: str | None = None) -> FacilityResult:
    request = {"shipment_id": shipment_id, "step": step, "facility_id": facility_id, "dock_id": dock_id,
               "event_ts": event_ts, "late_reason": late_reason, "dock_reason": dock_reason}
    with start_span("facility.record_step", shipment_id=shipment_id, step=step, role=actor.role):
        return _wrap("facility.record_step", engine, clock, actor, idempotency_key, request,
                     lambda conn: record_step_in_tx(
                         conn, clock, settings, actor=actor, shipment_id=shipment_id, step=step,
                         facility_id=facility_id, dock_id=dock_id, event_ts=event_ts, late_reason=late_reason,
                         dock_reason=dock_reason))


# ------------------------------------------------------------------------------------------------ catch up

CATCH_UP_TARGETS = ("UNLOAD_END", "GATE_OUT")
CATCH_UP_OPS_ONLY, NO_BOOKING, TARGET_ALREADY_DONE = "CATCH_UP_OPS_ONLY", "NO_BOOKING", "TARGET_ALREADY_DONE"
SHIPMENT_CANCELLED, REASON_REQUIRED = "SHIPMENT_CANCELLED", "REASON_REQUIRED"


def catch_up_in_tx(conn: Connection, clock: Clock, settings: Settings, *, actor: FacilityActor, shipment_id: str,
                   facility_id: str | None, target_step: str, event_ts: datetime | None, reason: str | None,
                   dock_id: str | None = None) -> FacilityResult:
    """Ops only: record every missing step from the current next step up to `target_step`, in order, in the caller's
    transaction. Each step goes through `record_step_in_tx` (so claim transitions, dock rules, audit and outbox are the
    normal ones) as a late entry at `event_ts` with `reason`. Any refusal raises and the caller rolls back everything."""
    _check_actor(actor)
    if not actor.is_ops:
        raise _refuse(CATCH_UP_OPS_ONLY, shipment_id=shipment_id)
    if target_step not in CATCH_UP_TARGETS:
        raise _refuse(UNKNOWN_STEP, shipment_id=shipment_id, step=target_step)
    why = (reason or "").strip()[:200]
    if not why:
        raise _refuse(REASON_REQUIRED, shipment_id=shipment_id, step=target_step)
    ship = conn.execute(text("SELECT shipment_id, current_status FROM shipments WHERE shipment_id = :s FOR UPDATE"),
                        {"s": shipment_id}).mappings().first()
    if ship is None:
        raise _refuse(SHIPMENT_NOT_FOUND, shipment_id=shipment_id, step=target_step)
    if ship["current_status"] == "CANCELLED":
        raise _refuse(SHIPMENT_CANCELLED, shipment_id=shipment_id, step=target_step)
    if event_ts is None or event_ts.tzinfo is None:
        raise _refuse(LATE_TIME_INVALID, shipment_id=shipment_id, step=target_step)
    chain = _chain(conn, shipment_id)
    last = chain[-1]["event_type"] if chain else None
    done = STEPS.index(last) if last else -1
    if done >= STEPS.index(target_step):
        raise _refuse(TARGET_ALREADY_DONE, shipment_id=shipment_id, step=target_step, next_step=NEXT_STEP[last])
    if not chain and _active_booking(conn, shipment_id) is None:
        raise _refuse(NO_BOOKING, shipment_id=shipment_id, step=target_step)
    recorded: list[str] = []
    res: FacilityResult | None = None
    for name in STEPS[done + 1:STEPS.index(target_step) + 1]:
        res = record_step_in_tx(
            conn, clock, settings, actor=actor, shipment_id=shipment_id, step=name, facility_id=facility_id,
            dock_id=dock_id if name in ("SEND_TO_DOCK", "DOCK_IN") else None, event_ts=event_ts, late_reason=why,
            dock_reason=why)
        if res.outcome != RECORDED:  # e.g. an unbooked gate-in (booked elsewhere / another day): nothing may persist
            raise _refuse(NO_BOOKING, shipment_id=shipment_id, step=name, facility_id=facility_id,
                          reasons=(NO_BOOKING, *res.reasons))
        recorded.append(name)
    write_audit(conn, clock, action="FACILITY_CATCH_UP", entity_type="shipment", entity_id=shipment_id,
                shipment_id=shipment_id, actor_type=actor.audit_type, actor_ref=actor.user_id, reason=why,
                after={"steps": recorded, "target_step": target_step, "event_ts": event_ts})
    assert res is not None
    return replace(res, step=target_step, is_late_entry=True, detail={"steps": recorded})


def catch_up(engine: Engine, clock: Clock, settings: Settings, *, actor: FacilityActor, shipment_id: str,
             target_step: str, idempotency_key: str, facility_id: str | None = None, event_ts: datetime | None = None,
             reason: str | None = None, dock_id: str | None = None) -> FacilityResult:
    request = {"shipment_id": shipment_id, "facility_id": facility_id, "target_step": target_step,
               "event_ts": event_ts, "reason": reason, "dock_id": dock_id}
    with start_span("facility.catch_up", shipment_id=shipment_id, step=target_step, role=actor.role):
        return _wrap("facility.catch_up", engine, clock, actor, idempotency_key, request,
                     lambda conn: catch_up_in_tx(
                         conn, clock, settings, actor=actor, shipment_id=shipment_id, facility_id=facility_id,
                         target_step=target_step, event_ts=event_ts, reason=reason, dock_id=dock_id))


# ------------------------------------------------------------------------------------------------ unexpected truck

def record_unexpected_truck(engine: Engine, clock: Clock, settings: Settings, *, actor: FacilityActor,
                            facility_id: str, idempotency_key: str, shipment_id: str | None = None,
                            details: dict | None = None) -> FacilityResult:
    """The 'Unexpected truck' button: a truck nobody can match to a booking. Records an unbooked gate-in
    (shipment_id when identified, else null + structured identifying details) and raises E11."""
    details = _clean_details(details)

    def body(conn):
        _check_actor(actor)
        _scope(actor, facility_id, shipment_id)
        if conn.execute(text("SELECT 1 FROM facilities WHERE facility_id = :f"), {"f": facility_id}).first() is None:
            raise _refuse(NOT_YOUR_FACILITY, facility_id=facility_id)
        driver_id = None
        if shipment_id:
            row = conn.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = :s FOR UPDATE"),
                               {"s": shipment_id}).mappings().first()
            if row is None:
                raise _refuse(SHIPMENT_NOT_FOUND, shipment_id=shipment_id)
            driver_id = row["driver_id"]
            fac = _facility(conn, facility_id)
            reason = _unbooked_reason(_active_booking(conn, shipment_id), facility_id, clock.now(), fac["timezone"])
        else:
            reason = "NOT_IDENTIFIED"
        return _record_unbooked(conn, clock, actor, facility_id=facility_id, shipment_id=shipment_id,
                                driver_id=driver_id, reason=reason, details=details, ts=clock.now(),
                                extra_facts={"reported_at_gate": True},
                                daily_cap=settings.unexpected_trucks_per_day_max)

    with start_span("facility.record_unexpected_truck", shipment_id=shipment_id, role=actor.role):
        return _wrap("facility.unexpected_truck", engine, clock, actor, idempotency_key,
                     {"facility_id": facility_id, "shipment_id": shipment_id, "details": details}, body)


# ------------------------------------------------------------------------------------------------ undo

def undo_step_in_tx(conn: Connection, clock: Clock, settings: Settings, *, actor: FacilityActor,
                    shipment_id: str) -> FacilityResult:
    _check_actor(actor)
    ship = conn.execute(text("SELECT shipment_id, current_status FROM shipments WHERE shipment_id = :s FOR UPDATE"),
                        {"s": shipment_id}).mappings().first()
    if ship is None:
        raise _refuse(SHIPMENT_NOT_FOUND, shipment_id=shipment_id)
    chain = _chain(conn, shipment_id)
    if not chain:
        raise _refuse(NOTHING_TO_UNDO, shipment_id=shipment_id)
    ev = chain[-1]
    _scope(actor, ev["facility_id"], shipment_id)
    step = ev["event_type"]
    if not actor.is_ops and ev["recorded_by"] != actor.user_id:
        raise _refuse(UNDO_NOT_ALLOWED, shipment_id=shipment_id, step=step, facility_id=ev["facility_id"])
    now = clock.now()
    if now - ev["recorded_at"] > timedelta(minutes=settings.undo_window_min):
        raise _refuse(UNDO_WINDOW_PASSED, shipment_id=shipment_id, step=step, facility_id=ev["facility_id"],
                      detail={"undo_window_min": settings.undo_window_min})
    cap = actor.capacity_actor()
    claim_status = None
    if step in ("DOCK_IN", "UNLOAD_END"):
        claim_id = (ev["details"] or {}).get("claim_id")
        if not claim_id:
            raise _refuse(NO_ACTIVE_BOOKING, shipment_id=shipment_id, step=step)
        fn = undo_start_unloading_in_tx if step == "DOCK_IN" else undo_complete_in_tx
        claim_status = fn(conn, clock, settings, actor=cap, claim_id=claim_id).status
    with start_span(f"facility.undo.{step.lower()}", shipment_id=shipment_id, step=step):
        conn.execute(
            text("UPDATE facility_events SET undone_at = :now, undone_by = :by WHERE shipment_id = :s "
                 "AND undone_at IS NULL AND (id = :id OR (:gi AND event_type = 'YARD_QUEUE' AND event_ts = :ts))"),
            {"now": now, "by": actor.user_id, "s": shipment_id, "id": ev["id"], "gi": step == "GATE_IN",
             "ts": ev["event_ts"]})
        _rebuild_checkin(conn, shipment_id, ev["facility_id"], now)
        chain_now = _chain(conn, shipment_id)
        stage = _stage_from_chain(chain_now, (ev["details"] or {}).get("prev_status") or ship["current_status"])
        conn.execute(text("UPDATE shipments SET current_status = :st, updated_at = :now WHERE shipment_id = :s"),
                     {"st": stage, "now": now, "s": shipment_id})
        write_audit(conn, clock, action=f"FACILITY_{step}_UNDONE", entity_type="facility_event",
                    entity_id=str(ev["id"]), shipment_id=shipment_id, actor_type=actor.audit_type,
                    actor_ref=actor.user_id, before={"shipment_status": ship["current_status"]},
                    after={"shipment_status": stage, "undo": True})
        write_outbox(conn, clock, event_type="FACILITY_STEP_UNDONE", aggregate_type="facility_event",
                     aggregate_id=str(ev["id"]), shipment_id=shipment_id,
                     payload={"step": step, "facility_id": ev["facility_id"]},
                     dedupe_key=f"FACILITY_STEP_UNDONE:{ev['id']}")
    return FacilityResult(UNDONE, shipment_id=shipment_id, step=step, facility_id=ev["facility_id"],
                          event_id=ev["id"], shipment_status=stage, claim_status=claim_status,
                          next_step=NEXT_STEP[chain_now[-1]["event_type"] if chain_now else None])


def undo_step(engine: Engine, clock: Clock, settings: Settings, *, actor: FacilityActor, shipment_id: str,
              idempotency_key: str) -> FacilityResult:
    with start_span("facility.undo_step", shipment_id=shipment_id, role=actor.role):
        return _wrap("facility.undo_step", engine, clock, actor, idempotency_key, {"shipment_id": shipment_id},
                     lambda conn: undo_step_in_tx(conn, clock, settings, actor=actor, shipment_id=shipment_id))


# ------------------------------------------------------------------------------------------------ find

def find_truck(conn: Connection, query: str, *, facility_id: str | None = None, limit: int = 20) -> list[dict]:
    """Search by truck registration, order reference / shipment id or driver name. Facility-scoped: only trucks
    with a destination, booking or gate record at that facility."""
    q = (query or "").strip()
    if len(q) < 2:
        return []
    q = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")  # literal text, not a pattern
    rows = conn.execute(
        text("""SELECT s.shipment_id, s.order_reference, s.current_status, s.destination_facility_id,
                       v.registration_number, dr.driver_name
                FROM shipments s LEFT JOIN vehicles v ON v.vehicle_id = s.vehicle_id
                LEFT JOIN drivers dr ON dr.driver_id = s.driver_id
                WHERE (v.registration_number ILIKE :q ESCAPE '\\' OR s.order_reference ILIKE :q ESCAPE '\\'
                       OR s.shipment_id ILIKE :q ESCAPE '\\' OR dr.driver_name ILIKE :q ESCAPE '\\')
                  AND (CAST(:f AS text) IS NULL OR s.destination_facility_id = :f
                       OR EXISTS (SELECT 1 FROM capacity_claims c WHERE c.shipment_id = s.shipment_id
                                  AND c.facility_id = :f AND c.status IN ('CONFIRMED','IN_PROGRESS','COMPLETED'))
                       OR EXISTS (SELECT 1 FROM facility_events e WHERE e.shipment_id = s.shipment_id
                                  AND e.facility_id = :f))
                ORDER BY s.shipment_id LIMIT :n"""),
        {"q": f"%{q}%", "f": facility_id, "n": limit}).mappings().all()
    return [dict(r) for r in rows]
