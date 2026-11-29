"""Ops commands that are not capacity or facility operations themselves (B7): escalation take / resolve,
manual pickup mark, planning / carrier imports, slot generation, dock assignment, and OPS_MINUTES metering.

Thin by design: every booking rule stays in `setuhaul.capacity`; this module only composes service calls, adds
the ops audit trail and meters the minutes a queue item stayed open. Results are `CommandResult` (typed outcome,
JSON friendly) so the API can map outcomes to HTTP status codes in one place.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime
from typing import Any

from sqlalchemy import Connection, Engine, text

from setuhaul import idempotency
from setuhaul.capacity import Actor, OPS, confirm_booking, ops_cancel_booking, reassign_booking
from setuhaul.capacity.results import CapacityResult
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.errors import InputError
from setuhaul.ledger import write_audit
from setuhaul.metering import record_usage
from setuhaul.pickups.service import record_pickup
from setuhaul.slots.generator import generate_slots
from setuhaul.tracing import start_span

OPS_COMPONENT = "ops_console"
# OPS_MINUTES quantity = wall-clock minutes a queue item stayed open (opened -> resolved), not staff working time;
# it is a proxy for ops effort, and carries no text or personal data.
OPS_MINUTES = "OPS_MINUTES"

# outcomes
OK, NOT_FOUND, INVALID_STATE, ALREADY_TAKEN = "OK", "NOT_FOUND", "INVALID_STATE", "ALREADY_TAKEN"
IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
ALREADY_ACTIVE = "ALREADY_ACTIVE"
ALREADY_ISSUED = "ALREADY_ISSUED"


@dataclass(frozen=True)
class CommandResult:
    outcome: str
    entity_id: str | None = None
    shipment_id: str | None = None
    reasons: tuple[str, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CommandResult":
        d = dict(d)
        d["reasons"] = tuple(d.get("reasons", ()))
        return cls(**d)


def ops_actor(user) -> Actor:
    return Actor(OPS, str(user.user_id))


# ------------------------------------------------------------------------------------------------ metering

def minutes_between(start: datetime | None, end: datetime) -> float:
    return 0.0 if start is None else max(0.0, round((end - start).total_seconds() / 60, 2))


def meter_ops_minutes(conn: Connection, clock: Clock, *, shipment_id: str | None, opened_at: datetime | None,
                      queue: str) -> None:
    """One usage_events row (unit OPS_MINUTES): how long the queue item was open. No text, no personal data."""
    record_usage(conn, clock, component=OPS_COMPONENT, unit=OPS_MINUTES,
                 quantity=minutes_between(opened_at, clock.now()), shipment_id=shipment_id,
                 attributes={"node": queue})


def meter_after(engine: Engine, clock: Clock, *, shipment_id: str | None, opened_at: datetime | None,
                queue: str) -> None:
    """OPS_MINUTES metering for a queue item that a capacity command just closed (book-first, confirm, reject).

    BEST-EFFORT, in its OWN short transaction after the command committed: the capacity services own their
    transaction, so the usage row cannot join it. If the process dies between the two, the decision stands and the
    usage row is lost (a small under-count, never a wrong booking). Escalation resolve meters in the same
    transaction as the resolve instead."""
    with engine.begin() as conn:
        meter_ops_minutes(conn, clock, shipment_id=shipment_id, opened_at=opened_at, queue=queue)


def _requested_at(engine: Engine, claim_id: str) -> tuple[str | None, datetime | None]:
    if not _is_uuid(claim_id):
        return None, None
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT shipment_id, COALESCE(requested_at, created_at) AS opened FROM capacity_claims "
                 "WHERE claim_id = CAST(:c AS uuid)"), {"c": claim_id}).first()
    return (row[0], row[1]) if row else (None, None)


def _order_waiting_since(engine: Engine, shipment_id: str) -> datetime | None:
    with engine.connect() as conn:
        return conn.execute(text("SELECT checked_at FROM order_checks WHERE shipment_id = :s AND is_current"),
                            {"s": shipment_id}).scalar_one_or_none()


def metered(result: CapacityResult, ok_outcomes: tuple[str, ...]) -> bool:
    return result.outcome in ok_outcomes and not result.replayed


# ------------------------------------------------------------------------------------------------ bookings

def assign_dock(engine: Engine, clock: Clock, settings: Settings, *, user, claim_id: str,
                target_start_slot_id: str, reason: str, idempotency_key: str,
                slot_count: int | None = None) -> CapacityResult:
    """Put a booking on another dock (or facility). A REQUESTED claim is confirmed on the target (the confirm
    is the decision); a CONFIRMED one is reassigned. Both run B4's locked path."""
    with engine.connect() as conn:
        status = conn.execute(text("SELECT status FROM capacity_claims WHERE claim_id = CAST(:c AS uuid)"),
                              {"c": claim_id}).scalar_one_or_none() if _is_uuid(claim_id) else None
    if status == "REQUESTED":
        return confirm_booking(engine, clock, settings, actor=ops_actor(user), idempotency_key=idempotency_key,
                               claim_id=claim_id, target_start_slot_id=target_start_slot_id)
    return reassign_booking(engine, clock, settings, actor=ops_actor(user), idempotency_key=idempotency_key,
                            claim_id=claim_id, target_start_slot_id=target_start_slot_id, reason=reason,
                            slot_count=slot_count)


