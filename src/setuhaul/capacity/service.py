"""Capacity service: every booking rule lives here (no LLM, no HTTP).

Contract for every write operation
* ONE database transaction. Audit rows and outbox events are written in that transaction, so they roll
  back with it.
* Lock order is always: idempotency advisory lock -> shipment row -> claim row -> slot row(s). One order
  everywhere, so no deadlocks.
* Idempotency: the request is hashed and looked up under an advisory lock on the key. Same key + same
  request returns the stored result (`replayed=True`), same key + different request is refused with
  IDEMPOTENCY_KEY_REUSED. The result is stored in the operation's own transaction; for refusals that roll
  the transaction back (WINDOW_TAKEN, ...) it is stored in a short follow-up transaction.
* Refusals are results (typed `CapacityResult.outcome`); only programming errors raise
  (`InvalidTransition`, `ActorNotAllowed`) and those change nothing and are not stored.
* Database errors are mapped only on SQLSTATE 23505 + the expected constraint name (`db.is_unique_violation`).

Two layers
* `<op>_in_tx(conn, clock, settings, *, actor, ...)` - the operation body, for callers that compose several
  steps in THEIR transaction (B6 priority reschedule, B7 gate / dock events). Contract: the caller owns the
  transaction (begin / commit / rollback) and passes a Connection inside it. Each function takes the shipment
  row lock itself (`SELECT ... FOR UPDATE`, re-entrant, so a caller that already holds it is fine) and then the
  claim / slot locks; a caller touching several shipments must lock them itself in shipment_id order first.
  No idempotency handling here. It returns a `CapacityResult` when the outcome keeps what was written
  (HELD, REQUESTED, CONFIRMED, HOLD_EXPIRED, NOT_FEASIBLE-after-release, ESCALATE, ...) and raises
  `Refusal(result)` when the caller's transaction must be rolled back because nothing may persist
  (WINDOW_TAKEN, INVALID_STATE, ORDER_NOT_BOOKABLE, ...). A composing caller catches `Refusal`, rolls back
  its transaction and uses `refusal.result`; letting it propagate also rolls back.
* `<op>(engine, clock, settings, *, actor, idempotency_key, ...)` - the public Engine-level operation: opens the
  transaction and runs the idempotency runner around the `_in_tx` body.
"""
from __future__ import annotations

import hashlib
import json
import random
import time
import secrets
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError

from setuhaul import db
from setuhaul.capacity import results as R
from setuhaul.capacity.queries import (
    ACTIVE_APPOINTMENTS, driver_slot_counts, evaluate_runs, free_slot_ids, order_gate, run_breaks_driver_cap, runs_at,
    search_windows_conn,
)
from setuhaul.capacity.results import CapacityResult
from setuhaul.capacity.states import (
    ACTIVE_CLAIM_STATUSES, BOOKED_CLAIM_STATUSES, ActorNotAllowed, InvalidTransition, is_legal,
    require_transition, require_undo,
)
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.escalations import raise_escalation
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.engine import build_run, lookahead_min
from setuhaul.feasibility.facts import FactsBundle, load_facility_facts, load_facts, load_slot, load_slots
from setuhaul.feasibility.recheck import recheck_run
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.tracing import start_span

DRIVER, OPS, SYSTEM = "DRIVER", "OPS", "SYSTEM"
_ACTIVE_SQL = ",".join(f"'{s}'" for s in ACTIVE_CLAIM_STATUSES)


@dataclass(frozen=True)
class Actor:
    actor_type: str  # DRIVER | OPS | SYSTEM
    actor_ref: str | None = None


class Refusal(Exception):
    """Abandon (roll back) the transaction; `result` is the typed answer. `finalize` (Engine layer only) builds
    the final result after the rollback (e.g. fresh alternatives)."""

    def __init__(self, result: CapacityResult, finalize: Callable[[Engine], CapacityResult] | None = None):
        super().__init__(result.outcome)
        self.result, self.finalize = result, finalize


ALLOWED: dict[str, tuple[str, ...]] = {
    "hold_window": (DRIVER, SYSTEM), "release_hold": (DRIVER, SYSTEM), "expire_hold": (SYSTEM, OPS),
    "request_booking": (DRIVER, SYSTEM), "confirm_booking": (OPS,), "reassign_booking": (OPS,),
    "reject_booking": (OPS,), "book_initial": (OPS,), "prepare_cancel": (DRIVER,), "cancel_booking": (DRIVER,),
    "start_unloading": (SYSTEM, OPS), "complete": (SYSTEM, OPS), "mark_no_show": (SYSTEM, OPS),
    "undo_start_unloading": (SYSTEM, OPS), "undo_complete": (SYSTEM, OPS), "cancel_for_shipment": (SYSTEM, OPS),
    "priority_reschedule": (OPS,),  # B6 (capacity/reschedule.py)
    "ops_cancel_booking": (OPS,),  # ops cancels a booking (shipment page "Cancel booking"), written reason required
}


def _check_actor(op: str, actor: Actor) -> None:
    """Actor type must be allowed for the operation; DRIVER and OPS actors must carry a non-empty actor_ref."""
    allowed = ALLOWED[op]
    if actor.actor_type not in allowed:
        raise ActorNotAllowed(op, actor.actor_type, allowed)
    if actor.actor_type in (DRIVER, OPS) and not (actor.actor_ref and actor.actor_ref.strip()):
        raise ValueError(f"{op}: actor_ref is required for {actor.actor_type} actors")


def _own_driver(actor: Actor, driver_id: str | None, shipment_id: str) -> None:
    """A DRIVER actor may only act on their own shipment (actor_ref == shipments.driver_id)."""
    if actor.actor_type == DRIVER and (driver_id is None or actor.actor_ref != driver_id):
        raise Refusal(CapacityResult(R.NOT_YOUR_BOOKING, shipment_id=shipment_id, reasons=("NOT_YOUR_BOOKING",)))


def _own_claim(conn: Connection, actor: Actor, claim: dict) -> None:
    if actor.actor_type == DRIVER:
        driver = conn.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = :s"),
                              {"s": claim["shipment_id"]}).scalar_one_or_none()
        _own_driver(actor, driver, claim["shipment_id"])


def _guard(claim: dict, to_status: str, op: str) -> None:
    """Ordinary races (claim already released / expired / cancelled ...) are a typed result, not an exception."""
    if not is_legal(claim["status"], to_status, op):
        raise Refusal(CapacityResult(
            R.INVALID_STATE, shipment_id=claim["shipment_id"], claim_id=claim["claim_id"], status=claim["status"],
            slot_id=claim["slot_id"], reasons=("INVALID_STATE",),
            detail={"operation": op, "wanted_status": to_status}))


# ---------------------------------------------------------------------------------------------- runner

def _norm(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_norm(v) for v in value]
    return value


def _request_hash(op: str, actor: Actor, request: dict[str, Any]) -> str:
    blob = json.dumps({"op": op, "actor": [actor.actor_type, actor.actor_ref], "request": _norm(request)},
                      sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _idem_lock(conn: Connection, key: str) -> None:
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"idem:{key}"})


def _idem_lookup(conn: Connection, key: str, op: str, req_hash: str) -> CapacityResult | None:
    row = conn.execute(
        text("SELECT operation, request_hash, response FROM idempotency_keys WHERE key = :k"), {"k": key}
    ).mappings().first()
    if row is None:
        return None
    if row["operation"] != op or row["request_hash"] != req_hash:
        return CapacityResult(R.IDEMPOTENCY_KEY_REUSED, detail={"original_operation": row["operation"]})
    return CapacityResult.from_dict(row["response"]).as_replay()


def _idem_store(conn: Connection, clock: Clock, key: str, op: str, req_hash: str, result: CapacityResult) -> None:
    conn.execute(
        text("INSERT INTO idempotency_keys (key, operation, request_hash, response, created_at) "
             "VALUES (:k, :op, :h, CAST(:r AS jsonb), :now)"),
        {"k": key, "op": op, "h": req_hash, "r": json.dumps(result.to_dict()), "now": clock.now()},
    )


def _run(
    engine: Engine, clock: Clock, *, op: str, actor: Actor, key: str, request: dict[str, Any],
    shipment_id: str | None, body: Callable[[Connection], CapacityResult],
) -> CapacityResult:
    _check_actor(op, actor)
    if not key or not isinstance(key, str):
        raise ValueError("idempotency_key is required")
    req_hash = _request_hash(op, actor, request)
    with start_span(f"capacity.{op}", shipment_id=shipment_id, operation=op, actor_type=actor.actor_type) as span:
        try:
            with db.transaction(engine) as conn:
                _idem_lock(conn, key)
                prior = _idem_lookup(conn, key, op, req_hash)
                if prior is not None:
                    span.set_attribute("outcome", prior.outcome)
                    span.set_attribute("replayed", True)
                    return prior
                result = body(conn)
                if R.is_final(result.outcome):  # transient answers are never stored (see results.STORE_RESULT)
                    _idem_store(conn, clock, key, op, req_hash, result)
                span.set_attribute("outcome", result.outcome)
                return result
        except Refusal as refusal:
            result = refusal.result
            if refusal.finalize is not None:
                result = refusal.finalize(engine)
            span.set_attribute("outcome", result.outcome)
            if not R.is_final(result.outcome):
                return result
            return _store_after_rollback(engine, clock, key, op, req_hash, result)


def _store_after_rollback(engine: Engine, clock: Clock, key: str, op: str, req_hash: str,
                          result: CapacityResult) -> CapacityResult:
    """The main transaction rolled back; keep the answer for retries in a short follow-up transaction.
    If a concurrent retry stored an answer first, that one wins (retries must agree)."""
    with db.transaction(engine) as conn:
        _idem_lock(conn, key)
        prior = _idem_lookup(conn, key, op, req_hash)
        if prior is not None:
            return prior
        _idem_store(conn, clock, key, op, req_hash, result)
    return result


def _refuse(outcome: str, *, shipment_id: str | None = None, reasons=(), finalize=None, **kw) -> Refusal:
    return Refusal(CapacityResult(outcome, shipment_id=shipment_id, reasons=tuple(reasons), **kw), finalize)


# ---------------------------------------------------------------------------------------------- row helpers

def _as_uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _shipment_of_claim(engine: Engine, claim_id: str) -> str | None:
    cid = _as_uuid(claim_id)
    if cid is None:
        return None
    with engine.connect() as conn:
        return conn.execute(text("SELECT shipment_id FROM capacity_claims WHERE claim_id = :c"),
                            {"c": cid}).scalar_one_or_none()


def _shipment_of_token(engine: Engine, token: str) -> str | None:
    with engine.connect() as conn:
        return conn.execute(text("SELECT shipment_id FROM cancel_confirmations WHERE token = :t"),
                            {"t": token}).scalar_one_or_none()


