"""audit_log and outbox writers. Both run in the caller's transaction (never commit here).

Payloads are structured codes and ids only: no message text, no personal data.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from sqlalchemy import Connection, text

from setuhaul.clock import Clock


# Outbox event types that are internal bookkeeping: never enqueued, so never fanned out to drivers or customers. BOOKING_RELEASED_FOR_MOVE is the old run of a booking moved by a priority reschedule; the driver is
# told through BOOKING_MOVED instead (which never names the other load).
INTERNAL_EVENTS = frozenset({"BOOKING_RELEASED_FOR_MOVE"})


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, default=str, sort_keys=True)


def write_audit(
    conn: Connection, clock: Clock, *, action: str, entity_type: str, entity_id: str,
    shipment_id: str | None, actor_type: str = "SYSTEM", actor_ref: str | None = None,
    reason: str | None = None, before: Mapping[str, Any] | None = None,
    after: Mapping[str, Any] | None = None,
) -> int:
    return conn.execute(
        text(
            """
            INSERT INTO audit_log (occurred_at, actor_type, actor_ref, action, entity_type, entity_id,
                                   shipment_id, reason, before, after)
            VALUES (:at, :actor_type, :actor_ref, :action, :entity_type, :entity_id, :shipment_id,
                    :reason, CAST(:before AS jsonb), CAST(:after AS jsonb))
            RETURNING id
            """
        ),
        {"at": clock.now(), "actor_type": actor_type, "actor_ref": actor_ref, "action": action,
         "entity_type": entity_type, "entity_id": entity_id, "shipment_id": shipment_id,
         "reason": reason, "before": _json(before), "after": _json(after)},
    ).scalar_one()


def write_outbox(
    conn: Connection, clock: Clock, *, event_type: str, aggregate_type: str, aggregate_id: str,
    shipment_id: str | None, payload: Mapping[str, Any], dedupe_key: str | None = None,
) -> int | None:
    """Insert an outbox row; returns None when dedupe_key already exists (event already queued).

    Only events that are actually sent are queued (Q12): an event type the routing table does not list, and every
    INTERNAL_EVENTS type, creates no row and returns None (the audit_log already records what happened)."""
    from setuhaul.notify.routing import ROUTED_EVENTS

    if event_type in INTERNAL_EVENTS or event_type not in ROUTED_EVENTS:
        return None
    now = clock.now()
    return conn.execute(
        text(
            """
            INSERT INTO outbox (event_type, aggregate_type, aggregate_id, shipment_id, payload,
                                created_at, available_at, dedupe_key)
            VALUES (:event_type, :aggregate_type, :aggregate_id, :shipment_id, CAST(:payload AS jsonb),
                    :now, :now, :dedupe_key)
            ON CONFLICT (dedupe_key) DO NOTHING
            RETURNING id
            """
        ),
        {"event_type": event_type, "aggregate_type": aggregate_type, "aggregate_id": aggregate_id,
         "shipment_id": shipment_id, "payload": _json(dict(payload)), "now": now, "dedupe_key": dedupe_key},
    ).scalar_one_or_none()