def cancel_booking(engine: Engine, clock: Clock, settings: Settings, *, user, claim_id: str, reason: str,
                   idempotency_key: str) -> CapacityResult:
    """Ops cancels a booking (whole run freed, one locked transaction). Reason required; refused while unloading / after."""
    return ops_cancel_booking(engine, clock, settings, actor=ops_actor(user), idempotency_key=idempotency_key,
                              claim_id=claim_id, reason=reason)


def _is_uuid(value: str) -> bool:
    import uuid
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


# ------------------------------------------------------------------------------------------------ run helper

def _run(engine: Engine, clock: Clock, user, op: str, key: str, request: dict, body) -> CommandResult:
    return idempotency.run_idempotent(
        engine, clock, op=op, key=key, actor=f"{user.role}:{user.user_id}", request=request, body=body,
        to_dict=lambda r: r.to_dict(), from_dict=CommandResult.from_dict,
        store=lambda r: r.outcome == OK, refusal_types=(_Refuse,), on_refusal=lambda e: e.result,
        reused=lambda: CommandResult(IDEMPOTENCY_KEY_REUSED), mark_replay=lambda r: replace(r, replayed=True))


class _Refuse(Exception):
    def __init__(self, result: CommandResult):
        super().__init__(result.outcome)
        self.result = result


# ------------------------------------------------------------------------------------------------ escalations

def take_escalation(engine: Engine, clock: Clock, *, user, escalation_id: str, idempotency_key: str) -> CommandResult:
    """OPEN -> IN_PROGRESS with the user as assignee. Taking your own item again is a no-op success; an item
    another user holds is refused (ALREADY_TAKEN)."""
    def body(conn: Connection) -> CommandResult:
        row = conn.execute(text("SELECT escalation_id, shipment_id, status, assigned_to FROM escalations "
                                "WHERE escalation_id = :e FOR UPDATE"), {"e": escalation_id}).mappings().first()
        if row is None:
            raise _Refuse(CommandResult(NOT_FOUND, escalation_id, reasons=("ESCALATION_NOT_FOUND",)))
        if row["status"] == "RESOLVED":
            raise _Refuse(CommandResult(INVALID_STATE, escalation_id, row["shipment_id"], ("ALREADY_RESOLVED",)))
        me = str(user.user_id)
        if row["status"] == "IN_PROGRESS" and row["assigned_to"] != me:
            raise _Refuse(CommandResult(ALREADY_TAKEN, escalation_id, row["shipment_id"], ("ASSIGNED_TO_OTHER",),
                                        {"assigned_to": row["assigned_to"]}))
        if row["status"] == "OPEN":
            conn.execute(text("UPDATE escalations SET status = 'IN_PROGRESS', assigned_to = :u "
                              "WHERE escalation_id = :e"), {"u": me, "e": escalation_id})
            write_audit(conn, clock, action="ESCALATION_TAKEN", entity_type="escalation", entity_id=escalation_id,
                        shipment_id=row["shipment_id"], actor_type="OPS", actor_ref=me,
                        before={"status": "OPEN"}, after={"status": "IN_PROGRESS", "assigned_to": me})
        return CommandResult(OK, escalation_id, row["shipment_id"], detail={"status": "IN_PROGRESS", "assigned_to": me})

    with start_span("ops.escalation.take", escalation_id=escalation_id, role=user.role):
        return _run(engine, clock, user, "ops.take_escalation", idempotency_key, {"e": escalation_id}, body)