_RUN_ROWS_SQL = """
SELECT c.claim_id::text AS row_claim_id, c.booking_ref::text AS booking_ref, c.run_index, c.run_length,
       c.shipment_id, c.slot_id, c.facility_id, c.window_start, c.window_end, c.status, c.appointment_id,
       c.expires_at, c.updated_at, c.ended_at, c.replaces_claim_id::text AS replaces_claim_id,
       s.dock_id, d.dock_code
FROM capacity_claims c
JOIN appointment_slots s ON s.slot_id = c.slot_id
JOIN docks d ON d.dock_id = s.dock_id
WHERE c.booking_ref = CAST(:b AS uuid)
ORDER BY c.run_index"""


def _load_booking(conn: Connection, booking_ref: str, lock: bool = False) -> dict | None:
    """One booking = a run of claim rows sharing booking_ref (= the primary row's claim_id). Returns the primary
    row's fields plus the run: `slot_ids` (time order), `window_start` (first slot start), `window_end` (last
    slot end), `run_length`, `rows`. `claim_id` is the booking id (the primary claim id). With lock=True all
    rows are locked FOR UPDATE in run (= time) order."""
    rows = conn.execute(text(_RUN_ROWS_SQL + (" FOR UPDATE OF c" if lock else "")), {"b": booking_ref}).mappings().all()
    if not rows:
        return None
    primary = dict(rows[0])
    primary["claim_id"] = primary["booking_ref"]
    primary["slot_ids"] = [r["slot_id"] for r in rows]
    primary["window_start"] = rows[0]["window_start"]
    primary["window_end"] = rows[-1]["window_end"]
    primary["run_length"] = len(rows)
    primary["rows"] = [dict(r) for r in rows]
    return primary


def _lock_claim(conn: Connection, claim_id: str) -> dict:
    """Lock the booking's shipment, then every row of the booking (time order). `claim_id` may be the primary
    or any row's id. Raises Refusal(CLAIM_NOT_FOUND)."""
    cid = _as_uuid(claim_id)
    found = None if cid is None else conn.execute(
        text("SELECT shipment_id, booking_ref::text AS booking_ref FROM capacity_claims WHERE claim_id = :c"),
        {"c": cid}).mappings().first()
    if found is None:
        raise _refuse(R.CLAIM_NOT_FOUND)
    conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s FOR UPDATE"), {"s": found["shipment_id"]})
    booking = _load_booking(conn, found["booking_ref"], lock=True)
    if booking is None:  # the shipment was deleted between the unlocked read and the lock
        raise _refuse(R.CLAIM_NOT_FOUND)
    return booking


def _res(outcome: str, claim: dict | None = None, **kw) -> CapacityResult:
    base: dict[str, Any] = {}
    if claim is not None:
        base = dict(shipment_id=claim["shipment_id"], claim_id=claim["claim_id"], slot_id=claim["slot_id"],
                    facility_id=claim["facility_id"], window_start=claim["window_start"],
                    window_end=claim["window_end"], dock_id=claim.get("dock_id"),
                    dock_code=claim.get("dock_code"), appointment_id=claim.get("appointment_id"),
                    expires_at=claim.get("expires_at"), status=claim.get("status"),
                    slot_count=claim.get("run_length", 1), slot_ids=tuple(claim.get("slot_ids", ())))
    base.update(kw)
    return CapacityResult(outcome, **base)


def _reload(conn: Connection, claim_id: str) -> dict:
    return _load_booking(conn, claim_id)


# status of the appointment (and is_current) after the claim reaches a status
_APPT_EFFECT = {
    "CONFIRMED": ("CONFIRMED", True), "IN_PROGRESS": ("IN_PROGRESS", None), "COMPLETED": ("COMPLETED", None),
    "REJECTED": ("REJECTED", False), "CANCELLED": ("CANCELLED", False), "NO_SHOW": ("NO_SHOW", False),
}
_TERMINAL = ("EXPIRED", "RELEASED", "REJECTED", "CANCELLED", "COMPLETED", "NO_SHOW")


def _lock_booking_rows(conn: Connection, booking_ref: str) -> None:
    """Lock every row of a booking in run order before a group UPDATE (one consistent order, whoever got here)."""
    conn.execute(text("SELECT 1 FROM capacity_claims WHERE booking_ref = CAST(:b AS uuid) "
                      "ORDER BY run_index FOR UPDATE"), {"b": booking_ref})


def _transition(
    conn: Connection, clock: Clock, actor: Actor, op: str, claim: dict, to_status: str, *,
    end_reason: str | None = None, cancellation_reason: str | None = None, event: str,
    slot_freed: bool = False, audit_action: str | None = None, reason: str | None = None,
    payload: dict[str, Any] | None = None, extra_claim_sets: str = "", audit_extra: dict[str, Any] | None = None,
    dedupe_suffix: str | None = None,
) -> dict:
    """Move a claim (and its appointment) to a new status, with audit + outbox. The single place that
    changes claim status after creation. Raises InvalidTransition when the move is not in TRANSITIONS."""
    require_transition(claim["status"], to_status, op, claim["claim_id"])
    _lock_booking_rows(conn, claim["claim_id"])
    now = clock.now()
    ended = to_status in _TERMINAL
    conn.execute(
        text(f"UPDATE capacity_claims SET status = :st, updated_at = :now, "
             f"ended_at = CASE WHEN :ended THEN :now ELSE ended_at END, "
             f"end_reason = COALESCE(:er, end_reason){extra_claim_sets} WHERE booking_ref = CAST(:c AS uuid)"),
        {"st": to_status, "now": now, "ended": ended, "er": end_reason, "c": claim["claim_id"]},
    )
    if claim.get("appointment_id") and to_status in _APPT_EFFECT:
        appt_status, is_current = _APPT_EFFECT[to_status]
        conn.execute(
            text("UPDATE appointments SET appointment_status = :st, updated_at = :now, "
                 "is_current = COALESCE(:cur, is_current), "
                 "cancelled_at = CASE WHEN :st IN ('CANCELLED') THEN :now ELSE cancelled_at END, "
                 "cancellation_reason = COALESCE(:cr, cancellation_reason), "
                 "confirmed_at = CASE WHEN :st = 'CONFIRMED' THEN :now ELSE confirmed_at END "
                 "WHERE appointment_id = :a"),
            {"st": appt_status, "now": now, "cur": is_current, "cr": cancellation_reason,
             "a": claim["appointment_id"]},
        )
    write_audit(conn, clock, action=audit_action or f"CLAIM_{to_status}", entity_type="capacity_claim",
                entity_id=claim["claim_id"], shipment_id=claim["shipment_id"], actor_type=actor.actor_type,
                actor_ref=actor.actor_ref, reason=reason,
                before={"status": claim["status"], "slot_id": claim["slot_id"], "operation": op},
                after={"status": to_status, "end_reason": end_reason, "cancellation_reason": cancellation_reason,
                       **(audit_extra or {})})
    body = {"claim_id": claim["claim_id"], "slot_id": claim["slot_id"], "facility_id": claim["facility_id"],
            "window_start": claim["window_start"], "window_end": claim["window_end"],
            "appointment_id": claim.get("appointment_id"), "reason_code": end_reason or cancellation_reason}
    body.update(payload or {})
    write_outbox(conn, clock, event_type=event, aggregate_type="capacity_claim", aggregate_id=claim["claim_id"],
                 shipment_id=claim["shipment_id"], payload=body, dedupe_key=f"{event}:{claim['claim_id']}" + (f":{dedupe_suffix}" if dedupe_suffix else ""))
    if slot_freed:
        _slot_freed(conn, clock, claim, end_reason or cancellation_reason)
    return _reload(conn, claim["claim_id"])


def _slot_freed(conn: Connection, clock: Clock, claim: dict, reason: str | None) -> None:
    """One SLOT_FREED event per booking: the whole run (all its slots, one dock) is free again."""
    write_outbox(conn, clock, event_type="SLOT_FREED", aggregate_type="appointment_slot",
                 aggregate_id=claim["slot_id"], shipment_id=claim["shipment_id"],
                 payload={"slot_id": claim["slot_id"], "slot_ids": claim.get("slot_ids", [claim["slot_id"]]),
                          "slot_count": claim.get("run_length", 1), "dock_id": claim.get("dock_id"),
                          "facility_id": claim["facility_id"],
                          "window_start": claim["window_start"], "window_end": claim["window_end"],
                          "reason_code": reason},
                 dedupe_key=f"SLOT_FREED:{claim['claim_id']}:{claim['slot_id']}")


def _gate(conn: Connection, shipment_id: str, actor: Actor | None = None) -> dict:
    """Lock the shipment row, check ownership (DRIVER actors) and that the order is bookable."""
    ship, reasons = order_gate(conn, shipment_id, lock=True)
    if ship is not None and actor is not None:
        _own_driver(actor, ship["driver_id"], shipment_id)
    if reasons:
        raise _refuse(R.ORDER_NOT_BOOKABLE, shipment_id=shipment_id, reasons=reasons)
    return ship


DRIVER_DAILY_SLOTS_EXCEEDED = "DRIVER_DAILY_SLOTS_EXCEEDED"


def _driver_cap_counts(conn: Connection, settings: Settings, bundle: FactsBundle, shipment_id: str) -> dict[date, int] | None:
    """Serialise this driver's claims (advisory lock on the driver id, taken after the shipment row lock and before
    any slot row lock, so the order is shipment -> driver -> slots everywhere) and return their active slots per
    facility-local day, leaving this shipment's own booking out (it is the one being replaced). None = cap off."""
    cap = settings.driver_daily_slot_cap
    drv = bundle.shipment.driver_id
    if not cap or cap <= 0 or not drv:
        return None
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"driver_cap:{drv}"})
    return driver_slot_counts(conn, drv, bundle.facility.timezone, exclude_shipment_id=shipment_id)


def _refuse_if_cap(counts, run, settings: Settings, tz: str, shipment_id: str) -> None:
    if counts is not None and run_breaks_driver_cap([x.slot_start_ts for x in run], counts, tz, settings):
        raise _refuse(R.NOT_FEASIBLE, shipment_id=shipment_id, reasons=[DRIVER_DAILY_SLOTS_EXCEEDED])


def _eta_bundle(conn: Connection, clock: Clock, settings: Settings, shipment_id: str):
    bundle = load_facts(conn, shipment_id)
    eta = estimate_eta(bundle.shipment, bundle.eta_updates, clock.now(), settings)
    return bundle, eta


def _active_claims(conn: Connection, shipment_id: str, lock: bool = True) -> list[dict]:
    rows = conn.execute(
        text(f"SELECT claim_id::text AS claim_id, status, slot_id, appointment_id, shipment_id, facility_id, "
             f"window_start, window_end FROM capacity_claims WHERE shipment_id = :s AND status IN ({_ACTIVE_SQL}) "
             f"AND run_index = 0 ORDER BY created_at" + (" FOR UPDATE" if lock else "")),
        {"s": shipment_id},
    ).mappings().all()
    return [dict(r) for r in rows]


