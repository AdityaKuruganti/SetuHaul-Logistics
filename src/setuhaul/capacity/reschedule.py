"""B6 priority reschedule: the one write that moves another driver's booking so a priority load gets its slot.

Rules (CLAUDE.md "Priority" / "Priority reschedule", architecture 9b). All decided here, in plain code:
* OPS only. The moved booking N must be CONFIRMED (never unloading), its priority strictly lower than the
  priority load P's, N's priority not defaulted (PRIORITY_DEFAULTED is never moved), and N not moved
  `max_moves_per_booking_per_day` times already today (facility-local day, counted from audit_log).
* N always gets a confirmed alternative run in the same transaction (a full run for N's load).
* N at the gate / in the yard, or `slot_start - now < reschedule_notice_min`: only with a written reason.
* P gets a CONFIRMED run that starts at N's old start on N's dock and fits P's load once N's whole run is freed
  (it may need more or fewer slots than N's run).

Locking (one fixed order, so concurrent reschedules and B4 operations cannot deadlock):
idempotency advisory lock -> shipment rows sorted by id -> booking rows sorted by booking id -> slot rows in
ascending (slot_start_ts, slot_id). Any refusal or failed re-check raises `Refusal`, which rolls the whole
transaction back: N and P are exactly as before.

`priority_reschedule_in_tx` is the body (caller owns the transaction); `priority_reschedule` is the Engine-level
operation with the idempotency runner (same machinery as B4's operations).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Sequence

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError

from setuhaul import db
from setuhaul.capacity import results as R
from setuhaul.capacity import service as S
from setuhaul.capacity import states
from setuhaul.capacity.queries import free_slot_ids, order_gate
from setuhaul.capacity.results import CapacityResult
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.feasibility.engine import build_run, lookahead_min
from setuhaul.feasibility.facts import load_slot, load_slots
from setuhaul.feasibility.recheck import recheck_run
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.tracing import start_span

OP = "priority_reschedule"
AUDIT_ACTION = "PRIORITY_RESCHEDULE"          # one row per moved shipment: counted for "moves today"
REASON_CODE_FOR_MOVED = "RESCHEDULED_BY_FACILITY"  # the only reason the moved driver's messages carry
PRIORITY_RANK = {"LOW": 1, "NORMAL": 2, "HIGH": 3, "CRITICAL": 4}

# Exclusion codes (9b) in the order they are reported (the first one present is the headline reason).
PRIORITY_DEFAULTED, UNLOADING, NOT_CONFIRMED, NOT_LOWER_PRIORITY = (
    "PRIORITY_DEFAULTED", "UNLOADING", "NOT_CONFIRMED", "NOT_LOWER_PRIORITY")
PRIORITY_RUN_UNAVAILABLE, PRIORITY_RUN_NOT_FEASIBLE, PRIORITY_RUN_NOT_FREE = (
    "PRIORITY_RUN_UNAVAILABLE", "PRIORITY_RUN_NOT_FEASIBLE", "PRIORITY_RUN_NOT_FREE")
NO_ALTERNATIVE, MOVED_TODAY, DIFFERENT_FACILITY, SAME_SHIPMENT = (
    "NO_ALTERNATIVE", "MOVED_TODAY", "DIFFERENT_FACILITY", "SAME_SHIPMENT")
PRIORITY_LOAD_NOT_IMPROVED = "PRIORITY_LOAD_NOT_IMPROVED"  # P already has a confirmed slot at or before this one
EXCLUSION_ORDER = (PRIORITY_DEFAULTED, UNLOADING, NOT_CONFIRMED, NOT_LOWER_PRIORITY, DIFFERENT_FACILITY,
                   PRIORITY_RUN_UNAVAILABLE, PRIORITY_RUN_NOT_FEASIBLE, PRIORITY_RUN_NOT_FREE,
                   PRIORITY_LOAD_NOT_IMPROVED, NO_ALTERNATIVE, MOVED_TODAY)
# Needs-a-written-reason codes.
AT_GATE, UNDER_NOTICE = "AT_GATE", "UNDER_NOTICE"


def priority_rank(code: str | None) -> int:
    return PRIORITY_RANK.get(code or "", 0)


def order_exclusions(codes: Sequence[str]) -> tuple[str, ...]:
    """Sort exclusion codes into report order (unknown codes last, stable)."""
    return tuple(sorted(dict.fromkeys(codes), key=lambda c: EXCLUSION_ORDER.index(c) if c in EXCLUSION_ORDER else 99))


# ---------------------------------------------------------------------------------------------- rule facts

@dataclass(frozen=True)
class MoveFacts:
    """Everything the 9b rules look at for one (P, N) pair. Gathered by `gather_move_facts` (reads only)."""
    p_priority: str
    p_defaulted: bool
    n_priority: str
    n_defaulted: bool
    n_claim_status: str
    n_shipment_status: str
    moves_today: int
    at_gate: bool
    minutes_to_slot: float


def priority_defaulted(conn: Connection, shipment_id: str) -> bool:
    return bool(conn.execute(
        text("SELECT priority_defaulted FROM order_checks WHERE shipment_id = :s AND is_current"),
        {"s": shipment_id}).scalar_one_or_none())


def moves_today(conn: Connection, shipment_id: str, facility_tz: str, now: datetime) -> int:
    """PRIORITY_RESCHEDULE audit rows of this shipment on the facility-local day of `now`."""
    return conn.execute(
        text("""SELECT count(*) FROM audit_log
                WHERE action = :a AND shipment_id = :s
                  AND (occurred_at AT TIME ZONE :tz)::date = (CAST(:now AS timestamptz) AT TIME ZONE :tz)::date"""),
        {"a": AUDIT_ACTION, "s": shipment_id, "tz": facility_tz, "now": now}).scalar_one()


def gather_move_facts(conn: Connection, settings: Settings, p_shipment_id: str, n_booking: dict,
                      now: datetime) -> MoveFacts:
    """Reads only. `n_booking` is a loaded booking (primary row fields, as `service._load_booking` returns)."""
    n_id = n_booking["shipment_id"]
    ships = {r["shipment_id"]: r for r in conn.execute(
        text("SELECT shipment_id, priority_code, current_status FROM shipments WHERE shipment_id = ANY(:ids)"),
        {"ids": [p_shipment_id, n_id]}).mappings().all()}
    tz = conn.execute(text("SELECT timezone FROM facilities WHERE facility_id = :f"),
                      {"f": n_booking["facility_id"]}).scalar_one()
    blocked = set(S._cancel_block_reasons(conn, {**n_booking, "status": "CONFIRMED"}, now))
    return MoveFacts(
        p_priority=ships[p_shipment_id]["priority_code"], p_defaulted=priority_defaulted(conn, p_shipment_id),
        n_priority=ships[n_id]["priority_code"], n_defaulted=priority_defaulted(conn, n_id),
        n_claim_status=n_booking["status"], n_shipment_status=ships[n_id]["current_status"],
        moves_today=moves_today(conn, n_id, tz, now),
        at_gate=bool(blocked & {"GATE_IN_RECORDED", "TRUCK_AT_GATE"}),
        minutes_to_slot=(n_booking["window_start"] - now).total_seconds() / 60)


def exclusion_reasons(f: MoveFacts, settings: Settings) -> tuple[str, ...]:
    """The 9b exclusions that depend only on the two shipments and N's booking (the alternative-slot and
    priority-run exclusions need slot data and are added by the caller). Empty tuple = no exclusion."""
    out: list[str] = []
    if f.n_defaulted:
        out.append(PRIORITY_DEFAULTED)
    if f.n_claim_status == states.IN_PROGRESS or f.n_shipment_status == "IN_DOCK":
        out.append(UNLOADING)
    elif f.n_claim_status != states.CONFIRMED:
        out.append(NOT_CONFIRMED)
    if priority_rank(f.n_priority) >= priority_rank(f.p_priority):
        out.append(NOT_LOWER_PRIORITY)
    if f.moves_today >= settings.max_moves_per_booking_per_day:
        out.append(MOVED_TODAY)
    return order_exclusions(out)


def not_improved(p_confirmed_start: datetime | None, new_start: datetime) -> bool:
    """True when P already holds a CONFIRMED booking that starts at or before the slot it would be given."""
    return p_confirmed_start is not None and new_start >= p_confirmed_start


def priority_load_problems(f: MoveFacts, settings: Settings) -> tuple[str, ...]:
    """Why P may not displace anyone at all (not a HIGH / CRITICAL load, or its priority is a default)."""
    out = []
    if priority_rank(f.p_priority) < priority_rank(settings.priority_reschedule_min_priority):
        out.append("P_NOT_PRIORITY_LOAD")
    if f.p_defaulted:
        out.append("P_PRIORITY_DEFAULTED")
    return tuple(out)


def needs_reason_codes(f: MoveFacts, settings: Settings) -> tuple[str, ...]:
    """Moves that are allowed only with a written reason: the truck is at the gate / in the yard, or the slot
    starts in less than `reschedule_notice_min` minutes (a slot already started counts)."""
    out = []
    if f.at_gate:
        out.append(AT_GATE)
    if f.minutes_to_slot < settings.reschedule_notice_min:
        out.append(UNDER_NOTICE)
    return tuple(out)


# ---------------------------------------------------------------------------------------------- the write

def _not_eligible(shipment_id: str, reasons: Sequence[str], **detail) -> S.Refusal:
    return S._refuse(R.NOT_ELIGIBLE, shipment_id=shipment_id, reasons=order_exclusions(reasons), detail=detail)


def _run_on_dock(conn: Connection, facility_id: str, start_slot, shipment, settings: Settings):
    """Minimal run for `shipment`'s load starting at `start_slot` on its dock (slot status not considered)."""
    dock_slots = {x.slot_start_ts: x for x in load_slots(
        conn, facility_id, start_slot.slot_start_ts,
        start_slot.slot_start_ts + timedelta(minutes=lookahead_min(shipment, settings)))
        if x.dock_id == start_slot.dock_id}
    return build_run(dock_slots, start_slot.slot_start_ts, shipment, settings)