def resolve_escalation(engine: Engine, clock: Clock, *, user, escalation_id: str, resolution_code: str,
                       note: str | None, idempotency_key: str) -> CommandResult:
    """-> RESOLVED with a resolution code (+ optional note kept in the audit log). Meters OPS_MINUTES = time open."""
    code = (resolution_code or "").strip()
    if not code or len(code) > 64 or not all(c.isalnum() or c in "_-." for c in code):
        raise InputError("resolution_code must be a short code (letters, digits, _ - .)")

    def body(conn: Connection) -> CommandResult:
        row = conn.execute(text("SELECT escalation_id, shipment_id, status, opened_at, assigned_to FROM escalations "
                                "WHERE escalation_id = :e FOR UPDATE"), {"e": escalation_id}).mappings().first()
        if row is None:
            raise _Refuse(CommandResult(NOT_FOUND, escalation_id, reasons=("ESCALATION_NOT_FOUND",)))
        if row["status"] == "RESOLVED":
            raise _Refuse(CommandResult(INVALID_STATE, escalation_id, row["shipment_id"], ("ALREADY_RESOLVED",)))
        me = str(user.user_id)
        now = clock.now()
        conn.execute(text("UPDATE escalations SET status = 'RESOLVED', resolved_at = :now, resolution = :r, "
                          "assigned_to = COALESCE(assigned_to, :u) WHERE escalation_id = :e"),
                     {"now": now, "r": code, "u": me, "e": escalation_id})
        write_audit(conn, clock, action="ESCALATION_RESOLVED", entity_type="escalation", entity_id=escalation_id,
                    shipment_id=row["shipment_id"], actor_type="OPS", actor_ref=me,
                    reason=(note or "").strip()[:500] or None, before={"status": row["status"]},
                    after={"status": "RESOLVED", "resolution": code})
        meter_ops_minutes(conn, clock, shipment_id=row["shipment_id"], opened_at=row["opened_at"], queue="escalation")
        return CommandResult(OK, escalation_id, row["shipment_id"], detail={
            "status": "RESOLVED", "resolution": code, "open_minutes": minutes_between(row["opened_at"], now)})

    with start_span("ops.escalation.resolve", escalation_id=escalation_id, role=user.role):
        return _run(engine, clock, user, "ops.resolve_escalation", idempotency_key,
                    {"e": escalation_id, "code": code, "note": note}, body)


# ------------------------------------------------------------------------------------------------ pickups / imports / slots

def mark_pickup(engine: Engine, clock: Clock, *, user, shipment_id: str, departure_ts: datetime,
                reported_order_reference: str | None, idempotency_key: str) -> CommandResult:
    """Manual pickup mark (B2 `record_pickup`, source OPS_MANUAL)."""
    def body(conn: Connection) -> CommandResult:
        try:
            res = record_pickup(conn, clock, shipment_id=shipment_id, source="OPS_MANUAL", departure_ts=departure_ts,
                                reported_order_reference=reported_order_reference, recorded_by=str(user.user_id),
                                idempotency_key=f"b7:{idempotency_key}")
        except LookupError:
            raise _Refuse(CommandResult(NOT_FOUND, shipment_id=shipment_id, reasons=("SHIPMENT_NOT_FOUND",)))
        return CommandResult(OK, str(res.event_id), shipment_id, detail={
            "pickup_outcome": res.outcome, "escalation_id": res.escalation_id})

    with start_span("ops.mark_pickup", shipment_id=shipment_id, role=user.role):
        return _run(engine, clock, user, "ops.mark_pickup", idempotency_key,
                    {"s": shipment_id, "ts": departure_ts, "ref": reported_order_reference}, body)


def generate_facility_slots(engine: Engine, clock: Clock, settings: Settings, *, user, facility_id: str,
                            from_date: date, days: int) -> CommandResult:
    if not 1 <= days <= 31:
        raise InputError("days must be between 1 and 31")
    with start_span("ops.generate_slots", facility_id=facility_id, role=user.role):
        with engine.begin() as conn:
            try:
                counts = generate_slots(conn, clock, facility_id, from_date, days, settings)
            except LookupError:
                return CommandResult(NOT_FOUND, facility_id, reasons=("FACILITY_NOT_FOUND",))
            write_audit(conn, clock, action="SLOTS_GENERATED", entity_type="facility", entity_id=facility_id,
                        shipment_id=None, actor_type="OPS", actor_ref=str(user.user_id),
                        after={"from_date": from_date.isoformat(), "days": days, **counts})
        return CommandResult(OK, facility_id, detail=counts)