def _new_appointment_id() -> str:
    return "APT-" + uuid.uuid4().hex[:12].upper()


def _insert_appointment(conn: Connection, clock: Clock, *, shipment_id: str, slot_id: str, status: str,
                        source: str, is_current: bool, replaced: str | None = None) -> str:
    now = clock.now()
    appt = _new_appointment_id()
    conn.execute(
        text("INSERT INTO appointments (appointment_id, shipment_id, slot_id, appointment_status, booking_source, "
             "is_current, booked_at, confirmed_at, replaced_appointment_id, updated_at) "
             "VALUES (:a, :s, :slot, :st, :src, :cur, :now, :conf, :rep, :now)"),
        {"a": appt, "s": shipment_id, "slot": slot_id, "st": status, "src": source, "cur": is_current,
         "now": now, "conf": now if status == "CONFIRMED" else None, "rep": replaced},
    )
    return appt


def _arrive_by(settings: Settings, window_start: datetime) -> datetime:
    return window_start - timedelta(minutes=settings.arrive_by_buffer_min)




# ---------------------------------------------------------------------------------------------- hold

_LOCK_RUN_SQL = f"""SELECT s.slot_id FROM appointment_slots s
                 WHERE s.slot_id = ANY(:ids) AND s.slot_status = 'OPEN'
                   AND NOT EXISTS (SELECT 1 FROM capacity_claims c
                                   WHERE c.slot_id = s.slot_id AND c.status IN ({{active}}))
                   AND NOT EXISTS (SELECT 1 FROM appointments a
                                   WHERE a.slot_id = s.slot_id AND a.appointment_status IN {ACTIVE_APPOINTMENTS})
                 ORDER BY s.slot_start_ts, s.slot_id
                 FOR UPDATE OF s SKIP LOCKED"""


def _lock_run_skip_locked(conn: Connection, slot_ids: list[str]) -> list[str]:
    """Lock the run's slots in ascending (slot_start_ts, slot_id) order, skipping locked rows, after the
    NOT-EXISTS active-claim filter. The caller treats fewer rows than the run length as 'not available'."""
    return list(conn.execute(text(_LOCK_RUN_SQL.format(active=_ACTIVE_SQL)), {"ids": slot_ids}).scalars().all())


def _insert_run(conn: Connection, *, shipment_id: str, slot_ids: list[str], status: str, now: datetime,
                actor: Actor, idempotency_key: str | None, expires_at: datetime | None = None,
                appointment_id: str | None = None) -> str:
    """Insert one claim row per slot (run_index 0..k-1, all sharing booking_ref = the primary's claim_id) in the
    caller's savepoint. Only the primary carries appointment_id and the idempotency key. Returns the booking id."""
    booking = str(uuid.uuid4())
    k = len(slot_ids)
    for i, slot_id in enumerate(slot_ids):
        conn.execute(
            text("""INSERT INTO capacity_claims
                    (claim_id, booking_ref, run_index, run_length, shipment_id, slot_id, facility_id, window_start,
                     window_end, status, appointment_id, idempotency_key, held_at, expires_at, requested_at,
                     confirmed_at, created_by_type, created_by_ref, created_at, updated_at)
                    SELECT COALESCE(CAST(:cid AS uuid), gen_random_uuid()), CAST(:booking AS uuid), :i, :k, :sid,
                           s.slot_id, s.facility_id, s.slot_start_ts, s.slot_end_ts, :status, :appt, :key,
                           CASE WHEN :status = 'HELD' THEN CAST(:now AS timestamptz) END, :exp,
                           NULL, CASE WHEN :status = 'CONFIRMED' THEN CAST(:now AS timestamptz) END,
                           :atype, :aref, :now, :now
                    FROM appointment_slots s WHERE s.slot_id = :slot"""),
            {"cid": booking if i == 0 else None, "booking": booking, "i": i, "k": k, "sid": shipment_id,
             "slot": slot_id, "status": status, "appt": appointment_id if i == 0 else None,
             "key": idempotency_key if i == 0 else None, "now": now, "exp": expires_at,
             "atype": actor.actor_type, "aref": actor.actor_ref},
        )
    return booking


def hold_window_in_tx(
    conn: Connection, clock: Clock, settings: Settings, *, actor: Actor, shipment_id: str, facility_id: str,
    window_start: datetime, window_end: datetime | None = None, idempotency_key: str | None = None,
    dock_id: str | None = None,
) -> CapacityResult:
    """Pin ONE run of consecutive free slots on one dock, starting exactly at `window_start`, for
    `hold_ttl_min`. The run length follows from the load (unload + turnover buffer, B3 `find_runs`);
    `window_end` is optional and only checked if given (a run whose end differs is not considered).
    Never confirms anything.

    Lock order: shipment row (serialises one shipment's requests; also locks its current order check) -> the
    run's slot rows, always in ascending (slot_start_ts, slot_id) order, so overlapping runs cannot deadlock.
    Steps: gate the order -> ETA and runs at the start, one per dock in dock-code order (B3, plain reads) ->
    release this shipment's older hold, if any -> for each feasible, currently free run: inside a SAVEPOINT
    `SELECT ... FOR UPDATE SKIP LOCKED` over its slots (after the NOT EXISTS active-claim filter); fewer rows
    than the run length means the run is not available (savepoint rolled back, which also releases the row
    locks taken so far, so a failed attempt never starves other runs); `recheck_run` with fresh dock events;
    insert all k HELD claim rows. A failure moves on to the next dock. No run left -> WINDOW_TAKEN
    (NOT_FEASIBLE when every free run failed its re-check). Raises `Refusal` when nothing may persist.

    Why `ux_active_claim_per_slot` is still needed under READ COMMITTED: the NOT EXISTS subquery runs on the
    statement's snapshot. A transaction whose snapshot was taken before a rival committed its claim can
    still obtain the slot row lock once the rival releases it (the rival only INSERTed a claim row; the slot
    row itself never changed, so no re-evaluation happens after the lock wait) and would then see the slot
    as free. The partial unique index makes the second insert fail; we catch exactly SQLSTATE 23505 on that
    index, roll the savepoint back (the whole run's rows go) and try the next dock."""
    _check_actor("hold_window", actor)
    ship = _gate(conn, shipment_id, actor)
    now = clock.now()
    pending = _active_claims(conn, shipment_id)
    for c in pending:
        if c["status"] == "REQUESTED":
            raise _refuse(R.REQUEST_PENDING, shipment_id=shipment_id, claim_id=c["claim_id"],
                          reasons=["REQUEST_PENDING"])
        if c["status"] == "IN_PROGRESS":
            raise _refuse(R.ORDER_NOT_BOOKABLE, shipment_id=shipment_id, reasons=["BOOKING_IN_PROGRESS"])
    if facility_id != ship["destination_facility_id"]:
        raise _refuse(R.NOT_FEASIBLE, shipment_id=shipment_id, reasons=["WRONG_FACILITY"])
    bundle, eta = _eta_bundle(conn, clock, settings, shipment_id)
    cap_counts = _driver_cap_counts(conn, settings, bundle, shipment_id)
    runs = runs_at(conn, bundle, window_start, settings)
    if not runs:
        raise _refuse(R.NOT_FEASIBLE, shipment_id=shipment_id, reasons=["WINDOW_NOT_FOUND"])
    if window_end is not None:
        runs = [r for r in runs if r[-1].slot_end_ts == window_end]
        if not runs:
            raise _refuse(R.NOT_FEASIBLE, shipment_id=shipment_id, reasons=["WINDOW_END_MISMATCH"])
    if dock_id is not None:  # the caller pinned one dock (an option id names it): never fall back to another dock
        runs = [r for r in runs if r[0].dock_id == dock_id]
        if not runs:
            raise _refuse(R.NOT_FEASIBLE, shipment_id=shipment_id, reasons=["WINDOW_NOT_FOUND"])
    evaluated = evaluate_runs(bundle, runs, eta, now, settings)
    feasible = [run for run, res in evaluated if res.feasible]
    if not feasible:
        raise _refuse(R.NOT_FEASIBLE, shipment_id=shipment_id,
                      reasons=sorted({x for _, r in evaluated for x in r.reasons}))
    if cap_counts is not None:
        within = [run for run in feasible
                  if not run_breaks_driver_cap([x.slot_start_ts for x in run], cap_counts, bundle.facility.timezone, settings)]
        if not within:
            raise _refuse(R.NOT_FEASIBLE, shipment_id=shipment_id, reasons=[DRIVER_DAILY_SLOTS_EXCEEDED])
        feasible = within

    old_hold = next((c for c in pending if c["status"] == "HELD"), None)
    old_slot_ids: list[str] = []
    if old_hold is not None:  # "picked another window": release the whole old run first (rolled back if this fails)
        old_row = _reload(conn, old_hold["claim_id"])
        old_slot_ids = old_row["slot_ids"]
        _transition(conn, clock, actor, "hold_window", old_row, "RELEASED", end_reason="PICKED_ANOTHER_WINDOW",
                    event="HOLD_RELEASED", slot_freed=False, audit_action="HOLD_REPLACED")

    free = set(free_slot_ids(conn, [x.slot_id for run in feasible for x in run]))
    free_runs = [run for run in feasible if all(x.slot_id in free for x in run)]
    failed_runs = 0
    collided = False
    last_fail = None
    chosen = None
    slept_ms = 0.0  # total backoff of this hold, bounded by settings.hold_lock_max_total_ms
    for run in free_runs:
        ids = [x.slot_id for x in run]
        for attempt in range(settings.hold_lock_retries + 1):
            sp = conn.begin_nested()  # SAVEPOINT per attempt: rolling it back also drops the row locks taken
            try:
                locked = _lock_run_skip_locked(conn, ids)
                if locked != ids:
                    sp.rollback()
                    # Rows can be missing because a claim exists (the run is taken) or only because a rival holds
                    # their row lock right now (two overlapping runs can each lock part of the other's slots and
                    # both give up). In the second case nobody owns the slots yet: back off a little and retry,
                    # so contention alone never turns into a false WINDOW_TAKEN.
                    if (attempt < settings.hold_lock_retries and slept_ms < settings.hold_lock_max_total_ms
                            and len(free_slot_ids(conn, ids)) == len(ids)):
                        nap = min(random.uniform(0, settings.hold_lock_backoff_ms * (attempt + 1)),
                                  settings.hold_lock_max_total_ms - slept_ms)
                        slept_ms += nap
                        time.sleep(nap / 1000)
                        continue
                    break
                fresh = recheck_run(conn, bundle, ids, eta, now, settings)
                if not fresh.feasible:
                    sp.rollback()
                    failed_runs += 1
                    last_fail = fresh
                    break
                booking = _insert_run(conn, shipment_id=shipment_id, slot_ids=ids, status="HELD", now=now,
                                      actor=actor, idempotency_key=idempotency_key,
                                      expires_at=now + timedelta(minutes=settings.hold_ttl_min))
                sp.commit()
            except DBAPIError as exc:
                sp.rollback()
                if db.is_unique_violation(exc, "ux_active_claim_per_slot"):
                    collided = True
                    break
                raise
            chosen = (booking, fresh)
            break
        if chosen is not None:
            break

    if chosen is None:
        if failed_runs and not collided and failed_runs == len(free_runs) and last_fail is not None:
            raise _refuse(R.NOT_FEASIBLE, shipment_id=shipment_id, reasons=last_fail.reasons)
        raise Refusal(
            CapacityResult(R.WINDOW_TAKEN, shipment_id=shipment_id, facility_id=facility_id,
                           window_start=window_start, window_end=window_end, reasons=("WINDOW_TAKEN",)),
            finalize=lambda eng: _with_alternatives(eng, clock, settings, shipment_id, facility_id,
                                                    window_start, window_end))
    booking, fresh = chosen
    claim = _reload(conn, booking)
    write_audit(conn, clock, action="HOLD_CREATED", entity_type="capacity_claim", entity_id=booking,
                shipment_id=shipment_id, actor_type=actor.actor_type, actor_ref=actor.actor_ref,
                after={"status": "HELD", "slot_id": claim["slot_id"], "slot_ids": claim["slot_ids"],
                       "expires_at": claim["expires_at"]})
    write_outbox(conn, clock, event_type="HOLD_CREATED", aggregate_type="capacity_claim", aggregate_id=booking,
                 shipment_id=shipment_id,
                 payload={"claim_id": booking, "slot_id": claim["slot_id"], "slot_ids": claim["slot_ids"],
                          "slot_count": claim["run_length"], "dock_id": claim["dock_id"],
                          "facility_id": facility_id, "window_start": claim["window_start"],
                          "window_end": claim["window_end"], "expires_at": claim["expires_at"]},
                 dedupe_key=f"HOLD_CREATED:{booking}")
    if old_hold is not None and not (set(old_slot_ids) & set(claim["slot_ids"])):
        _slot_freed(conn, clock, old_row, "PICKED_ANOTHER_WINDOW")
    return _res(R.HELD, claim, warnings=fresh.warnings, needs_manual_approval=fresh.needs_manual_approval,
                detail={"released_claim_id": old_hold["claim_id"] if old_hold else None})