def priority_reschedule_in_tx(
    conn: Connection, clock: Clock, settings: Settings, *, actor: S.Actor, priority_shipment_id: str,
    moved_claim_id: str, alternative_slot_id: str | None, reason: str | None = None,
    idempotency_key: str | None = None,
) -> CapacityResult:
    """See the module docstring. `moved_claim_id` is N's booking (primary claim id or any row of its run);
    `alternative_slot_id` is the start slot (dock + start) of N's new run. Returns RESCHEDULED (the result is
    the priority load's new booking; `detail` carries the moved booking). Raises `Refusal` otherwise."""
    S._check_actor(OP, actor)
    with start_span("capacity.priority_reschedule.apply", shipment_id=priority_shipment_id) as span:
        try:
            result = _apply(conn, clock, settings, actor, priority_shipment_id, moved_claim_id,
                            alternative_slot_id, reason, idempotency_key)
        except S.Refusal as refusal:
            span.set_attribute("outcome", refusal.result.outcome)
            raise
        span.set_attribute("outcome", result.outcome)
        return result


def _apply(conn, clock, settings, actor, p_id, moved_claim_id, alternative_slot_id, reason, idempotency_key):
    now = clock.now()
    cid = S._as_uuid(moved_claim_id)
    found = None if cid is None else conn.execute(
        text("SELECT shipment_id, booking_ref::text AS booking_ref FROM capacity_claims WHERE claim_id = :c"),
        {"c": cid}).mappings().first()
    if found is None:
        raise S._refuse(R.CLAIM_NOT_FOUND, shipment_id=p_id)
    n_id, n_ref = found["shipment_id"], found["booking_ref"]
    if n_id == p_id:
        raise _not_eligible(p_id, [SAME_SHIPMENT])

    # 1. shipments, sorted ----------------------------------------------------------------------------------
    for sid in sorted({p_id, n_id}):
        conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s FOR UPDATE"), {"s": sid})
    p_ship, p_gate = order_gate(conn, p_id, lock=True)
    if p_gate:
        raise S._refuse(R.ORDER_NOT_BOOKABLE, shipment_id=p_id, reasons=p_gate)
    n_ship, n_gate = order_gate(conn, n_id, lock=True)
    if n_gate:
        raise S._refuse(R.ORDER_NOT_BOOKABLE, shipment_id=n_id, reasons=["MOVED_" + x for x in n_gate],
                        detail={"priority_shipment_id": p_id})

    # 2. booking rows, sorted by booking id ---------------------------------------------------------------------
    p_active = S._active_claims(conn, p_id, lock=False)
    refs = sorted({n_ref} | {c["claim_id"] for c in p_active})
    loaded = {ref: S._load_booking(conn, ref, lock=True) for ref in refs}
    n_book = loaded[n_ref]
    if n_book is None:  # the other shipment was deleted between the unlocked read and the lock
        raise S._refuse(R.CLAIM_NOT_FOUND, shipment_id=p_id)
    p_books = [b for b in (loaded.get(c["claim_id"]) for c in p_active) if b is not None]
    if any(b["status"] == states.IN_PROGRESS for b in p_books):
        raise _not_eligible(p_id, ["P_UNLOADING"])
    if n_book["status"] not in (states.CONFIRMED, states.IN_PROGRESS):
        raise S._refuse(R.INVALID_STATE, shipment_id=n_id, claim_id=n_ref, status=n_book["status"],
                        reasons=["INVALID_STATE"], detail={"operation": OP, "wanted_status": "CANCELLED"})
    if n_book["facility_id"] != p_ship["destination_facility_id"]:
        raise _not_eligible(p_id, [DIFFERENT_FACILITY])

    # 3. rule facts and the 9b rules ----------------------------------------------------------------------------
    facts = gather_move_facts(conn, settings, p_id, n_book, now)
    problems = list(priority_load_problems(facts, settings)) + list(exclusion_reasons(facts, settings))
    p_confirmed = next((b for b in p_books if b["status"] == states.CONFIRMED), None)
    if not_improved(p_confirmed["window_start"] if p_confirmed else None, n_book["window_start"]):
        problems.append(PRIORITY_LOAD_NOT_IMPROVED)
    alt_start = load_slot(conn, alternative_slot_id) if alternative_slot_id else None
    if alt_start is None:
        problems.append(NO_ALTERNATIVE)
    elif alt_start.facility_id != n_book["facility_id"]:
        problems.append(NO_ALTERNATIVE)
    if problems:
        raise _not_eligible(p_id, problems, moved_shipment_id=n_id)
    needs = needs_reason_codes(facts, settings)
    if needs and not (reason and reason.strip()):
        raise S._refuse(R.REASON_REQUIRED, shipment_id=p_id, reasons=needs, detail={"moved_shipment_id": n_id})

    # 4. the runs ---------------------------------------------------------------------------------------------------
    p_bundle, p_eta = S._eta_bundle(conn, clock, settings, p_id)
    n_bundle, n_eta = S._eta_bundle(conn, clock, settings, n_id)
    n_old_ids = list(n_book["slot_ids"])
    n_start = load_slot(conn, n_old_ids[0])
    p_run = _run_on_dock(conn, n_book["facility_id"], n_start, p_bundle.shipment, settings)
    if p_run is None:
        raise S._refuse(R.NOT_FEASIBLE, shipment_id=p_id, reasons=[PRIORITY_RUN_UNAVAILABLE],
                        detail={"moved_shipment_id": n_id})
    alt_run = _run_on_dock(conn, n_book["facility_id"], alt_start, n_bundle.shipment, settings)
    if alt_run is None:
        raise S._refuse(R.NOT_FEASIBLE, shipment_id=n_id, reasons=["ALTERNATIVE_RUN_UNAVAILABLE"],
                        detail={"for": "MOVED"})
    p_ids, alt_ids = [x.slot_id for x in p_run], [x.slot_id for x in alt_run]
    if set(alt_ids) & (set(p_ids) | set(n_old_ids)):
        raise S._refuse(R.SLOT_NOT_FREE, shipment_id=n_id, reasons=["ALTERNATIVE_OVERLAPS"])

    # 5. slots, ascending (start, id) -----------------------------------------------------------------------------
    conn.execute(text("SELECT 1 FROM appointment_slots WHERE slot_id = ANY(:ids) "
                      "ORDER BY slot_start_ts, slot_id FOR UPDATE"), {"ids": sorted(set(p_ids) | set(alt_ids) | set(n_old_ids))})

    # 6. re-checks under lock (fresh slot / dock / dock-event rows) -------------------------------------------
    n_fresh = recheck_run(conn, n_bundle, alt_ids, n_eta, now, settings)
    if not n_fresh.feasible:
        raise S._refuse(R.NOT_FEASIBLE, shipment_id=n_id, reasons=n_fresh.reasons, warnings=n_fresh.warnings,
                        detail={"for": "MOVED"})
    if len(free_slot_ids(conn, alt_ids)) != len(alt_ids):
        raise S._refuse(R.SLOT_NOT_FREE, shipment_id=n_id, reasons=["ALTERNATIVE_NOT_FREE"])
    p_own = {s for b in p_books for s in b["slot_ids"]}
    tail = [s for s in p_ids if s not in set(n_old_ids) and s not in p_own]
    if len(free_slot_ids(conn, tail)) != len(tail):
        raise S._refuse(R.SLOT_NOT_FREE, shipment_id=p_id, reasons=[PRIORITY_RUN_NOT_FREE])

    # 7. N: release the whole old run FIRST (indexes are not deferrable), then the new run -------------------------
    old_n = S._transition(
        conn, clock, actor, OP, n_book, "CANCELLED", end_reason=REASON_CODE_FOR_MOVED,
        cancellation_reason="PRIORITY_RESCHEDULE", event="BOOKING_RELEASED_FOR_MOVE", slot_freed=False,
        audit_action="CLAIM_CANCELLED_PRIORITY_RESCHEDULE")
    try:
        with conn.begin_nested():
            n_appt = S._insert_appointment(conn, clock, shipment_id=n_id, slot_id=alt_ids[0], status="CONFIRMED",
                                           source="MANUAL_OVERRIDE", is_current=True,
                                           replaced=n_book["appointment_id"])
            n_new = S._insert_run(conn, shipment_id=n_id, slot_ids=alt_ids, status="CONFIRMED", now=now, actor=actor,
                                  idempotency_key=None, appointment_id=n_appt)
            conn.execute(text("UPDATE capacity_claims SET replaces_claim_id = CAST(:o AS uuid) "
                              "WHERE claim_id = CAST(:n AS uuid)"), {"o": n_ref, "n": n_new})
    except DBAPIError as exc:
        raise _slot_taken(exc, n_id, "ALTERNATIVE_NOT_FREE") from exc

    # 8. P: re-check its run, release / cancel what it already has, then claim N's old start ---------------------
    p_fresh = recheck_run(conn, p_bundle, p_ids, p_eta, now, settings)
    if not p_fresh.feasible:
        raise S._refuse(R.NOT_FEASIBLE, shipment_id=p_id, reasons=p_fresh.reasons, warnings=p_fresh.warnings,
                        detail={"for": "PRIORITY"})
    p_old_booked = next((b for b in p_books if b["status"] == states.CONFIRMED), None)
    for b in p_books:
        if b["status"] == states.HELD:
            S._transition(conn, clock, actor, OP, b, "RELEASED", end_reason="PRIORITY_REBOOK", event="HOLD_RELEASED",
                          slot_freed=True, audit_action="HOLD_RELEASED_PRIORITY_REBOOK")
        elif b["status"] == states.REQUESTED:
            S._transition(conn, clock, actor, OP, b, "CANCELLED", end_reason="PRIORITY_REBOOK",
                          cancellation_reason="PRIORITY_REBOOK", event="BOOKING_CANCELLED", slot_freed=True,
                          audit_action="BOOKING_CANCELLED_PRIORITY_REBOOK")
        else:  # CONFIRMED -> swapped out, linked to the new booking below
            S._transition(conn, clock, actor, OP, b, "CANCELLED", end_reason="REBOOK_SWAP",
                          cancellation_reason="REBOOK_SWAP", event="BOOKING_CANCELLED", slot_freed=True,
                          audit_action="BOOKING_CANCELLED_REBOOK_SWAP")
    try:
        with conn.begin_nested():
            p_appt = S._insert_appointment(conn, clock, shipment_id=p_id, slot_id=p_ids[0], status="CONFIRMED",
                                           source="MANUAL_OVERRIDE", is_current=True,
                                           replaced=p_old_booked["appointment_id"] if p_old_booked else None)
            p_new = S._insert_run(conn, shipment_id=p_id, slot_ids=p_ids, status="CONFIRMED", now=now, actor=actor,
                                  idempotency_key=idempotency_key, appointment_id=p_appt)
            if p_old_booked:
                conn.execute(text("UPDATE capacity_claims SET replaces_claim_id = CAST(:o AS uuid) "
                                  "WHERE claim_id = CAST(:n AS uuid)"), {"o": p_old_booked["claim_id"], "n": p_new})
    except DBAPIError as exc:
        raise _slot_taken(exc, p_id, PRIORITY_RUN_NOT_FREE) from exc

    # 9. tail of N's old run that P does not need is free again -------------------------------------------------------
    freed = [r for r in old_n["rows"] if r["slot_id"] not in set(p_ids)]
    if freed:
        S._slot_freed(conn, clock, {**old_n, "slot_id": freed[0]["slot_id"], "slot_ids": [r["slot_id"] for r in freed],
                                    "run_length": len(freed), "window_start": freed[0]["window_start"],
                                    "window_end": freed[-1]["window_end"]}, "PRIORITY_RESCHEDULE_TAIL")

    # 10. audit (who, why) + outbox ----------------------------------------------------------------------------------
    n_row, p_row = S._reload(conn, n_new), S._reload(conn, p_new)
    clean_reason = reason.strip() if reason and reason.strip() else None
    write_audit(
        conn, clock, action=AUDIT_ACTION, entity_type="capacity_claim", entity_id=n_new, shipment_id=n_id,
        actor_type=actor.actor_type, actor_ref=actor.actor_ref, reason=clean_reason,
        before={"claim_id": n_ref, "slot_ids": n_old_ids, "window_start": n_book["window_start"],
                "window_end": n_book["window_end"]},
        after={"claim_id": n_new, "slot_ids": alt_ids, "window_start": n_row["window_start"],
               "window_end": n_row["window_end"], "priority_shipment_id": p_id, "priority_claim_id": p_new,
               "needs_reason": list(needs), "moves_today_before": facts.moves_today})
    write_audit(
        conn, clock, action=AUDIT_ACTION + "_GRANTED", entity_type="capacity_claim", entity_id=p_new, shipment_id=p_id,
        actor_type=actor.actor_type, actor_ref=actor.actor_ref, reason=clean_reason,
        before={"claim_ids": [b["claim_id"] for b in p_books]},
        after={"claim_id": p_new, "slot_ids": p_ids, "moved_shipment_id": n_id, "moved_claim_id": n_new})
    write_outbox(  # the moved driver: new window only; never the other load, its priority or the free-text reason
        conn, clock, event_type="BOOKING_MOVED", aggregate_type="capacity_claim", aggregate_id=n_new,
        shipment_id=n_id,
        payload={"claim_id": n_new, "appointment_id": n_appt, "slot_id": alt_ids[0], "slot_ids": alt_ids,
                 "slot_count": len(alt_ids), "facility_id": n_row["facility_id"], "dock_id": n_row["dock_id"],
                 "dock_code": n_row["dock_code"], "window_start": n_row["window_start"],
                 "window_end": n_row["window_end"], "from_window_start": n_book["window_start"],
                 "from_window_end": n_book["window_end"], "arrive_by": S._arrive_by(settings, n_row["window_start"]),
                 "reason_code": REASON_CODE_FOR_MOVED},
        dedupe_key=f"BOOKING_MOVED:{n_new}")
    write_outbox(
        conn, clock, event_type="BOOKING_CONFIRMED", aggregate_type="capacity_claim", aggregate_id=p_new,
        shipment_id=p_id,
        payload={"claim_id": p_new, "appointment_id": p_appt, "slot_id": p_ids[0], "slot_ids": p_ids,
                 "slot_count": len(p_ids), "facility_id": p_row["facility_id"], "dock_id": p_row["dock_id"],
                 "dock_code": p_row["dock_code"], "window_start": p_row["window_start"],
                 "window_end": p_row["window_end"], "arrive_by": S._arrive_by(settings, p_row["window_start"]),
                 "replaced_claim_id": p_old_booked["claim_id"] if p_old_booked else None},
        dedupe_key=f"BOOKING_CONFIRMED:{p_new}")
    return S._res(
        R.RESCHEDULED, p_row, warnings=p_fresh.warnings, needs_manual_approval=p_fresh.needs_manual_approval,
        detail={"moved_shipment_id": n_id, "moved_claim_id": n_new, "moved_slot_ids": alt_ids,
                "moved_window_start": n_row["window_start"], "moved_window_end": n_row["window_end"],
                "moved_dock_code": n_row["dock_code"], "released_claim_id": n_ref,
                "moved_from_window_start": n_book["window_start"], "needs_reason": list(needs),
                "arrive_by": S._arrive_by(settings, p_row["window_start"])})


