"""Official facility stage times (READ ONLY). The sweeper never writes a stage.

Official time of a step = the latest `facility_events` row of that step that was not undone, with
`facility_checkins` as the fallback for seeded rows. Driver reports (`driver_facility_reports`) are separate
evidence and never count here.
"""
from __future__ import annotations

from typing import Any, Sequence

from sqlalchemy import Connection, text

STEPS = {"gate_in": "GATE_IN", "dock_in": "DOCK_IN", "unload_start": "UNLOAD_START", "unload_end": "UNLOAD_END",
         "gate_out": "GATE_OUT"}
_CHECKIN_COL = {"gate_in": "gate_in_ts", "dock_in": "dock_in_ts", "unload_start": "unload_start_ts",
                "unload_end": "unload_end_ts", "gate_out": "gate_out_ts"}


def _sql() -> str:
    cols = ",\n".join(
        f"COALESCE((SELECT fe.event_ts FROM fe WHERE fe.shipment_id = s.shipment_id AND fe.event_type = '{ev}'), "
        f"fc.{_CHECKIN_COL[k]}) AS {k}" for k, ev in STEPS.items())
    return f"""
WITH fe AS (
    SELECT DISTINCT ON (shipment_id, event_type) shipment_id, event_type, event_ts, dock_id
    FROM facility_events WHERE undone_at IS NULL AND shipment_id IS NOT NULL
      AND NOT is_unbooked
      AND (CAST(:ids AS text[]) IS NULL OR shipment_id = ANY(CAST(:ids AS text[])))
    ORDER BY shipment_id, event_type, event_ts DESC, id DESC)
SELECT s.shipment_id, s.destination_facility_id AS facility_id, s.expected_unload_min, s.current_status,
       COALESCE((SELECT fe.dock_id FROM fe WHERE fe.shipment_id = s.shipment_id AND fe.event_type = 'DOCK_IN'),
                fc.actual_dock_id) AS dock_id,
       {cols}
FROM shipments s LEFT JOIN facility_checkins fc ON fc.shipment_id = s.shipment_id
WHERE (CAST(:ids AS text[]) IS NULL OR s.shipment_id = ANY(CAST(:ids AS text[])))"""


_SQL = _sql()

# SQL fragment: the claim `c` has no official gate-in (no live, booked GATE_IN event; no checkin fallback either).
NO_GATE_IN_SQL = """NOT EXISTS (SELECT 1 FROM facility_events fe WHERE fe.shipment_id = c.shipment_id
        AND fe.event_type = 'GATE_IN' AND fe.undone_at IS NULL AND NOT fe.is_unbooked)
    AND NOT EXISTS (SELECT 1 FROM facility_checkins fc WHERE fc.shipment_id = c.shipment_id
        AND fc.gate_in_ts IS NOT NULL)"""


def stage_times(conn: Connection, shipment_ids: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
    """shipment_id -> {gate_in, dock_in, unload_start, unload_end, gate_out, dock_id, facility_id,
    expected_unload_min, current_status}. Steps are None when not recorded."""
    rows = conn.execute(text(_SQL), {"ids": list(shipment_ids) if shipment_ids is not None else None}).mappings().all()
    return {r["shipment_id"]: dict(r) for r in rows}