def hold_window(
    engine: Engine, clock: Clock, settings: Settings, *, actor: Actor, idempotency_key: str,
    shipment_id: str, facility_id: str, window_start: datetime, window_end: datetime | None = None,
    dock_id: str | None = None,
) -> CapacityResult:
    req = {"shipment_id": shipment_id, "facility_id": facility_id, "window_start": window_start,
           "window_end": window_end}
    if dock_id is not None:
        req["dock_id"] = dock_id
    return _run(engine, clock, op="hold_window", actor=actor, key=idempotency_key, request=req,
                shipment_id=shipment_id,
                body=lambda conn: hold_window_in_tx(conn, clock, settings, actor=actor, shipment_id=shipment_id,
                                                    facility_id=facility_id, window_start=window_start,
                                                    window_end=window_end, idempotency_key=idempotency_key,
                                                    dock_id=dock_id))


def _with_alternatives(engine: Engine, clock: Clock, settings: Settings, shipment_id: str, facility_id: str,
                       window_start: datetime, window_end: datetime | None) -> CapacityResult:
    """After the failed hold rolled back: fresh options (read only), without the window just lost."""
    with engine.connect() as conn:
        found = search_windows_conn(conn, clock, shipment_id, clock.now(), None, settings)
    options = tuple(o for o in found.options
                    if not (o.facility_id == facility_id and o.window_start == window_start))
    return CapacityResult(R.WINDOW_TAKEN, shipment_id=shipment_id, facility_id=facility_id,
                          window_start=window_start, window_end=window_end, reasons=("WINDOW_TAKEN",),
                          alternatives=options[: settings.max_options_shown])


# ---------------------------------------------------------------------------------------------- simple moves

def _claim_op(op: str, in_tx):
    """Engine-level wrapper for operations whose request is just a claim id."""
    def fn(engine: Engine, clock: Clock, settings: Settings, *, actor: Actor, idempotency_key: str,
           claim_id: str) -> CapacityResult:
        return _run(engine, clock, op=op, actor=actor, key=idempotency_key, request={"claim_id": claim_id},
                    shipment_id=_shipment_of_claim(engine, claim_id),
                    body=lambda conn: in_tx(conn, clock, settings, actor=actor, claim_id=claim_id))

    fn.__name__ = op
    return fn


def release_hold_in_tx(conn, clock, settings, *, actor: Actor, claim_id: str) -> CapacityResult:
    """HELD -> RELEASED at once (nothing was promised yet). Locks shipment, then claim."""
    _check_actor("release_hold", actor)
    claim = _lock_claim(conn, claim_id)
    _own_claim(conn, actor, claim)
    _guard(claim, "RELEASED", "release_hold")
    row = _transition(conn, clock, actor, "release_hold", claim, "RELEASED", end_reason="DRIVER_RELEASED",
                      event="HOLD_RELEASED", slot_freed=True)
    return _res(R.RELEASED, row)


def expire_hold_in_tx(conn, clock, settings, *, actor: Actor, claim_id: str) -> CapacityResult:
    """HELD -> EXPIRED, only when now >= expires_at (B5's sweeper). Before that: NOT_EXPIRED (nothing changes)."""
    _check_actor("expire_hold", actor)
    claim = _lock_claim(conn, claim_id)
    _guard(claim, "EXPIRED", "expire_hold")
    if clock.now() < claim["expires_at"]:
        raise _refuse(R.NOT_EXPIRED, shipment_id=claim["shipment_id"], claim_id=claim["claim_id"],
                      expires_at=claim["expires_at"], status=claim["status"], reasons=["NOT_EXPIRED"])
    row = _transition(conn, clock, actor, "expire_hold", claim, "EXPIRED", end_reason="TTL_EXPIRED",
                      event="HOLD_EXPIRED", slot_freed=True)
    return _res(R.EXPIRED, row)


def hold_max_total_seconds(settings: Settings) -> int:
    """Longest total life of a hold since it was created: config, default hold TTL + 5 minutes."""
    configured = settings.hold_max_total_seconds
    return int(configured) if configured else settings.hold_ttl_min * 60 + 300


def extend_hold_after_reply(engine: Engine, clock: Clock, settings: Settings, *, claim_id: str) -> datetime | None:
    """Bug 5: the driver gets the full TTL from when they are TOLD about the hold. Called after the reply is stored.
    One short transaction on the normal claim lock (shipment, then every row of the booking). Only a HELD booking is
    touched, `expires_at` only ever moves later, and never past `held_at + hold_max_total_seconds`.
    Returns the new expires_at when it moved, else None (expired/released/not found: never revived)."""
    cid = _as_uuid(claim_id)
    if cid is None:
        return None
    with db.transaction(engine) as conn:
        try:
            claim = _lock_claim(conn, cid)
        except Refusal:
            return None
        if claim["status"] != "HELD" or claim["expires_at"] is None:
            return None
        now = clock.now()
        if now >= claim["expires_at"]:  # already expired (the sweeper may not have run yet): never revive
            return None
        held_at = conn.execute(text("SELECT held_at FROM capacity_claims WHERE claim_id = CAST(:c AS uuid)"),
                               {"c": claim["claim_id"]}).scalar_one_or_none()
        new = now + timedelta(minutes=settings.hold_ttl_min)
        if held_at is not None:
            new = min(new, held_at + timedelta(seconds=hold_max_total_seconds(settings)))
        if new <= claim["expires_at"]:
            return None
        _lock_booking_rows(conn, claim["claim_id"])
        conn.execute(text("UPDATE capacity_claims SET expires_at = :e, updated_at = :now "
                          "WHERE booking_ref = CAST(:c AS uuid) AND status = 'HELD'"),
                     {"e": new, "now": now, "c": claim["claim_id"]})
        write_audit(conn, clock, action="HOLD_EXTENDED", entity_type="capacity_claim", entity_id=claim["claim_id"],
                    shipment_id=claim["shipment_id"], actor_type=SYSTEM, actor_ref="agent-respond",
                    before={"expires_at": claim["expires_at"]}, after={"expires_at": new})
        return new


def request_booking_in_tx(conn, clock, settings, *, actor: Actor, claim_id: str) -> CapacityResult:
    """HELD -> REQUESTED (waiting for ops). Re-checks feasibility with the latest ETA. Creates the appointment
    PENDING_CONFIRMATION; if the shipment already has a booked (CONFIRMED) slot this is a rebook: the new
    appointment is not current and is linked to the old one until ops confirms."""
    _check_actor("request_booking", actor)
    claim = _lock_claim(conn, claim_id)
    _own_claim(conn, actor, claim)
    _guard(claim, "REQUESTED", "request_booking")
    sid = claim["shipment_id"]
    _gate(conn, sid)
    now = clock.now()
    if now >= claim["expires_at"]:  # boundary: now == expires_at is expired
        row = _transition(conn, clock, actor, "request_booking", claim, "EXPIRED", end_reason="TTL_EXPIRED",
                          event="HOLD_EXPIRED", slot_freed=True)
        return _res(R.HOLD_EXPIRED, row, reasons=("HOLD_EXPIRED",))
    bundle, eta = _eta_bundle(conn, clock, settings, sid)
    fresh = recheck_run(conn, bundle, claim["slot_ids"], eta, now, settings)
    if not fresh.feasible:
        row = _transition(conn, clock, actor, "request_booking", claim, "RELEASED", end_reason="NOT_FEASIBLE",
                          event="HOLD_RELEASED", slot_freed=True, audit_action="HOLD_RELEASED_NOT_FEASIBLE",
                          payload={"reasons": list(fresh.reasons)})
        return _res(R.NOT_FEASIBLE, row, reasons=fresh.reasons, warnings=fresh.warnings)
    old = next((c for c in _active_claims(conn, sid) if c["status"] in BOOKED_CLAIM_STATUSES), None)
    if old is not None and old["status"] == "IN_PROGRESS":
        raise _refuse(R.ORDER_NOT_BOOKABLE, shipment_id=sid, reasons=["BOOKING_IN_PROGRESS"])
    try:
        appt = _insert_appointment(conn, clock, shipment_id=sid, slot_id=claim["slot_id"],
                                   status="PENDING_CONFIRMATION", source="DRIVER_CHAT",
                                   is_current=old is None, replaced=old["appointment_id"] if old else None)
    except DBAPIError as exc:  # an orphan active appointment on the slot: refuse, the hold stays as it was
        if db.is_unique_violation(exc, "ux_active_appointment_per_slot"):
            raise _refuse(R.SLOT_NOT_FREE, shipment_id=sid, claim_id=claim["claim_id"],
                          reasons=["SLOT_NOT_FREE"]) from exc
        raise
    row = _request_update(conn, clock, actor, claim, appt, old, fresh)
    return _res(R.REQUESTED, row, warnings=fresh.warnings, needs_manual_approval=fresh.needs_manual_approval,
                detail={"rebook": old is not None, "replaces_claim_id": old["claim_id"] if old else None})


