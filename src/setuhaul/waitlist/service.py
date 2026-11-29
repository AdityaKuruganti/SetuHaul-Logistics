"""Waiting list operations. Rules for who is offered what live here and in the sweeper's `process_waitlists`;
whether a slot can be held at all is decided by the capacity service (B4) only.

* A window is a run start at a facility (`window_start`). `window_end` stores the end of the shortest feasible run
  at the time of joining (information only: another driver's load may need a longer or shorter run).
* FIFO per window by (joined_at, id). Strict: only the first in line is offered; if it is no longer feasible it
  is EXPIRED (NOT_FEASIBLE) and the next one is considered.
* An offer (status OFFERED, `offer_expires_at`, informational `offered_slot_id`) reserves NOTHING. Accepting
  takes a normal HELD hold in the same transaction that marks the entry ACCEPTED. If the window was taken in the
  meantime the entry goes back to WAITING and keeps its place (joined_at is unchanged).
* Decline: the entry is DECLINED; the next in line is offered on the next sweep (not immediately).
* Idempotency: `join_waitlist` stores its key on the entry; `accept_offer` derives the hold's key from the entry
  and the caller's key, and replays when the entry is already ACCEPTED.
* Ownership: every operation takes a REQUIRED `actor`. A DRIVER may only act on their own shipment / entry
  (`actor_ref` == the shipment's driver id), otherwise NOT_YOUR_BOOKING and nothing changes. OPS and SYSTEM may
  act for any driver; an OPS accept takes the hold as SYSTEM (the capacity service only lets drivers and the
  system hold) and the audit row records the OPS actor.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError

from setuhaul import db
from setuhaul.capacity import results as R
from setuhaul.capacity.queries import evaluate_runs, free_slot_ids, order_gate, runs_at
from setuhaul.capacity.results import CapacityResult
from setuhaul.capacity.service import DRIVER, OPS, SYSTEM, Actor, Refusal, hold_window_in_tx
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.facts import FactsBundle, SlotFacts, load_facts
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.tracing import start_span

ACTIVE = ("WAITING", "OFFERED")

# outcomes / statuses
WAITING, OFFERED, ACCEPTED, DECLINED, EXPIRED, CANCELLED = (
    "WAITING", "OFFERED", "ACCEPTED", "DECLINED", "EXPIRED", "CANCELLED")
WINDOW_AVAILABLE = "WINDOW_AVAILABLE"
ALREADY_WAITING = "ALREADY_WAITING"
ORDER_NOT_BOOKABLE = "ORDER_NOT_BOOKABLE"
NOT_FEASIBLE = "NOT_FEASIBLE"
OFFER_EXPIRED = "OFFER_EXPIRED"
NOT_OFFERED = "NOT_OFFERED"
ENTRY_NOT_FOUND = "ENTRY_NOT_FOUND"
HELD = "HELD"
WINDOW_TAKEN = "WINDOW_TAKEN"
INVALID_STATE = "INVALID_STATE"
NOT_YOUR_BOOKING = "NOT_YOUR_BOOKING"


@dataclass(frozen=True)
class WaitlistResult:
    outcome: str
    entry_id: int | None = None
    shipment_id: str | None = None
    facility_id: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    status: str | None = None  # entry status after the call
    position: int | None = None  # 1 = first in line (WAITING / OFFERED entries only)
    offer_expires_at: datetime | None = None
    claim_id: str | None = None  # the HELD booking after an accepted offer
    hold_expires_at: datetime | None = None
    reasons: tuple[str, ...] = ()
    capacity: CapacityResult | None = None  # the hold's own result (fresh accept only)
    replayed: bool = False


@dataclass(frozen=True)
class Assessment:
    """Read-only view of a window for one shipment right now."""
    reasons: tuple[str, ...]  # why no run is feasible (empty when feasible_runs is not empty)
    feasible_runs: tuple[tuple[SlotFacts, ...], ...] = ()
    free_runs: tuple[tuple[SlotFacts, ...], ...] = ()


def assess_window(conn: Connection, clock: Clock, settings: Settings, shipment_id: str, facility_id: str,
                  window_start: datetime) -> Assessment:
    """Feasible runs (B3 `check_run`) and free feasible runs (B4 claims) for this shipment at this run start.
    Plain reads, no locks."""
    bundle: FactsBundle = load_facts(conn, shipment_id)
    if bundle.shipment.destination_facility_id != facility_id:
        return Assessment(("WRONG_FACILITY",))
    now = clock.now()
    eta = estimate_eta(bundle.shipment, bundle.eta_updates, now, settings)
    runs = runs_at(conn, bundle, window_start, settings)
    if not runs:
        return Assessment(("WINDOW_NOT_FOUND",))
    evaluated = evaluate_runs(bundle, runs, eta, now, settings)
    feasible = tuple(tuple(run) for run, res in evaluated if res.feasible)
    if not feasible:
        return Assessment(tuple(sorted({x for _, r in evaluated for x in r.reasons})))
    free = set(free_slot_ids(conn, [s.slot_id for run in feasible for s in run]))
    return Assessment((), feasible, tuple(run for run in feasible if all(s.slot_id in free for s in run)))


def check_actor(actor: Actor) -> None:
    if actor.actor_type not in (DRIVER, OPS, SYSTEM):
        raise ValueError(f"unknown actor type {actor.actor_type!r}")
    if actor.actor_type in (DRIVER, OPS) and not (actor.actor_ref and actor.actor_ref.strip()):
        raise ValueError(f"actor_ref is required for {actor.actor_type} actors")


def not_yours(actor: Actor, driver_id: str | None) -> bool:
    return actor.actor_type == DRIVER and (driver_id is None or actor.actor_ref != driver_id)


def position_of(conn: Connection, entry: dict[str, Any]) -> int | None:
    if entry["status"] not in ACTIVE:
        return None
    ahead = conn.execute(
        text("SELECT count(*) FROM waitlist_entries WHERE facility_id = :f AND window_start = :ws "
             "AND status IN ('WAITING','OFFERED') AND (joined_at, id) < (:ja, :id)"),
        {"f": entry["facility_id"], "ws": entry["window_start"], "ja": entry["joined_at"], "id": entry["id"]},
    ).scalar_one()
    return int(ahead) + 1


def load_entry(conn: Connection, entry_id: int, lock: bool = False) -> dict[str, Any] | None:
    row = conn.execute(text("SELECT * FROM waitlist_entries WHERE id = :i" + (" FOR UPDATE" if lock else "")),
                       {"i": entry_id}).mappings().first()
    return dict(row) if row else None


def _result(conn: Connection, outcome: str, entry: dict[str, Any], **kw: Any) -> WaitlistResult:
    return WaitlistResult(
        outcome, entry_id=entry["id"], shipment_id=entry["shipment_id"], facility_id=entry["facility_id"],
        window_start=entry["window_start"], window_end=entry["window_end"], status=entry["status"],
        position=position_of(conn, entry), offer_expires_at=entry["offer_expires_at"], **kw)


def _payload(entry: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"entry_id": entry["id"], "facility_id": entry["facility_id"], "window_start": entry["window_start"],
            "window_end": entry["window_end"], **extra}


def end_entry(conn: Connection, clock: Clock, entry: dict[str, Any], to_status: str, reason: str, event: str,
              *, actor_type: str = "SYSTEM", actor_ref: str | None = None) -> bool:
    """WAITING / OFFERED -> a closed status, with audit + outbox. False when the entry had already moved on."""
    done = conn.execute(
        text("UPDATE waitlist_entries SET status = :st, reason_code = :r, ended_at = :now "
             "WHERE id = :id AND status IN ('WAITING','OFFERED') RETURNING id"),
        {"st": to_status, "r": reason, "now": clock.now(), "id": entry["id"]}).first()
    if done is None:
        return False
    write_audit(conn, clock, action=f"WAITLIST_{to_status}", entity_type="waitlist_entry",
                entity_id=str(entry["id"]), shipment_id=entry["shipment_id"], actor_type=actor_type,
                actor_ref=actor_ref, before={"status": entry["status"]},
                after={"status": to_status, "reason_code": reason})
    write_outbox(conn, clock, event_type=event, aggregate_type="waitlist_entry", aggregate_id=str(entry["id"]),
                 shipment_id=entry["shipment_id"], payload=_payload(entry, reason_code=reason),
                 dedupe_key=f"{event}:{entry['id']}")
    return True


# -------------------------------------------------------------------------------------------------- join / leave

def join_waitlist(engine: Engine, clock: Clock, settings: Settings, *, actor: Actor, shipment_id: str,
                  facility_id: str,
                  window_start: datetime, window_end: datetime | None = None,
                  idempotency_key: str) -> WaitlistResult:
    """Join the line for a run start that has no free feasible run right now. Refusals: ORDER_NOT_BOOKABLE (as
    B4), NOT_FEASIBLE (the window can never work for this load), WINDOW_AVAILABLE (hold it instead),
    ALREADY_WAITING. `window_end` is ignored (the run length follows from the load)."""
    if not idempotency_key:
        raise ValueError("idempotency_key is required")
    check_actor(actor)
    with start_span("waitlist.join", shipment_id=shipment_id) as span:
        with db.transaction(engine) as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"waitlist-join:{idempotency_key}"})
            prior = conn.execute(text("SELECT * FROM waitlist_entries WHERE idempotency_key = :k"),
                                 {"k": idempotency_key}).mappings().first()
            if prior is not None:
                if prior["shipment_id"] != shipment_id:
                    raise ValueError("idempotency_key was used for a different shipment")
                owner = conn.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = :s"),
                                     {"s": shipment_id}).scalar_one_or_none()
                if not_yours(actor, owner):
                    return WaitlistResult(NOT_YOUR_BOOKING, shipment_id=shipment_id, reasons=(NOT_YOUR_BOOKING,))
                span.set_attribute("outcome", "REPLAYED")
                return _result(conn, prior["status"], dict(prior), replayed=True)
            ship, reasons = order_gate(conn, shipment_id, lock=True)
            if ship is not None and not_yours(actor, ship["driver_id"]):
                span.set_attribute("outcome", NOT_YOUR_BOOKING)
                return WaitlistResult(NOT_YOUR_BOOKING, shipment_id=shipment_id, facility_id=facility_id,
                                      window_start=window_start, reasons=(NOT_YOUR_BOOKING,))
            if reasons:
                span.set_attribute("outcome", ORDER_NOT_BOOKABLE)
                return WaitlistResult(ORDER_NOT_BOOKABLE, shipment_id=shipment_id, facility_id=facility_id,
                                      window_start=window_start, reasons=tuple(reasons))
            a = assess_window(conn, clock, settings, shipment_id, facility_id, window_start)
            if not a.feasible_runs:
                span.set_attribute("outcome", NOT_FEASIBLE)
                return WaitlistResult(NOT_FEASIBLE, shipment_id=shipment_id, facility_id=facility_id,
                                      window_start=window_start, reasons=a.reasons)
            if a.free_runs:
                span.set_attribute("outcome", WINDOW_AVAILABLE)
                return WaitlistResult(WINDOW_AVAILABLE, shipment_id=shipment_id, facility_id=facility_id,
                                      window_start=window_start, window_end=a.free_runs[0][-1].slot_end_ts,
                                      reasons=(WINDOW_AVAILABLE,))
            run_end = a.feasible_runs[0][-1].slot_end_ts
            try:
                with conn.begin_nested():
                    row = conn.execute(
                        text("INSERT INTO waitlist_entries (shipment_id, facility_id, window_start, window_end, "
                             "status, joined_at, idempotency_key) VALUES (:s, :f, :ws, :we, 'WAITING', :now, :k) "
                             "RETURNING *"),
                        {"s": shipment_id, "f": facility_id, "ws": window_start, "we": run_end,
                         "now": clock.now(), "k": idempotency_key}).mappings().one()
            except DBAPIError as exc:
                if db.is_unique_violation(exc, "ux_waitlist_active_per_window"):
                    span.set_attribute("outcome", ALREADY_WAITING)
                    return WaitlistResult(ALREADY_WAITING, shipment_id=shipment_id, facility_id=facility_id,
                                          window_start=window_start, reasons=(ALREADY_WAITING,))
                raise
            entry = dict(row)
            write_audit(conn, clock, action="WAITLIST_JOINED", entity_type="waitlist_entry",
                        entity_id=str(entry["id"]), shipment_id=shipment_id, actor_type=actor.actor_type,
                        actor_ref=actor.actor_ref, after={"status": WAITING, "window_start": window_start})
            write_outbox(conn, clock, event_type="WAITLIST_JOINED", aggregate_type="waitlist_entry",
                         aggregate_id=str(entry["id"]), shipment_id=shipment_id, payload=_payload(entry),
                         dedupe_key=f"WAITLIST_JOINED:{entry['id']}")
            span.set_attribute("outcome", WAITING)
            return _result(conn, WAITING, entry)


def _close(engine: Engine, clock: Clock, actor: Actor, entry_id: int, to_status: str, reason: str, event: str,
           allowed: tuple[str, ...], op: str) -> WaitlistResult:
    check_actor(actor)
    with db.transaction(engine) as conn:
        probe = load_entry(conn, entry_id)
        if probe is None:
            return WaitlistResult(ENTRY_NOT_FOUND, entry_id=entry_id, reasons=(ENTRY_NOT_FOUND,))
        with start_span(f"waitlist.{op}", shipment_id=probe["shipment_id"]) as span:
            conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s FOR UPDATE"),
                         {"s": probe["shipment_id"]})
            entry = load_entry(conn, entry_id, lock=True)
            owner = conn.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = :s"),
                                 {"s": entry["shipment_id"]}).scalar_one_or_none()
            if not_yours(actor, owner):
                span.set_attribute("outcome", NOT_YOUR_BOOKING)
                return WaitlistResult(NOT_YOUR_BOOKING, entry_id=entry_id, reasons=(NOT_YOUR_BOOKING,))
            if entry["status"] == to_status:  # same request twice
                span.set_attribute("outcome", to_status)
                return _result(conn, to_status, entry, replayed=True)
            if entry["status"] not in allowed:
                span.set_attribute("outcome", INVALID_STATE)
                return _result(conn, INVALID_STATE, entry, reasons=(INVALID_STATE,))
            end_entry(conn, clock, entry, to_status, reason, event, actor_type=actor.actor_type,
                      actor_ref=actor.actor_ref)
            span.set_attribute("outcome", to_status)
            return _result(conn, to_status, load_entry(conn, entry_id))


def leave_waitlist(engine: Engine, clock: Clock, *, actor: Actor, entry_id: int) -> WaitlistResult:
    """WAITING / OFFERED -> CANCELLED (the driver no longer wants the window)."""
    return _close(engine, clock, actor, entry_id, CANCELLED, "LEFT", "WAITLIST_LEFT", ACTIVE, "leave")


def decline_offer(engine: Engine, clock: Clock, *, actor: Actor, entry_id: int) -> WaitlistResult:
    """OFFERED -> DECLINED. The next in line is offered on the next sweep (not immediately)."""
    return _close(engine, clock, actor, entry_id, DECLINED, "DRIVER_DECLINED", "WAITLIST_DECLINED", (OFFERED,), "decline")


# -------------------------------------------------------------------------------------------------- accept

def accept_offer(engine: Engine, clock: Clock, settings: Settings, *, actor: Actor, entry_id: int,
                 idempotency_key: str) -> WaitlistResult:
    """OFFERED and not expired -> take the normal HELD hold for the window and mark the entry ACCEPTED in ONE
    transaction. If the window is taken meanwhile (WINDOW_TAKEN) the entry returns to WAITING with its place; if it
    is no longer feasible it is EXPIRED (NOT_FEASIBLE). An expired offer returns OFFER_EXPIRED (the sweeper closes
    the entry and offers the next driver)."""
    if not idempotency_key:
        raise ValueError("idempotency_key is required")
    check_actor(actor)
    hold_key = f"waitlist-accept:{entry_id}:{idempotency_key}"
    with engine.connect() as probe:
        row = load_entry(probe, entry_id)
    if row is None:
        return WaitlistResult(ENTRY_NOT_FOUND, entry_id=entry_id, reasons=(ENTRY_NOT_FOUND,))
    shipment_id = row["shipment_id"]
    with start_span("waitlist.accept", shipment_id=shipment_id) as span:
        try:
            with db.transaction(engine) as conn:
                conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s FOR UPDATE"), {"s": shipment_id})
                entry = load_entry(conn, entry_id, lock=True)
                driver = conn.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = :s"),
                                      {"s": shipment_id}).scalar_one_or_none()
                if not_yours(actor, driver):
                    span.set_attribute("outcome", NOT_YOUR_BOOKING)
                    return WaitlistResult(NOT_YOUR_BOOKING, entry_id=entry_id, reasons=(NOT_YOUR_BOOKING,))
                if entry["status"] == ACCEPTED:
                    claim = conn.execute(
                        text("SELECT claim_id::text AS claim_id, expires_at FROM capacity_claims "
                             "WHERE idempotency_key = :k"), {"k": hold_key}).mappings().first()
                    if claim is not None:
                        span.set_attribute("outcome", "REPLAYED")
                        return _result(conn, HELD, entry, claim_id=claim["claim_id"],
                                       hold_expires_at=claim["expires_at"], replayed=True)
                if entry["status"] != OFFERED:
                    span.set_attribute("outcome", NOT_OFFERED)
                    return _result(conn, NOT_OFFERED, entry, reasons=(NOT_OFFERED, entry["status"]))
                if clock.now() >= entry["offer_expires_at"]:
                    span.set_attribute("outcome", OFFER_EXPIRED)
                    return _result(conn, OFFER_EXPIRED, entry, reasons=(OFFER_EXPIRED,))
                who = actor
                hold_actor = actor if actor.actor_type == DRIVER else Actor(SYSTEM, actor.actor_ref or "system")
                held = hold_window_in_tx(conn, clock, settings, actor=hold_actor, shipment_id=shipment_id,
                                         facility_id=entry["facility_id"], window_start=entry["window_start"],
                                         idempotency_key=hold_key)
                conn.execute(
                    text("UPDATE waitlist_entries SET status = 'ACCEPTED', accepted_claim_id = CAST(:c AS uuid), "
                         "reason_code = 'ACCEPTED', ended_at = :now WHERE id = :id"),
                    {"c": held.claim_id, "now": clock.now(), "id": entry_id})
                write_audit(conn, clock, action="WAITLIST_ACCEPTED", entity_type="waitlist_entry",
                            entity_id=str(entry_id), shipment_id=shipment_id, actor_type=who.actor_type,
                            actor_ref=who.actor_ref, before={"status": OFFERED},
                            after={"status": ACCEPTED, "claim_id": held.claim_id})
                write_outbox(conn, clock, event_type="WAITLIST_ACCEPTED", aggregate_type="waitlist_entry",
                             aggregate_id=str(entry_id), shipment_id=shipment_id,
                             payload=_payload(entry, claim_id=held.claim_id),
                             dedupe_key=f"WAITLIST_ACCEPTED:{entry_id}")
                span.set_attribute("outcome", HELD)
                return _result(conn, HELD, load_entry(conn, entry_id), claim_id=held.claim_id,
                               hold_expires_at=held.expires_at, capacity=held)
        except Refusal as exc:  # the transaction rolled back: nothing of the failed hold persists
            res = exc.result
        span.set_attribute("outcome", res.outcome)
        if res.outcome == R.WINDOW_TAKEN:
            return _back_to_waiting(engine, clock, entry_id, res)
        if res.outcome == R.NOT_FEASIBLE:
            with db.transaction(engine) as conn:
                entry = load_entry(conn, entry_id, lock=True)
                end_entry(conn, clock, entry, EXPIRED, "NOT_FEASIBLE", "WAITLIST_EXPIRED")
                return _result(conn, NOT_FEASIBLE, load_entry(conn, entry_id), reasons=res.reasons, capacity=res)
        with engine.connect() as conn:  # other refusals (REQUEST_PENDING, ORDER_NOT_BOOKABLE, ...): entry unchanged
            return _result(conn, res.outcome, load_entry(conn, entry_id), reasons=res.reasons, capacity=res)


def _back_to_waiting(engine: Engine, clock: Clock, entry_id: int, res: CapacityResult) -> WaitlistResult:
    with db.transaction(engine) as conn:
        entry = load_entry(conn, entry_id, lock=True)
        if entry["status"] == OFFERED:
            conn.execute(
                text("UPDATE waitlist_entries SET status = 'WAITING', offered_at = NULL, offer_expires_at = NULL, "
                     "offered_slot_id = NULL, reason_code = 'WINDOW_TAKEN' WHERE id = :id"), {"id": entry_id})
            write_audit(conn, clock, action="WAITLIST_OFFER_LOST", entity_type="waitlist_entry",
                        entity_id=str(entry_id), shipment_id=entry["shipment_id"], before={"status": OFFERED},
                        after={"status": WAITING, "reason_code": "WINDOW_TAKEN"})
            write_outbox(conn, clock, event_type="WAITLIST_OFFER_LOST", aggregate_type="waitlist_entry",
                         aggregate_id=str(entry_id), shipment_id=entry["shipment_id"],
                         payload=_payload(entry, reason_code="WINDOW_TAKEN"),
                         dedupe_key=f"WAITLIST_OFFER_LOST:{entry_id}:{entry['offered_at'].isoformat()}")
        return _result(conn, WINDOW_TAKEN, load_entry(conn, entry_id), reasons=(WINDOW_TAKEN,), capacity=res)
