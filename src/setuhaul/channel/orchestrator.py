"""Thread resolution: driver (+ verified shipment) -> the open thread; a new one when there is none.

The shipment comes from the verified handover-code session (passed in by the route), never from message text or the
LLM. Without one (a channel that has no session) the thread is bound to the driver's only open load; with several open
loads `shipment_id` stays NULL so the graph asks "which load?".
"""
from __future__ import annotations

import uuid

from sqlalchemy import Engine, text

from setuhaul import db
from setuhaul.clock import Clock

CLOSED_STATUSES = ("RESOLVED", "CLOSED")


def resolve_thread(engine: Engine, clock: Clock, *, driver_id: str, shipment_id: str | None = None) -> str:
    """-> thread_id. Raises PermissionError when the shipment is not the driver's."""
    with db.transaction(engine) as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"thread-resolve:{driver_id}"})
        if shipment_id is not None:
            owner = conn.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = :s"),
                                 {"s": shipment_id}).scalar_one_or_none()
            if owner != driver_id:
                raise PermissionError("shipment belongs to another driver")
            bind = shipment_id
        else:
            open_ids = conn.execute(text(
                "SELECT shipment_id FROM shipments WHERE driver_id = :d AND current_status NOT IN ('COMPLETED','CANCELLED') "
                "ORDER BY shipment_id"), {"d": driver_id}).scalars().all()
            bind = open_ids[0] if len(open_ids) == 1 else None
        found = conn.execute(text(
            "SELECT thread_id FROM chat_threads WHERE driver_id = :d AND thread_status <> ALL(:closed) "
            "AND shipment_id IS NOT DISTINCT FROM :s ORDER BY opened_at DESC, thread_id DESC LIMIT 1"),
            {"d": driver_id, "s": bind, "closed": list(CLOSED_STATUSES)}).scalar_one_or_none()
        if found:
            return found
        # Ops closed a thread while takeover was on: the next thread of this load keeps the takeover, so the bot does
        # not resume silently.
        prior = conn.execute(text(
            "SELECT c.takeover, c.taken_by FROM chat_threads t LEFT JOIN thread_controls c ON c.thread_id = t.thread_id "
            "WHERE t.driver_id = :d AND t.shipment_id IS NOT DISTINCT FROM :s "
            "ORDER BY t.opened_at DESC, t.thread_id DESC LIMIT 1"), {"d": driver_id, "s": bind}).mappings().first()
        thread_id = f"THR-{uuid.uuid4().hex[:16]}"
        conn.execute(text("INSERT INTO chat_threads (thread_id, driver_id, shipment_id, opened_at, thread_status, "
                          "thread_intent) VALUES (:t, :d, :s, :now, 'OPEN', 'UNKNOWN')"),
                     {"t": thread_id, "d": driver_id, "s": bind, "now": clock.now()})
        if prior is not None and prior["takeover"]:
            conn.execute(text("INSERT INTO thread_controls (thread_id, takeover, taken_by, taken_at) "
                              "VALUES (:t, true, :u, :now)"), {"t": thread_id, "u": prior["taken_by"], "now": clock.now()})
        return thread_id