def _request_update(conn, clock, actor, claim, appt, old, fresh) -> dict:
    """HELD -> REQUESTED with the appointment link (kept apart from `_transition` because the claim gets its
    appointment_id here)."""
    require_transition(claim["status"], "REQUESTED", "request_booking", claim["claim_id"])
    _lock_booking_rows(conn, claim["claim_id"])
    now = clock.now()
    conn.execute(  # every row of the run moves together; only the primary carries appointment and replaces link
        text("UPDATE capacity_claims SET status = 'REQUESTED', requested_at = :now, expires_at = NULL, "
             "updated_at = :now WHERE booking_ref = CAST(:c AS uuid)"),
        {"now": now, "c": claim["claim_id"]},
    )
    conn.execute(
        text("UPDATE capacity_claims SET appointment_id = :a, replaces_claim_id = CAST(:r AS uuid) "
             "WHERE claim_id = CAST(:c AS uuid)"),
        {"a": appt, "r": old["claim_id"] if old else None, "c": claim["claim_id"]},
    )
    write_audit(conn, clock, action="BOOKING_REQUESTED", entity_type="capacity_claim", entity_id=claim["claim_id"],
                shipment_id=claim["shipment_id"], actor_type=actor.actor_type, actor_ref=actor.actor_ref,
                before={"status": "HELD"}, after={"status": "REQUESTED", "appointment_id": appt,
                                                  "rebook": old is not None})
    write_outbox(conn, clock, event_type="BOOKING_REQUESTED", aggregate_type="capacity_claim",
                 aggregate_id=claim["claim_id"], shipment_id=claim["shipment_id"],
                 payload={"claim_id": claim["claim_id"], "appointment_id": appt, "slot_id": claim["slot_id"],
                          "facility_id": claim["facility_id"], "window_start": claim["window_start"],
                          "window_end": claim["window_end"], "rebook": old is not None,
                          "slot_ids": claim["slot_ids"], "slot_count": claim["run_length"],
                          "replaces_claim_id": old["claim_id"] if old else None,
                          "needs_manual_approval": fresh.needs_manual_approval, "warnings": list(fresh.warnings)},
                 dedupe_key=f"BOOKING_REQUESTED:{claim['claim_id']}")
    return _reload(conn, claim["claim_id"])


release_hold = _claim_op("release_hold", release_hold_in_tx)
expire_hold = _claim_op("expire_hold", expire_hold_in_tx)
request_booking = _claim_op("request_booking", request_booking_in_tx)


# ---------------------------------------------------------------------------------------------- ops: confirm / reject

def _validate_target(conn, clock, settings, bundle: FactsBundle, eta, claim: dict, target_start_slot_id: str,
                     allow_reroute: bool = True, slot_count: int | None = None) -> dict:
    """Resolve the target (dock + start slot) to a run, lock its slots in time order, then require it feasible
    (reroute uses the target facility's facts) and free. A move onto the booking's own slots is refused
    (SLOT_NOT_FREE) unless only the booking's own rows are in the way: ops may shift a booking by one slot."""
    start = load_slot(conn, target_start_slot_id)
    if start is None:
        raise _refuse(R.SLOT_NOT_FREE, shipment_id=claim["shipment_id"], reasons=["SLOT_NOT_FOUND"])
    reroute = allow_reroute and start.facility_id != bundle.facility.facility_id
    ctx = load_facility_facts(conn, start.facility_id) if reroute else None
    shipment = bundle.shipment
    dock_slots = {x.slot_start_ts: x for x in load_slots(
        conn, start.facility_id, start.slot_start_ts,
        start.slot_start_ts + timedelta(minutes=lookahead_min(shipment, settings))) if x.dock_id == start.dock_id}
    if slot_count is None:
        run = build_run(dock_slots, start.slot_start_ts, shipment, settings)
        if run is None:
            raise _refuse(R.NOT_FEASIBLE, shipment_id=claim["shipment_id"], reasons=["RUN_TOO_SHORT"])
    else:  # ops chose the length: exactly `slot_count` contiguous slots on this dock; check_run enforces min / max
        dock_slots = {x.slot_start_ts: x for x in load_slots(
            conn, start.facility_id, start.slot_start_ts, start.slot_start_ts + timedelta(minutes=90 * slot_count))
            if x.dock_id == start.dock_id}
        chain = [start]
        while len(chain) < slot_count and dock_slots.get(chain[-1].slot_end_ts) is not None:
            chain.append(dock_slots[chain[-1].slot_end_ts])
        if len(chain) < slot_count:
            raise _refuse(R.NOT_FEASIBLE, shipment_id=claim["shipment_id"], reasons=["RUN_NOT_CONTIGUOUS"])
        run = tuple(chain)
    ids = [x.slot_id for x in run]
    cap_counts = _driver_cap_counts(conn, settings, bundle, claim["shipment_id"])  # lock before the slot rows
    conn.execute(text("SELECT 1 FROM appointment_slots WHERE slot_id = ANY(:ids) "
                      "ORDER BY slot_start_ts, slot_id FOR UPDATE"), {"ids": ids})
    fresh = recheck_run(conn, bundle, ids, eta, clock.now(), settings, target_facility=ctx)
    if not fresh.feasible:  # includes slot not OPEN / dock blocked
        raise _refuse(R.NOT_FEASIBLE, shipment_id=claim["shipment_id"], reasons=fresh.reasons)
    _refuse_if_cap(cap_counts, run, settings, bundle.facility.timezone, claim["shipment_id"])
    own = claim.get("claim_id") if claim.get("slot_ids") else None  # a booking may shift onto its own slots
    if len(free_slot_ids(conn, ids, exclude_booking=own,
                         exclude_appointment=claim.get("appointment_id") if own else None)) != len(ids):
        raise _refuse(R.SLOT_NOT_FREE, shipment_id=claim["shipment_id"], reasons=["SLOT_NOT_FREE"])
    return {"run": run, "slot_ids": ids, "slot": run[0], "reroute": reroute, "fresh": fresh}


def _move_claim(conn: Connection, clock: Clock, claim: dict, target) -> None:
    """Move a booking (all its rows) and its appointment to another run. Not deferrable FKs / indexes force
    an order: detach the appointment, drop the secondary rows (k may change, e.g. a 90-minute heavy-dock slot
    holds what two 60-minute slots did), move the appointment, move the primary row, re-create the secondary
    rows. A unique violation (claim or appointment index) aborts the whole transaction through `Refusal`."""
    slot, ids, now = target["slot"], target["slot_ids"], clock.now()
    try:
        conn.execute(text("UPDATE capacity_claims SET appointment_id = NULL WHERE claim_id = CAST(:c AS uuid)"),
                     {"c": claim["claim_id"]})
        conn.execute(text("DELETE FROM capacity_claims WHERE booking_ref = CAST(:c AS uuid) AND run_index > 0"),
                     {"c": claim["claim_id"]})
        conn.execute(text("UPDATE appointments SET slot_id = :s, updated_at = :now WHERE appointment_id = :a"),
                     {"s": slot.slot_id, "now": now, "a": claim["appointment_id"]})
        conn.execute(
            text("UPDATE capacity_claims SET slot_id = :s, facility_id = :f, window_start = :ws, window_end = :we, "
                 "run_length = :k, appointment_id = :a, updated_at = :now WHERE claim_id = CAST(:c AS uuid)"),
            {"s": slot.slot_id, "f": slot.facility_id, "ws": slot.slot_start_ts, "we": slot.slot_end_ts,
             "k": len(ids), "a": claim["appointment_id"], "now": now, "c": claim["claim_id"]})
        for i, slot_id in enumerate(ids[1:], start=1):
            conn.execute(
                text("""INSERT INTO capacity_claims
                        (booking_ref, run_index, run_length, shipment_id, slot_id, facility_id, window_start,
                         window_end, status, held_at, expires_at, requested_at, confirmed_at, created_by_type,
                         created_by_ref, created_at, updated_at)
                        SELECT p.booking_ref, :i, p.run_length, p.shipment_id, s.slot_id, s.facility_id,
                               s.slot_start_ts, s.slot_end_ts, p.status, p.held_at, p.expires_at, p.requested_at,
                               p.confirmed_at, p.created_by_type, p.created_by_ref, p.created_at, :now
                        FROM capacity_claims p, appointment_slots s
                        WHERE p.claim_id = CAST(:c AS uuid) AND s.slot_id = :slot"""),
                {"i": i, "now": now, "c": claim["claim_id"], "slot": slot_id})
    except DBAPIError as exc:
        if (db.is_unique_violation(exc, "ux_active_claim_per_slot")
                or db.is_unique_violation(exc, "ux_active_appointment_per_slot")):
            raise _refuse(R.SLOT_NOT_FREE, shipment_id=claim["shipment_id"], reasons=["SLOT_NOT_FREE"]) from exc
        raise


def _reroute_shipment(conn, clock, actor, claim, new_facility: str, old_destination: str) -> None:
    conn.execute(text("UPDATE shipments SET destination_facility_id = :f, updated_at = :now WHERE shipment_id = :s"),
                 {"f": new_facility, "now": clock.now(), "s": claim["shipment_id"]})
    write_audit(conn, clock, action="SHIPMENT_REROUTED", entity_type="shipment", entity_id=claim["shipment_id"],
                shipment_id=claim["shipment_id"], actor_type=actor.actor_type, actor_ref=actor.actor_ref,
                before={"destination_facility_id": old_destination}, after={"destination_facility_id": new_facility})