# ------------------------------------------------------------------------------------------------ takeover (B10)

def _thread_row(conn: Connection, thread_id: str):
    return conn.execute(text("SELECT t.thread_id, t.shipment_id, coalesce(c.takeover, false) AS takeover, c.taken_by "
                             "FROM chat_threads t LEFT JOIN thread_controls c ON c.thread_id = t.thread_id "
                             "WHERE t.thread_id = :t FOR UPDATE OF t"), {"t": thread_id}).mappings().first()


def take_over_thread(engine: Engine, clock: Clock, *, user, thread_id: str, idempotency_key: str) -> CommandResult:
    """Takeover on: from now the graph forwards the driver messages to ops without calling the LLM (B9). Taking
    over a thread another user holds is refused (ALREADY_TAKEN); taking your own again is a no-op success."""
    def body(conn: Connection) -> CommandResult:
        row = _thread_row(conn, thread_id)
        if row is None:
            raise _Refuse(CommandResult(NOT_FOUND, thread_id, reasons=("THREAD_NOT_FOUND",)))
        me = str(user.user_id)
        if row["takeover"] and row["taken_by"] != me:
            raise _Refuse(CommandResult(ALREADY_TAKEN, thread_id, row["shipment_id"], ("ASSIGNED_TO_OTHER",),
                                        {"taken_by": row["taken_by"]}))
        if not row["takeover"]:
            conn.execute(text(
                "INSERT INTO thread_controls (thread_id, takeover, taken_by, taken_at, released_at) "
                "VALUES (:t, true, :u, :now, NULL) ON CONFLICT (thread_id) DO UPDATE SET takeover = true, "
                "taken_by = :u, taken_at = :now, released_at = NULL"), {"t": thread_id, "u": me, "now": clock.now()})
            write_audit(conn, clock, action="THREAD_TAKEN_OVER", entity_type="chat_thread", entity_id=thread_id,
                        shipment_id=row["shipment_id"], actor_type="OPS", actor_ref=me,
                        before={"takeover": False}, after={"takeover": True})
        return CommandResult(OK, thread_id, row["shipment_id"], detail={"takeover": True, "taken_by": me})

    with start_span("ops.thread.takeover", thread_id=thread_id, role=user.role):
        return _run(engine, clock, user, "ops.take_over_thread", idempotency_key, {"t": thread_id}, body)


def release_thread(engine: Engine, clock: Clock, *, user, thread_id: str, idempotency_key: str) -> CommandResult:
    """Takeover off: the bot answers again. Any ops user may release (a person who went off shift must not lock a
    thread forever)."""
    def body(conn: Connection) -> CommandResult:
        row = _thread_row(conn, thread_id)
        if row is None:
            raise _Refuse(CommandResult(NOT_FOUND, thread_id, reasons=("THREAD_NOT_FOUND",)))
        if row["takeover"]:
            conn.execute(text("UPDATE thread_controls SET takeover = false, released_at = :now WHERE thread_id = :t"),
                         {"t": thread_id, "now": clock.now()})
            write_audit(conn, clock, action="THREAD_RELEASED", entity_type="chat_thread", entity_id=thread_id,
                        shipment_id=row["shipment_id"], actor_type="OPS", actor_ref=str(user.user_id),
                        before={"takeover": True}, after={"takeover": False})
        return CommandResult(OK, thread_id, row["shipment_id"], detail={"takeover": False})

    with start_span("ops.thread.release", thread_id=thread_id, role=user.role):
        return _run(engine, clock, user, "ops.release_thread", idempotency_key, {"t": thread_id}, body)