def _slot_taken(exc: DBAPIError, shipment_id: str, code: str) -> S.Refusal:
    if (db.is_unique_violation(exc, "ux_active_claim_per_slot")
            or db.is_unique_violation(exc, "ux_active_appointment_per_slot")):
        return S._refuse(R.SLOT_NOT_FREE, shipment_id=shipment_id, reasons=[code])
    raise exc


def priority_reschedule(
    engine: Engine, clock: Clock, settings: Settings, *, actor: S.Actor, idempotency_key: str,
    priority_shipment_id: str, moved_claim_id: str, alternative_slot_id: str | None, reason: str | None = None,
) -> CapacityResult:
    """Engine-level operation (own transaction + idempotency). Span `capacity.priority_reschedule` carries the
    priority shipment's id as trace id and the outcome."""
    req = {"priority_shipment_id": priority_shipment_id, "moved_claim_id": moved_claim_id,
           "alternative_slot_id": alternative_slot_id, "reason": reason}
    return S._run(
        engine, clock, op=OP, actor=actor, key=idempotency_key, request=req, shipment_id=priority_shipment_id,
        body=lambda conn: priority_reschedule_in_tx(
            conn, clock, settings, actor=actor, priority_shipment_id=priority_shipment_id,
            moved_claim_id=moved_claim_id, alternative_slot_id=alternative_slot_id, reason=reason,
            idempotency_key=idempotency_key))