def confirm_booking_in_tx(
    conn, clock, settings, *, actor: Actor, claim_id: str, target_start_slot_id: str | None = None,
) -> CapacityResult:
    """OPS only. REQUESTED -> CONFIRMED, optionally on another dock / facility (`target_slot_id`).

    The slot ends up confirmed only if `recheck_slot` passes for it (the current slot, or the target): otherwise
    NOT_FEASIBLE with the reasons and the REQUESTED claim stays untouched, so ops can reassign or reject.
    `needs_manual_approval` (after the last new start) is NOT a refusal: this confirm is the manual approval and
    is recorded in the audit row.

    Order inside the transaction (indexes are not deferrable): validate + lock the target -> cancel the
    shipment's OLD confirmed booking (rebook swap, REBOOK_SWAP) -> move the claim to the target -> confirm
    the new claim and appointment (is_current = true). Confirming a request whose slot's facility is not the
    shipment's destination (planning changed it) is refused with an E7 escalation unless ops gives an
    explicit target."""
    _check_actor("confirm_booking", actor)
    claim = _lock_claim(conn, claim_id)
    _guard(claim, "CONFIRMED", "confirm_booking")
    sid = claim["shipment_id"]
    ship = _gate(conn, sid)
    bundle, eta = _eta_bundle(conn, clock, settings, sid)
    target = None
    if target_start_slot_id and target_start_slot_id != claim["slot_id"]:
        target = _validate_target(conn, clock, settings, bundle, eta, claim, target_start_slot_id)
        check = target["fresh"]
    elif claim["facility_id"] != ship["destination_facility_id"]:
        esc = raise_escalation(
            conn, clock, trigger_code="E7", trigger_detail="FACILITY_MISMATCH", shipment_id=sid,
            driver_id=ship["driver_id"], dedupe_key=f"B4:FACILITY_MISMATCH:{sid}:{claim['claim_id']}",
            handoff={"summary_code": "BOOKING_FACILITY_MISMATCH",
                     "facts": {"claim_id": claim["claim_id"], "slot_facility_id": claim["facility_id"],
                               "destination_facility_id": ship["destination_facility_id"]}})
        return _res(R.FACILITY_MISMATCH, claim, escalation_id=esc, reasons=("FACILITY_MISMATCH",))
    else:
        check = recheck_run(conn, bundle, claim["slot_ids"], eta, clock.now(), settings)
        if not check.feasible:
            raise _refuse(R.NOT_FEASIBLE, shipment_id=sid, claim_id=claim["claim_id"], status=claim["status"],
                          slot_id=claim["slot_id"], reasons=check.reasons, warnings=check.warnings)

    old = next((c for c in _active_claims(conn, sid) if c["status"] in BOOKED_CLAIM_STATUSES), None)
    if old is not None and old["status"] == "IN_PROGRESS":
        raise _refuse(R.OLD_BOOKING_STARTED, shipment_id=sid, claim_id=claim["claim_id"],
                      reasons=["OLD_BOOKING_IN_PROGRESS"])
    swapped = None
    if old is not None:  # release-old-before-confirm-new
        old_row = _reload(conn, old["claim_id"])
        _transition(conn, clock, actor, "confirm_booking", old_row, "CANCELLED", end_reason="REBOOK_SWAP",
                    cancellation_reason="REBOOK_SWAP", event="BOOKING_CANCELLED", slot_freed=True,
                    audit_action="BOOKING_CANCELLED_REBOOK_SWAP", payload={"replaced_by_claim_id": claim["claim_id"]})
        swapped = old["claim_id"]
    old_slot, old_row = claim["slot_id"], claim
    if target is not None:
        _move_claim(conn, clock, claim, target)
        if target["reroute"]:
            _reroute_shipment(conn, clock, actor, claim, target["slot"].facility_id, ship["destination_facility_id"])
        claim = _reload(conn, claim["claim_id"])
    row = _transition(
        conn, clock, actor, "confirm_booking", claim, "CONFIRMED", event="BOOKING_CONFIRMED",
        audit_action="BOOKING_CONFIRMED", extra_claim_sets=", confirmed_at = :now",
        audit_extra={"needs_manual_approval": check.needs_manual_approval, "warnings": list(check.warnings),
                     "manual_approval_by_ops_confirm": check.needs_manual_approval},
        payload={"dock_id": claim["dock_id"], "dock_code": claim["dock_code"],
                 "arrive_by": _arrive_by(settings, claim["window_start"]),
                 "replaced_claim_id": swapped, "moved_from_slot_id": old_slot if target else None,
                 "slot_ids": claim["slot_ids"], "slot_count": claim["run_length"],
                 "rerouted": bool(target and target["reroute"])})
    if target is not None:
        _slot_freed(conn, clock, old_row, "REASSIGNED")
    return _res(R.CONFIRMED, row, warnings=check.warnings, needs_manual_approval=check.needs_manual_approval,
                detail={"arrive_by": _arrive_by(settings, row["window_start"]), "swapped_claim_id": swapped,
                        "rerouted": bool(target and target["reroute"])})


def confirm_booking(
    engine, clock, settings, *, actor: Actor, idempotency_key: str, claim_id: str,
    target_start_slot_id: str | None = None,
) -> CapacityResult:
    return _run(engine, clock, op="confirm_booking", actor=actor, key=idempotency_key,
                request={"claim_id": claim_id, "target_start_slot_id": target_start_slot_id},
                shipment_id=_shipment_of_claim(engine, claim_id),
                body=lambda conn: confirm_booking_in_tx(conn, clock, settings, actor=actor, claim_id=claim_id,
                                                        target_start_slot_id=target_start_slot_id))


def reassign_booking_in_tx(
    conn, clock, settings, *, actor: Actor, claim_id: str, target_start_slot_id: str, reason: str,
    slot_count: int | None = None,
) -> CapacityResult:
    """OPS only. CONFIRMED -> CONFIRMED on another slot (dock change / reroute). Same locked path as
    `confirm_booking`: lock target, feasible + free, then move claim and appointment together."""
    _check_actor("reassign_booking", actor)
    if not reason or not reason.strip():
        raise ValueError("a reason is required")
    claim = _lock_claim(conn, claim_id)
    _guard(claim, "CONFIRMED", "reassign_booking")
    sid = claim["shipment_id"]
    ship = _gate(conn, sid)
    if target_start_slot_id == claim["slot_id"] and (slot_count is None or slot_count == claim["run_length"]):
        raise _refuse(R.SLOT_NOT_FREE, shipment_id=sid, reasons=["SAME_SLOT"])
    bundle, eta = _eta_bundle(conn, clock, settings, sid)
    target = _validate_target(conn, clock, settings, bundle, eta, claim, target_start_slot_id, slot_count=slot_count)
    old_slot, old_row = claim["slot_id"], claim
    _move_claim(conn, clock, claim, target)
    if target["reroute"]:
        _reroute_shipment(conn, clock, actor, claim, target["slot"].facility_id, ship["destination_facility_id"])
    row = _reload(conn, claim["claim_id"])
    write_audit(conn, clock, action="BOOKING_MOVED", entity_type="capacity_claim", entity_id=claim["claim_id"],
                shipment_id=sid, actor_type=actor.actor_type, actor_ref=actor.actor_ref, reason=reason,
                before={"slot_id": old_slot},
                after={"slot_id": row["slot_id"], "rerouted": target["reroute"],
                       "needs_manual_approval": target["fresh"].needs_manual_approval})
    write_outbox(conn, clock, event_type="BOOKING_MOVED", aggregate_type="capacity_claim",
                 aggregate_id=claim["claim_id"], shipment_id=sid,
                 payload={"claim_id": claim["claim_id"], "from_slot_id": old_slot, "slot_id": row["slot_id"],
                          "slot_ids": row["slot_ids"], "slot_count": row["run_length"], "dock_code": row["dock_code"], "window_start": row["window_start"],
                          "window_end": row["window_end"], "rerouted": target["reroute"],
                          "arrive_by": _arrive_by(settings, row["window_start"])},
                 dedupe_key=f"BOOKING_MOVED:{claim['claim_id']}:{row['slot_id']}")
    _slot_freed(conn, clock, old_row, "REASSIGNED")
    return _res(R.CONFIRMED, row, warnings=target["fresh"].warnings,
                needs_manual_approval=target["fresh"].needs_manual_approval,
                detail={"moved_from_slot_id": old_slot, "rerouted": target["reroute"]})


def reassign_booking(engine, clock, settings, *, actor: Actor, idempotency_key: str, claim_id: str,
                     target_start_slot_id: str, reason: str, slot_count: int | None = None) -> CapacityResult:
    """`slot_count` (optional): ops chose the new run length (the shipment page's Modify)."""
    req = {"claim_id": claim_id, "target_start_slot_id": target_start_slot_id, "reason": reason}
    if slot_count is not None:
        req["slot_count"] = slot_count
    return _run(engine, clock, op="reassign_booking", actor=actor, key=idempotency_key,
                request=req, shipment_id=_shipment_of_claim(engine, claim_id),
                body=lambda conn: reassign_booking_in_tx(conn, clock, settings, actor=actor, claim_id=claim_id,
                                                         target_start_slot_id=target_start_slot_id, reason=reason,
                                                         slot_count=slot_count))


def ops_cancel_booking_in_tx(conn, clock, settings, *, actor: Actor, claim_id: str, reason: str) -> CapacityResult:
    """OPS only. REQUESTED / CONFIRMED -> CANCELLED, every slot of the run freed in the same transaction (the
    group release in `_transition`), audit + BOOKING_CANCELLED + SLOT_FREED outbox events. Refused once unloading
    has started or finished (INVALID_STATE with BOOKING_IN_PROGRESS / BOOKING_COMPLETED)."""
    _check_actor("ops_cancel_booking", actor)
    if not reason or not reason.strip():
        raise ValueError("a reason is required")
    claim = _lock_claim(conn, claim_id)
    if claim["status"] in ("IN_PROGRESS", "COMPLETED"):
        raise Refusal(CapacityResult(
            R.INVALID_STATE, shipment_id=claim["shipment_id"], claim_id=claim["claim_id"], status=claim["status"],
            slot_id=claim["slot_id"], reasons=("BOOKING_" + claim["status"],),
            detail={"operation": "ops_cancel_booking"}))
    _guard(claim, "CANCELLED", "ops_cancel_booking")
    row = _transition(conn, clock, actor, "ops_cancel_booking", claim, "CANCELLED", end_reason="OPS_CANCEL",
                      cancellation_reason="OPS_CANCEL", event="BOOKING_CANCELLED", slot_freed=True,
                      audit_action="BOOKING_CANCELLED_BY_OPS", reason=reason.strip()[:500])
    return _res(R.CANCELLED, row, reasons=("OPS_CANCEL",))


def ops_cancel_booking(engine, clock, settings, *, actor: Actor, idempotency_key: str, claim_id: str,
                       reason: str) -> CapacityResult:
    return _run(engine, clock, op="ops_cancel_booking", actor=actor, key=idempotency_key,
                request={"claim_id": claim_id, "reason": reason}, shipment_id=_shipment_of_claim(engine, claim_id),
                body=lambda conn: ops_cancel_booking_in_tx(conn, clock, settings, actor=actor, claim_id=claim_id,
                                                           reason=reason))