def ops_send_message(engine: Engine, clock: Clock, settings: Settings, *, user, thread_id: str, message: str,
                     idempotency_key: str) -> CommandResult:
    """An ops reply in a taken-over thread: a chat message from OPERATIONS that the driver sees. The text is kept in
    chat_messages only (not in the audit log, usage events or spans)."""
    clean = (message or "").strip()
    if not clean or len(clean) > settings.ops_message_max_chars:
        raise InputError(f"the message must be 1 to {settings.ops_message_max_chars} characters")

    def body(conn: Connection) -> CommandResult:
        import uuid
        row = _thread_row(conn, thread_id)
        if row is None:
            raise _Refuse(CommandResult(NOT_FOUND, thread_id, reasons=("THREAD_NOT_FOUND",)))
        if not row["takeover"]:
            raise _Refuse(CommandResult(INVALID_STATE, thread_id, row["shipment_id"], ("TAKEOVER_NOT_ACTIVE",)))
        mid = f"MSG-O-{uuid.uuid4().hex}"
        conn.execute(text(
            "INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, sender_reference, message_text, "
            "message_ts, external_message_id) VALUES (:m, :t, 'OPERATIONS', :u, :txt, :now, :e)"),
            {"m": mid, "t": thread_id, "u": str(user.user_id), "txt": clean, "now": clock.now(),
             "e": f"ops-reply:{idempotency_key}"[:128]})
        write_audit(conn, clock, action="OPS_MESSAGE_SENT", entity_type="chat_thread", entity_id=thread_id,
                    shipment_id=row["shipment_id"], actor_type="OPS", actor_ref=str(user.user_id),
                    after={"chat_message_id": mid})
        return CommandResult(OK, mid, row["shipment_id"], detail={"thread_id": thread_id})

    with start_span("ops.thread.message", thread_id=thread_id, role=user.role):
        return _run(engine, clock, user, "ops.send_message", idempotency_key, {"t": thread_id, "m": clean}, body)


def generate_tracking_id(engine: Engine, clock: Clock, settings: Settings, *, user, shipment_id: str,
                         idempotency_key: str) -> CommandResult:
    """Issue the customer's tracking id: exactly one per shipment, ever. Refuses with ALREADY_ISSUED when any id exists.
    The plain id is in `detail["tracking_id"]` of the FIRST result only (ops read it later through `tracking.current`);
    a replay of the same key returns OK with `already_issued` and no id. The audit row never holds the id."""
    from setuhaul.portal import tracking

    def body(conn: Connection) -> CommandResult:
        try:
            new_id = tracking.issue(conn, shipment_id, str(user.user_id), clock, settings)
        except LookupError:
            raise _Refuse(CommandResult(NOT_FOUND, shipment_id, shipment_id, ("SHIPMENT_NOT_FOUND",)))
        except ValueError as exc:
            raise _Refuse(CommandResult(ALREADY_ISSUED, shipment_id, shipment_id, (str(exc),)))
        write_audit(conn, clock, action="TRACKING_ID_GENERATED",
                    entity_type="shipment", entity_id=shipment_id, shipment_id=shipment_id, actor_type="OPS",
                    actor_ref=str(user.user_id))
        return CommandResult(OK, shipment_id, shipment_id, detail={"tracking_id": new_id})

    def stored(result: CommandResult) -> dict[str, Any]:  # the plain id never reaches idempotency_keys
        return replace(result, detail={"already_issued": True}).to_dict()

    with start_span("ops.tracking_id", shipment_id=shipment_id, role=user.role):
        return idempotency.run_idempotent(
            engine, clock, op="ops.generate_tracking_id", key=idempotency_key, actor=f"{user.role}:{user.user_id}",
            request={"s": shipment_id}, body=body, to_dict=stored, from_dict=CommandResult.from_dict,
            store=lambda r: r.outcome == OK, refusal_types=(_Refuse,), on_refusal=lambda e: e.result,
            reused=lambda: CommandResult(IDEMPOTENCY_KEY_REUSED), mark_replay=lambda r: replace(r, replayed=True))


