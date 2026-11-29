"""Pickup tracking. No GPS: a pickup comes from the carrier feed, the driver chat or ops.

Rules (B2 brief section 6):
* The shipment row is locked (SELECT ... FOR UPDATE), so two simultaneous reports cannot both be ACCEPTED
  (a partial unique index on pickup_events is the second line of defence).
* Same idempotency_key -> the original result, no new row.
* reported_order_reference differs from the shipment's (trimmed, case-insensitive) -> event stored as
  ORDER_MISMATCH + escalation E3; the shipment is not touched.
* First accepted event while PLANNED / ASSIGNED -> ACCEPTED: actual_departure_ts set, status IN_TRANSIT.
* Later event from a different source within settings.pickup_conflict_min of the accepted departure ->
  CORROBORATED. Further apart, or the same source with a different time -> CONFLICT + E3.
  Nothing is ever overwritten. A seeded shipment that already has actual_departure_ts but no event is
  compared against that timestamp (its source is unknown, so any source is treated as "different").
* The order checks are NOT a gate: the truck physically left, so the pickup is recorded even if the
  order is INVALID; the E1 escalation for that failure is (re-)raised under its usual dedupe key.
* Driver-chat ownership (does this driver own the shipment?) is B8's job; recorded_by is taken as given.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Connection, text

from setuhaul.clock import Clock
from setuhaul.config import get_settings
from setuhaul.escalations import raise_escalation
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.tracing import start_span

SOURCES = ("CARRIER_FEED", "DRIVER_CHAT", "OPS_MANUAL")
PICKUPABLE_STATUSES = ("PLANNED", "ASSIGNED")
MAX_REFERENCE_LEN = 64


@dataclass(frozen=True)
class PickupResult:
    event_id: int
    outcome: str  # ACCEPTED | CORROBORATED | CONFLICT | ORDER_MISMATCH
    escalation_id: str | None
    replayed: bool = False


def _norm(ref: str | None) -> str | None:
    return ref.strip().upper() if ref and ref.strip() else None


def record_pickup(
    conn: Connection, clock: Clock, *, shipment_id: str, source: str, departure_ts: datetime,
    reported_order_reference: str | None, recorded_by: str, idempotency_key: str,
    pickup_conflict_min: int | None = None,
) -> PickupResult:
    if source not in SOURCES:
        raise ValueError(f"unknown pickup source {source!r}")
    if departure_ts.tzinfo is None:
        raise ValueError("departure_ts must be timezone-aware")
    window = timedelta(minutes=pickup_conflict_min if pickup_conflict_min is not None
                       else get_settings().pickup_conflict_min)
    with start_span("pickups.record", shipment_id=shipment_id, source=source):
        ship = conn.execute(text("SELECT * FROM shipments WHERE shipment_id = :s FOR UPDATE"),
                            {"s": shipment_id}).mappings().first()
        if ship is None:
            raise LookupError(f"unknown shipment {shipment_id!r}")

        replay = conn.execute(
            text("SELECT id, shipment_id, outcome, conflict_escalation_id FROM pickup_events "
                 "WHERE idempotency_key = :k"), {"k": idempotency_key}).mappings().first()
        if replay is not None:
            if replay["shipment_id"] != shipment_id:
                raise ValueError("idempotency_key was used for a different shipment")
            return PickupResult(replay["id"], replay["outcome"], replay["conflict_escalation_id"], True)

        reported = _norm(reported_order_reference)
        # never store more than MAX_REFERENCE_LEN of what a driver typed (an over-long value cannot match anyway)
        stored_reference = reported_order_reference.strip()[:MAX_REFERENCE_LEN] if reported else None
        escalation_id: str | None = None
        accepted = conn.execute(
            text("SELECT source, departure_ts FROM pickup_events WHERE shipment_id = :s AND outcome = 'ACCEPTED'"),
            {"s": shipment_id}).mappings().first()
        # (source, departure) of the pickup already on record; seeded shipments have a time but no event.
        known = ((accepted["source"], accepted["departure_ts"]) if accepted
                 else (None, ship["actual_departure_ts"]) if ship["actual_departure_ts"] else None)

        if reported is not None and reported != _norm(ship["order_reference"]):
            outcome = "ORDER_MISMATCH"
            conflict = {"summary_code": "PICKUP_ORDER_MISMATCH", "reported_order_reference": reported[:64],
                        "assigned_order_reference": ship["order_reference"]}
            dedupe = f"E3:PICKUP:{shipment_id}:ORDER_MISMATCH:{reported[:64]}"
        elif known is None:
            if ship["current_status"] in PICKUPABLE_STATUSES:
                outcome, conflict, dedupe = "ACCEPTED", None, None
            else:
                outcome = "CONFLICT"
                conflict = {"summary_code": "PICKUP_STATUS_NOT_PICKUPABLE", "current_status": ship["current_status"]}
                dedupe = f"E3:PICKUP:{shipment_id}:STATUS_{ship['current_status']}"
        else:
            known_source, known_ts = known
            gap = abs(departure_ts - known_ts)
            same_source = known_source == source
            if (same_source and gap > timedelta(0)) or (not same_source and gap > window):
                outcome = "CONFLICT"
                conflict = {"summary_code": "PICKUP_SOURCES_DISAGREE", "recorded_source": known_source,
                            "recorded_departure_ts": known_ts.isoformat(), "reported_source": source,
                            "reported_departure_ts": departure_ts.isoformat(),
                            "gap_min": round(gap.total_seconds() / 60, 1)}
                dedupe = f"E3:PICKUP:{shipment_id}:CONFLICT:{source}"
            else:
                outcome, conflict, dedupe = "CORROBORATED", None, None

        if conflict is not None:
            escalation_id = raise_escalation(
                conn, clock, trigger_code="E3", trigger_detail=conflict["summary_code"], shipment_id=shipment_id,
                driver_id=ship["driver_id"], dedupe_key=dedupe,
                handoff={"summary_code": conflict["summary_code"],
                         "facts": {k: v for k, v in conflict.items() if k != "summary_code"} | {"source": source},
                         "options_tried": []},
            )

        event_id = conn.execute(
            text(
                """
                INSERT INTO pickup_events (shipment_id, source, reported_order_reference, departure_ts, recorded_by,
                                           recorded_at, idempotency_key, outcome, conflict_escalation_id)
                VALUES (:s, :source, :ref, :dep, :by, :now, :key, :outcome, :esc) RETURNING id
                """
            ),
            {"s": shipment_id, "source": source, "ref": stored_reference, "dep": departure_ts,
             "by": recorded_by, "now": clock.now(), "key": idempotency_key, "outcome": outcome,
             "esc": escalation_id},
        ).scalar_one()

        audit_after: dict[str, Any] = {"outcome": outcome, "source": source}
        if outcome == "ACCEPTED":
            conn.execute(
                text("UPDATE shipments SET actual_departure_ts = :dep, current_status = 'IN_TRANSIT', "
                     "updated_at = :now WHERE shipment_id = :s"),
                {"dep": departure_ts, "now": clock.now(), "s": shipment_id},
            )
            audit_after |= {"current_status": "IN_TRANSIT", "actual_departure_ts": departure_ts.isoformat()}
            write_outbox(conn, clock, event_type="PICKUP_RECORDED", aggregate_type="shipment",
                         aggregate_id=shipment_id, shipment_id=shipment_id,
                         payload={"source": source, "departure_ts": departure_ts.isoformat()},
                         dedupe_key=f"PICKUP_RECORDED:{event_id}")
        write_audit(
            conn, clock, action="PICKUP_RECORDED" if outcome == "ACCEPTED" else f"PICKUP_{outcome}",
            entity_type="pickup_event", entity_id=str(event_id), shipment_id=shipment_id,
            actor_type={"DRIVER_CHAT": "DRIVER", "OPS_MANUAL": "OPS"}.get(source, "SYSTEM"),
            actor_ref=recorded_by, before={"current_status": ship["current_status"]} if outcome == "ACCEPTED" else None,
            after=audit_after,
        )
        _raise_e1_if_order_invalid(conn, clock, shipment_id, ship)
        return PickupResult(event_id, outcome, escalation_id)


def _raise_e1_if_order_invalid(conn: Connection, clock: Clock, shipment_id: str, ship: Any) -> None:
    """Pickup is recorded even for an INVALID order; make sure ops has the usual E1 (same dedupe key)."""
    from setuhaul.orders.checks import e1_dedupe_key, e2_dedupe_key

    row = conn.execute(
        text("SELECT result, failures FROM order_checks WHERE shipment_id = :s AND is_current"),
        {"s": shipment_id}).mappings().first()
    if row is None or row["result"] != "INVALID":
        return
    codes = [f["code"] for f in row["failures"]]
    open_already = conn.execute(
        text("SELECT 1 FROM escalations WHERE dedupe_key IN (:a, :b) AND status <> 'RESOLVED'"),
        {"a": e1_dedupe_key(shipment_id, codes), "b": e2_dedupe_key(shipment_id, codes)}).first()
    if open_already:  # the check already raised E1 (or E2 for a booked, unfit truck)
        return
    raise_escalation(
        conn, clock, trigger_code="E1", trigger_detail="ORDER_CHECK_FAILED", shipment_id=shipment_id,
        driver_id=ship["driver_id"], dedupe_key=e1_dedupe_key(shipment_id, codes),
        handoff={"summary_code": "ORDER_CHECK_FAILED",
                 "facts": {"failures": row["failures"], "order_reference": ship["order_reference"],
                           "noted_at": "PICKUP"}, "options_tried": []},
    )
