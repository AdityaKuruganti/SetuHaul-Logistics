"""Escalation helper shared by later blocks. Runs in the caller's transaction.

Idempotent on dedupe_key: an OPEN / IN_PROGRESS escalation with that key is returned as is. If the
only holder of the key is RESOLVED, its key is renamed ('<key>#resolved:<id>') and a fresh escalation
is raised, because the problem has come back after ops closed it.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import Connection, text

from setuhaul.clock import Clock
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.tracing import start_span


class HandoffRecord(BaseModel):
    """What ops sees when a case is handed over. Structured facts only; never free text from drivers."""

    trigger_code: str
    summary_code: str
    facts: dict[str, Any] = Field(default_factory=dict)
    options_tried: list[Any] = Field(default_factory=list)
    created_at: datetime


def raise_escalation(
    conn: Connection, clock: Clock, *, trigger_code: str, trigger_detail: str | None,
    shipment_id: str | None, handoff: dict, dedupe_key: str, driver_id: str | None = None,
    thread_id: str | None = None,
) -> str:
    with start_span("escalation.raise", shipment_id=shipment_id, trigger_code=trigger_code):
        record = HandoffRecord(
            trigger_code=trigger_code, created_at=clock.now(),
            **{k: v for k, v in handoff.items() if k in ("summary_code", "facts", "options_tried")},
        )
        existing = conn.execute(
            text("SELECT escalation_id, status FROM escalations WHERE dedupe_key = :k FOR UPDATE"),
            {"k": dedupe_key},
        ).first()
        if existing is not None:
            if existing.status != "RESOLVED":
                return existing.escalation_id
            conn.execute(
                text("UPDATE escalations SET dedupe_key = :new WHERE escalation_id = :id"),
                {"new": f"{dedupe_key}#resolved:{existing.escalation_id}", "id": existing.escalation_id},
            )
        # escalations.shipment_id is an FK: a rejected row's shipment may not exist; keep the id in facts.
        fk_shipment = None
        if shipment_id is not None:
            fk_shipment = conn.execute(
                text("SELECT shipment_id FROM shipments WHERE shipment_id = :s"), {"s": shipment_id}
            ).scalar_one_or_none()
        row = conn.execute(
            text(
                """
                INSERT INTO escalations (shipment_id, thread_id, driver_id, trigger_code, trigger_detail,
                                         handoff, status, opened_at, dedupe_key)
                VALUES (:shipment_id, :thread_id, :driver_id, :trigger_code, :detail,
                        CAST(:handoff AS jsonb), 'OPEN', :now, :dedupe_key)
                ON CONFLICT (dedupe_key) DO NOTHING
                RETURNING escalation_id
                """
            ),
            {"shipment_id": fk_shipment, "thread_id": thread_id, "driver_id": driver_id,
             "trigger_code": trigger_code, "detail": trigger_detail,
             "handoff": json.dumps(record.model_dump(mode="json")), "now": clock.now(),
             "dedupe_key": dedupe_key},
        ).first()
        if row is None:  # lost a race with a concurrent identical escalation
            return conn.execute(
                text("SELECT escalation_id FROM escalations WHERE dedupe_key = :k"), {"k": dedupe_key}
            ).scalar_one()
        escalation_id = row.escalation_id
        write_audit(conn, clock, action="ESCALATION_RAISED", entity_type="escalation",
                    entity_id=escalation_id, shipment_id=shipment_id,
                    after={"trigger_code": trigger_code, "summary_code": record.summary_code})
        write_outbox(conn, clock, event_type="ESCALATION_RAISED", aggregate_type="escalation",
                     aggregate_id=escalation_id, shipment_id=shipment_id,
                     payload={"trigger_code": trigger_code, "summary_code": record.summary_code},
                     dedupe_key=f"ESCALATION_RAISED:{escalation_id}")
        return escalation_id