def generate_handover_code(engine: Engine, clock: Clock, settings: Settings, *, user, shipment_id: str,
                           idempotency_key: str, regenerate_reason: str | None = None) -> CommandResult:
    """New handover code for a shipment. Without `regenerate_reason` it refuses (ALREADY_ACTIVE) while an active code
    exists; with one it revokes the old code and the shipment's open driver sessions and issues a new one (audited with
    the reason). The plain code is in `detail["code"]` of the FIRST result only (ops can read the current one later
    through `handover.current`); a replay of the same key returns OK with `already_issued` and no code. The audit row
    never holds the code."""
    from setuhaul.auth import handover
    regen = regenerate_reason is not None

    def body(conn: Connection) -> CommandResult:
        try:
            code = handover.generate_code(conn, clock, settings, shipment_id=shipment_id, issued_by=str(user.user_id),
                                          replace=regen)
        except LookupError:
            raise _Refuse(CommandResult(NOT_FOUND, shipment_id, shipment_id, ("SHIPMENT_NOT_FOUND",)))
        except ValueError as exc:
            if str(exc) == "ALREADY_ACTIVE":
                raise _Refuse(CommandResult(ALREADY_ACTIVE, shipment_id, shipment_id, ("ALREADY_ACTIVE", "USE_REGENERATE")))
            raise _Refuse(CommandResult(INVALID_STATE, shipment_id, shipment_id, (str(exc),)))
        write_audit(conn, clock, action="HANDOVER_CODE_REGENERATED" if regen else "HANDOVER_CODE_GENERATED",
                    entity_type="shipment", entity_id=shipment_id, shipment_id=shipment_id, actor_type="OPS",
                    actor_ref=str(user.user_id), reason=regenerate_reason)
        return CommandResult(OK, shipment_id, shipment_id, detail={"code": code})

    def stored(result: CommandResult) -> dict[str, Any]:  # the plain code never reaches idempotency_keys
        return replace(result, detail={"already_issued": True}).to_dict()

    with start_span("ops.handover_code", shipment_id=shipment_id, role=user.role):
        return idempotency.run_idempotent(
            engine, clock, op="ops.generate_handover_code", key=idempotency_key, actor=f"{user.role}:{user.user_id}",
            request={"s": shipment_id, "r": regenerate_reason}, body=body, to_dict=stored, from_dict=CommandResult.from_dict,
            store=lambda r: r.outcome == OK, refusal_types=(_Refuse,), on_refusal=lambda e: e.result,
            reused=lambda: CommandResult(IDEMPOTENCY_KEY_REUSED), mark_replay=lambda r: replace(r, replayed=True))


def view_secret(engine: Engine, clock: Clock, settings: Settings, *, user, shipment_id: str, kind: str) -> dict | None:
    """Ops reads the current handover code ("handover") or tracking id ("tracking"). Audited (who looked, never the
    value). Returns {value, generated_by, generated_at} or None when there is no active one; LookupError for an unknown
    shipment."""
    from setuhaul.auth import handover
    from setuhaul.portal import tracking
    with engine.begin() as conn:
        if conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s"), {"s": shipment_id}).first() is None:
            raise LookupError("SHIPMENT_NOT_FOUND")
        cur = (handover.current(conn, settings, shipment_id) if kind == "handover"
               else tracking.current(conn, shipment_id, settings))
        if cur is None:
            return None
        write_audit(conn, clock, action="HANDOVER_CODE_VIEWED" if kind == "handover" else "TRACKING_ID_VIEWED",
                    entity_type="shipment", entity_id=shipment_id, shipment_id=shipment_id, actor_type="OPS",
                    actor_ref=str(user.user_id))
    return {"value": cur.get("code") if kind == "handover" else cur.get("tracking_id"),
            "generated_by": cur["generated_by"], "generated_at": cur["generated_at"]}


# ------------------------------------------------------------------------------------------------ delete shipment (OPS_LEAD)

def delete_shipment(engine: Engine, clock: Clock, *, user, shipment_id: str, reason: str,
                    idempotency_key: str) -> CommandResult:
    """Hard delete of one shipment and all its rows (see `ops.shipment_delete`). OPS / OPS_LEAD is enforced by the route.
    Works at any stage (also truck at the gate / in dock / unloading). Idempotent per key."""
    from setuhaul.ops import shipment_delete as sd

    def body(conn: Connection) -> CommandResult:
        try:
            counts = sd.delete_shipment_in_tx(conn, clock, shipment_id=shipment_id, actor_ref=str(user.user_id),
                                              reason=reason, actor_role=user.role)
        except sd.NotFound:
            raise _Refuse(CommandResult(NOT_FOUND, shipment_id, shipment_id, ("SHIPMENT_NOT_FOUND",)))
        return CommandResult(OK, shipment_id, shipment_id, detail={"deleted_rows": counts})

    with start_span("ops.delete_shipment", shipment_id=shipment_id, role=user.role):
        return _run(engine, clock, user, "ops.delete_shipment", idempotency_key,
                    {"s": shipment_id, "reason": reason}, body)