def reject_booking_in_tx(conn, clock, settings, *, actor: Actor, claim_id: str, reason: str) -> CapacityResult:
    """OPS only. REQUESTED -> REJECTED. Any old confirmed booking is untouched."""
    _check_actor("reject_booking", actor)
    if not reason or not reason.strip():
        raise ValueError("a reason is required")
    claim = _lock_claim(conn, claim_id)
    _guard(claim, "REJECTED", "reject_booking")
    row = _transition(conn, clock, actor, "reject_booking", claim, "REJECTED", end_reason=reason.strip()[:200],
                      event="BOOKING_REJECTED", slot_freed=True, reason=reason)
    return _res(R.REJECTED, row, reasons=("OPS_REJECTED",))


def reject_booking(engine, clock, settings, *, actor: Actor, idempotency_key: str, claim_id: str,
                   reason: str) -> CapacityResult:
    return _run(engine, clock, op="reject_booking", actor=actor, key=idempotency_key,
                request={"claim_id": claim_id, "reason": reason}, shipment_id=_shipment_of_claim(engine, claim_id),
                body=lambda conn: reject_booking_in_tx(conn, clock, settings, actor=actor, claim_id=claim_id,
                                                       reason=reason))


def book_initial_in_tx(conn, clock, settings, *, actor: Actor, shipment_id: str, start_slot_id: str,
                       idempotency_key: str | None = None, slot_count: int | None = None) -> CapacityResult:
    """OPS only. [*] -> CONFIRMED for a valid order that has no booking yet (booking_source PLANNER). The
    booking is the run that starts at `start_slot_id` (dock + start) and is as long as the load needs."""
    _check_actor("book_initial", actor)
    _gate(conn, shipment_id)
    if _active_claims(conn, shipment_id):
        raise _refuse(R.ALREADY_BOOKED, shipment_id=shipment_id, reasons=["ALREADY_BOOKED"])
    bundle, eta = _eta_bundle(conn, clock, settings, shipment_id)
    target = _validate_target(conn, clock, settings, bundle, eta, {"shipment_id": shipment_id}, start_slot_id,
                              allow_reroute=False, slot_count=slot_count)
    fresh, ids = target["fresh"], target["slot_ids"]
    now = clock.now()
    try:
        with conn.begin_nested():
            appt = _insert_appointment(conn, clock, shipment_id=shipment_id, slot_id=ids[0],
                                       status="CONFIRMED", source="PLANNER", is_current=True)
            claim_id = _insert_run(conn, shipment_id=shipment_id, slot_ids=ids, status="CONFIRMED", now=now,
                                   actor=actor, idempotency_key=idempotency_key, appointment_id=appt)
    except DBAPIError as exc:
        if db.is_unique_violation(exc, "ux_active_claim_per_slot") or \
                db.is_unique_violation(exc, "ux_active_appointment_per_slot"):
            raise _refuse(R.SLOT_NOT_FREE, shipment_id=shipment_id, reasons=["SLOT_NOT_FREE"]) from exc
        if any(db.is_unique_violation(exc, n) for n in (
                "ux_booked_claim_per_shipment", "ux_pending_claim_per_shipment",
                "ux_current_active_appointment_per_shipment")):
            raise _refuse(R.ALREADY_BOOKED, shipment_id=shipment_id, reasons=["ALREADY_BOOKED"]) from exc
        raise
    row = _reload(conn, claim_id)
    write_audit(conn, clock, action="BOOKING_CONFIRMED", entity_type="capacity_claim", entity_id=claim_id,
                shipment_id=shipment_id, actor_type=actor.actor_type, actor_ref=actor.actor_ref,
                after={"status": "CONFIRMED", "slot_id": ids[0], "slot_ids": ids, "source": "PLANNER",
                       "appointment_id": appt, "needs_manual_approval": fresh.needs_manual_approval})
    write_outbox(conn, clock, event_type="BOOKING_CONFIRMED", aggregate_type="capacity_claim",
                 aggregate_id=claim_id, shipment_id=shipment_id,
                 payload={"claim_id": claim_id, "appointment_id": appt, "slot_id": ids[0], "slot_ids": ids,
                          "slot_count": len(ids), "facility_id": row["facility_id"], "dock_id": row["dock_id"],
                          "dock_code": row["dock_code"], "window_start": row["window_start"],
                          "window_end": row["window_end"], "initial": True,
                          "arrive_by": _arrive_by(settings, row["window_start"])},
                 dedupe_key=f"BOOKING_CONFIRMED:{claim_id}")
    return _res(R.CONFIRMED, row, warnings=fresh.warnings, needs_manual_approval=fresh.needs_manual_approval,
                detail={"arrive_by": _arrive_by(settings, row["window_start"])})


def book_initial(engine, clock, settings, *, actor: Actor, idempotency_key: str, shipment_id: str,
                 start_slot_id: str, slot_count: int | None = None) -> CapacityResult:
    """`slot_count` (optional): ops chose the run length; the minimum for the load and `max_run_slots` still apply."""
    req = {"shipment_id": shipment_id, "start_slot_id": start_slot_id}
    if slot_count is not None:
        req["slot_count"] = slot_count
    return _run(engine, clock, op="book_initial", actor=actor, key=idempotency_key,
                request=req, shipment_id=shipment_id,
                body=lambda conn: book_initial_in_tx(conn, clock, settings, actor=actor, shipment_id=shipment_id,
                                                     start_slot_id=start_slot_id, idempotency_key=idempotency_key,
                                                     slot_count=slot_count))


# ---------------------------------------------------------------------------------------------- cancel (two steps)

def _cancel_block_reasons(conn: Connection, claim: dict, now: datetime) -> list[str]:
    """Why a driver may not cancel by chat any more (empty = allowed). REQUESTED is always allowed."""
    if claim["status"] == "IN_PROGRESS":
        return ["IN_PROGRESS"]
    if claim["status"] == "REQUESTED":
        return []
    reasons: list[str] = []
    if now >= claim["window_start"]:
        reasons.append("SLOT_STARTED")
    gate = conn.execute(
        text("""SELECT (SELECT count(*) FROM facility_checkins WHERE shipment_id = :s AND gate_in_ts IS NOT NULL)
                     + (SELECT count(*) FROM facility_events WHERE shipment_id = :s AND event_type = 'GATE_IN'
                                                                    AND undone_at IS NULL AND NOT is_unbooked) AS n,
                       (SELECT current_status FROM shipments WHERE shipment_id = :s) AS st"""),
        {"s": claim["shipment_id"]},
    ).mappings().one()
    if gate["n"]:
        reasons.append("GATE_IN_RECORDED")
    if gate["st"] in ("AT_GATE", "WAITING", "IN_DOCK"):
        reasons.append("TRUCK_AT_GATE")
    return reasons


def _escalate_cancel(conn, clock, claim: dict, ship: dict, reasons: list[str], summary: str) -> CapacityResult:
    esc = raise_escalation(
        conn, clock, trigger_code="E9", trigger_detail=",".join(reasons), shipment_id=claim["shipment_id"],
        driver_id=ship["driver_id"], dedupe_key=f"B4:E9:{summary}:{claim['shipment_id']}:{claim['claim_id']}",
        handoff={"summary_code": summary, "facts": {"claim_id": claim["claim_id"], "status": claim["status"],
                                                    "reasons": reasons}})
    return _res(R.ESCALATE, claim, escalation_id=esc, reasons=tuple(reasons))


def _invalid_for_cancel(claim: dict) -> Refusal:
    return Refusal(CapacityResult(R.INVALID_STATE, shipment_id=claim["shipment_id"], claim_id=claim["claim_id"],
                                  status=claim["status"], slot_id=claim["slot_id"], reasons=("INVALID_STATE",),
                                  detail={"operation": "cancel_booking", "wanted_status": "CANCELLED"}))


def prepare_cancel_in_tx(conn, clock, settings, *, actor: Actor, claim_id: str) -> CapacityResult:
    """Step 1 of a driver cancel. Changes nothing about the booking. Returns a single-use token valid for
    `cancel_token_min` minutes plus an impact summary. Too late for chat (slot started, unloading, truck at
    the gate) -> ESCALATE + escalation E9 instead."""
    _check_actor("prepare_cancel", actor)
    claim = _lock_claim(conn, claim_id)
    _own_claim(conn, actor, claim)
    if claim["status"] not in ("REQUESTED", "CONFIRMED", "IN_PROGRESS"):
        raise _invalid_for_cancel(claim)
    ship = conn.execute(text("SELECT shipment_id, driver_id, current_status FROM shipments WHERE shipment_id = :s"),
                        {"s": claim["shipment_id"]}).mappings().one()
    now = clock.now()
    blocked = _cancel_block_reasons(conn, claim, now)
    if blocked:
        return _escalate_cancel(conn, clock, claim, ship, blocked, "CANCEL_TOO_LATE")
    others = [c for c in _active_claims(conn, claim["shipment_id"], lock=False)
              if c["claim_id"] != claim["claim_id"]]
    token = secrets.token_urlsafe(24)
    expires = now + timedelta(minutes=settings.cancel_token_min)
    conn.execute(
        text("INSERT INTO cancel_confirmations (token, claim_id, shipment_id, actor_ref, created_at, expires_at) "
             "VALUES (:t, :c, :s, :a, :now, :exp)"),
        {"t": token, "c": claim["claim_id"], "s": claim["shipment_id"], "a": actor.actor_ref, "now": now,
         "exp": expires})
    write_audit(conn, clock, action="CANCEL_PREPARED", entity_type="capacity_claim", entity_id=claim["claim_id"],
                shipment_id=claim["shipment_id"], actor_type=actor.actor_type, actor_ref=actor.actor_ref,
                after={"token_expires_at": expires})
    impact = {"status": claim["status"], "window_start": claim["window_start"], "window_end": claim["window_end"],
              "dock_code": claim["dock_code"], "slot_count": claim["run_length"], "frees_slot": True, "other_active_bookings": len(others),
              "load_left_without_slot": not others}
    return _res(R.CANCEL_PREPARED, claim, token=token, token_expires_at=expires, impact=impact)


def prepare_cancel(engine, clock, settings, *, actor: Actor, idempotency_key: str, claim_id: str) -> CapacityResult:
    return _run(engine, clock, op="prepare_cancel", actor=actor, key=idempotency_key, request={"claim_id": claim_id},
                shipment_id=_shipment_of_claim(engine, claim_id),
                body=lambda conn: prepare_cancel_in_tx(conn, clock, settings, actor=actor, claim_id=claim_id))


def cancel_booking_in_tx(conn, clock, settings, *, actor: Actor, token: str, explicit_yes: bool) -> CapacityResult:
    """Step 2. REQUESTED / CONFIRMED -> CANCELLED. Code checks: the token exists, is unused and unexpired,
    belongs to this actor, `explicit_yes is True` (computed by the caller from the driver's answer, never
    by the LLM), and the actor still owns the shipment. Any failure leaves the booking unchanged. A shipment
    left live with no other active booking raises escalation E9."""
    _check_actor("cancel_booking", actor)
    row = conn.execute(text("SELECT claim_id::text AS claim_id, shipment_id FROM cancel_confirmations "
                            "WHERE token = :t"), {"t": token}).mappings().first()
    if row is None:
        raise _refuse(R.TOKEN_INVALID, reasons=["TOKEN_NOT_FOUND"])
    conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s FOR UPDATE"), {"s": row["shipment_id"]})
    tok = conn.execute(text("SELECT actor_ref, expires_at, used_at FROM cancel_confirmations "
                            "WHERE token = :t FOR UPDATE"), {"t": token}).mappings().one()
    sid = row["shipment_id"]
    now = clock.now()
    if tok["used_at"] is not None:
        raise _refuse(R.TOKEN_INVALID, shipment_id=sid, reasons=["TOKEN_USED"])
    if now >= tok["expires_at"]:
        raise _refuse(R.TOKEN_INVALID, shipment_id=sid, reasons=["TOKEN_EXPIRED"])
    if actor.actor_ref != tok["actor_ref"]:
        raise _refuse(R.TOKEN_INVALID, shipment_id=sid, reasons=["TOKEN_ACTOR_MISMATCH"])
    if explicit_yes is not True:
        raise _refuse(R.TOKEN_INVALID, shipment_id=sid, reasons=["EXPLICIT_YES_REQUIRED"])
    claim = _lock_claim(conn, row["claim_id"])
    _own_claim(conn, actor, claim)  # the driver may have been reassigned since the token was issued
    if claim["status"] not in ("REQUESTED", "CONFIRMED", "IN_PROGRESS"):
        raise _invalid_for_cancel(claim)
    ship = conn.execute(text("SELECT shipment_id, driver_id, current_status FROM shipments WHERE shipment_id = :s"),
                        {"s": sid}).mappings().one()
    blocked = _cancel_block_reasons(conn, claim, now)  # state may have moved on since prepare_cancel
    if blocked:
        return _escalate_cancel(conn, clock, claim, ship, blocked, "CANCEL_TOO_LATE")
    cancelled = _transition(conn, clock, actor, "cancel_booking", claim, "CANCELLED", end_reason="DRIVER_CANCEL",
                            cancellation_reason="DRIVER_CANCEL", event="BOOKING_CANCELLED", slot_freed=True)
    conn.execute(text("UPDATE cancel_confirmations SET used_at = :now WHERE token = :t"), {"now": now, "t": token})
    esc = None
    if ship["current_status"] not in ("CANCELLED", "COMPLETED") and not _active_claims(conn, sid, lock=False):
        esc = raise_escalation(
            conn, clock, trigger_code="E9", trigger_detail="CANCEL_LEAVES_NO_SLOT", shipment_id=sid,
            driver_id=ship["driver_id"], dedupe_key=f"B4:E9:CANCEL:{sid}:{claim['claim_id']}",
            handoff={"summary_code": "CANCEL_LEAVES_NO_SLOT", "facts": {"claim_id": claim["claim_id"]}})
    return _res(R.CANCELLED, cancelled, escalation_id=esc, reasons=("DRIVER_CANCEL",))


def cancel_booking(engine, clock, settings, *, actor: Actor, idempotency_key: str, token: str,
                   explicit_yes: bool) -> CapacityResult:
    return _run(engine, clock, op="cancel_booking", actor=actor, key=idempotency_key,
                request={"token": token, "explicit_yes": explicit_yes}, shipment_id=_shipment_of_token(engine, token),
                body=lambda conn: cancel_booking_in_tx(conn, clock, settings, actor=actor, token=token,
                                                       explicit_yes=explicit_yes))


# ---------------------------------------------------------------------------------------------- lifecycle

def _lifecycle(op: str, to_status: str, event: str, outcome: str):
    """SYSTEM / OPS (gate events, B7). Moves the claim to `to_status`; the appointment follows."""
    def in_tx(conn, clock, settings, *, actor: Actor, claim_id: str) -> CapacityResult:
        _check_actor(op, actor)
        claim = _lock_claim(conn, claim_id)
        _guard(claim, to_status, op)
        row = _transition(conn, clock, actor, op, claim, to_status, event=event,
                          dedupe_suffix=clock.now().isoformat())
        return _res(outcome, row)

    in_tx.__name__ = f"{op}_in_tx"
    return in_tx, _claim_op(op, in_tx)


start_unloading_in_tx, start_unloading = _lifecycle("start_unloading", "IN_PROGRESS", "BOOKING_STARTED", R.IN_PROGRESS)
complete_in_tx, complete = _lifecycle("complete", "COMPLETED", "BOOKING_COMPLETED", R.COMPLETED)
mark_no_show_in_tx, mark_no_show = _lifecycle("mark_no_show", "NO_SHOW", "BOOKING_NO_SHOW", R.NO_SHOW)


def _undo(op: str, from_status: str, to_status: str, event: str, outcome: str):
    """Reverse a lifecycle step recorded by mistake (B7 'undo within undo_window_min'). Only inside the window,
    measured from the claim's last update (= the moment of the step being undone); otherwise UNDO_WINDOW_PASSED."""
    def in_tx(conn, clock, settings, *, actor: Actor, claim_id: str) -> CapacityResult:
        _check_actor(op, actor)
        claim = _lock_claim(conn, claim_id)
        if claim["status"] != from_status:
            raise Refusal(CapacityResult(
                R.INVALID_STATE, shipment_id=claim["shipment_id"], claim_id=claim["claim_id"],
                status=claim["status"], slot_id=claim["slot_id"], reasons=("INVALID_STATE",),
                detail={"operation": op, "wanted_status": to_status}))
        require_undo(from_status, to_status, op, claim["claim_id"])
        now = clock.now()
        if now - claim["updated_at"] > timedelta(minutes=settings.undo_window_min):
            raise _refuse(R.UNDO_WINDOW_PASSED, shipment_id=claim["shipment_id"], claim_id=claim["claim_id"],
                          status=claim["status"], reasons=["UNDO_WINDOW_PASSED"],
                          detail={"undo_window_min": settings.undo_window_min})
        _lock_booking_rows(conn, claim["claim_id"])
        try:
            with conn.begin_nested():
                conn.execute(
                    text("UPDATE capacity_claims SET status = :st, updated_at = :now, ended_at = NULL, "
                         "end_reason = NULL WHERE booking_ref = CAST(:c AS uuid)"),
                    {"st": to_status, "now": now, "c": claim["claim_id"]})
                if claim["appointment_id"]:
                    conn.execute(text("UPDATE appointments SET appointment_status = :st, updated_at = :now "
                                      "WHERE appointment_id = :a"),
                                 {"st": to_status, "now": now, "a": claim["appointment_id"]})
        except DBAPIError as exc:  # reversing COMPLETED re-occupies the slot; someone may have taken it since
            if (db.is_unique_violation(exc, "ux_active_claim_per_slot")
                    or db.is_unique_violation(exc, "ux_active_appointment_per_slot")):
                raise _refuse(R.SLOT_NOT_FREE, shipment_id=claim["shipment_id"], reasons=["SLOT_NOT_FREE"]) from exc
            if any(db.is_unique_violation(exc, n) for n in (
                    "ux_booked_claim_per_shipment", "ux_current_active_appointment_per_shipment")):
                raise _refuse(R.ALREADY_BOOKED, shipment_id=claim["shipment_id"], reasons=["ALREADY_BOOKED"]) from exc
            raise
        write_audit(conn, clock, action=f"CLAIM_{op.upper()}", entity_type="capacity_claim",
                    entity_id=claim["claim_id"], shipment_id=claim["shipment_id"], actor_type=actor.actor_type,
                    actor_ref=actor.actor_ref, before={"status": from_status, "operation": op},
                    after={"status": to_status, "undo": True, "undone_step_at": claim["updated_at"]})
        write_outbox(conn, clock, event_type=event, aggregate_type="capacity_claim", aggregate_id=claim["claim_id"],
                     shipment_id=claim["shipment_id"],
                     payload={"claim_id": claim["claim_id"], "slot_id": claim["slot_id"], "status": to_status},
                     dedupe_key=f"{event}:{claim['claim_id']}:{now.isoformat()}")
        return _res(outcome, _reload(conn, claim["claim_id"]), detail={"undone": True})

    in_tx.__name__ = f"{op}_in_tx"
    return in_tx, _claim_op(op, in_tx)


undo_start_unloading_in_tx, undo_start_unloading = _undo(
    "undo_start_unloading", "IN_PROGRESS", "CONFIRMED", "BOOKING_START_UNDONE", R.CONFIRMED)
undo_complete_in_tx, undo_complete = _undo(
    "undo_complete", "COMPLETED", "IN_PROGRESS", "BOOKING_COMPLETE_UNDONE", R.IN_PROGRESS)


def cancel_for_shipment_in_tx(conn, clock, settings, *, actor: Actor, shipment_id: str) -> CapacityResult:
    """SYSTEM / OPS. The order was cancelled upstream: release the HELD claim, cancel the REQUESTED / CONFIRMED
    ones (reason SHIPMENT_CANCELLED). A claim already IN_PROGRESS is left alone (listed in `detail`)."""
    _check_actor("cancel_for_shipment", actor)
    exists = conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s FOR UPDATE"),
                          {"s": shipment_id}).first()
    if exists is None:
        raise _refuse(R.ORDER_NOT_BOOKABLE, shipment_id=shipment_id, reasons=["SHIPMENT_NOT_FOUND"])
    done: list[str] = []
    skipped: list[str] = []
    for c in _active_claims(conn, shipment_id):
        row = _reload(conn, c["claim_id"])
        if c["status"] == "IN_PROGRESS":
            skipped.append(c["claim_id"])
        elif c["status"] == "HELD":
            _transition(conn, clock, actor, "cancel_for_shipment", row, "RELEASED",
                        end_reason="SHIPMENT_CANCELLED", event="HOLD_RELEASED", slot_freed=True)
            done.append(c["claim_id"])
        else:
            _transition(conn, clock, actor, "cancel_for_shipment", row, "CANCELLED",
                        end_reason="SHIPMENT_CANCELLED", cancellation_reason="SHIPMENT_CANCELLED",
                        event="SHIPMENT_CANCELLED", slot_freed=True)
            done.append(c["claim_id"])
    return CapacityResult(R.CANCELLED, shipment_id=shipment_id, reasons=("SHIPMENT_CANCELLED",),
                          detail={"cancelled_claims": done, "skipped_in_progress": skipped})


def cancel_for_shipment(engine, clock, settings, *, actor: Actor, idempotency_key: str,
                        shipment_id: str) -> CapacityResult:
    return _run(engine, clock, op="cancel_for_shipment", actor=actor, key=idempotency_key,
                request={"shipment_id": shipment_id}, shipment_id=shipment_id,
                body=lambda conn: cancel_for_shipment_in_tx(conn, clock, settings, actor=actor,
                                                            shipment_id=shipment_id))
