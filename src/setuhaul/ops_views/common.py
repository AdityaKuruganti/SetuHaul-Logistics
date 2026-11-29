"""Shared helpers for the ops read models. Read-only: nothing here writes or locks."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Sequence

from sqlalchemy import Connection, text

from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.facts import EtaUpdateFacts, ShipmentFacts, load_facts

TERMINAL_STATUSES = ("COMPLETED", "CANCELLED")


def rows(conn: Connection, sql: str, **params) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]


def eta_view(conn: Connection, shipment_id: str, now: datetime, settings: Settings) -> dict[str, Any] | None:
    """Latest ETA (B3) with its source and confidence, or None when the shipment cannot be loaded."""
    try:
        bundle = load_facts(conn, shipment_id)
    except LookupError:
        return None
    e = estimate_eta(bundle.shipment, bundle.eta_updates, now, settings)
    return {"point": e.point, "earliest": e.earliest, "latest": e.latest, "confidence": e.confidence,
            "source": e.source}


def batch_eta(conn: Connection, shipment_ids: Sequence[str], now: datetime, settings: Settings) -> dict[str, dict[str, Any]]:
    """`eta_view` for many shipments in TWO queries (shipments + eta_updates), so a screen's query count does not grow
    with its row count. Same inputs and the same pure `estimate_eta` as the single-shipment path."""
    ids = list(shipment_ids)
    if not ids:
        return {}
    ships = {r["shipment_id"]: ShipmentFacts(**r) for r in rows(conn, """
        SELECT shipment_id, destination_facility_id, carrier_id, driver_id, vehicle_id, load_weight_kg,
               required_dock_type, temperature_control_required, expected_unload_min, priority_code,
               planned_departure_ts, actual_departure_ts, original_eta_ts, latest_eta_ts, current_status
        FROM shipments WHERE shipment_id = ANY(:ids)""", ids=ids)}
    updates: dict[str, list[EtaUpdateFacts]] = {}
    for r in rows(conn, """SELECT eta_update_id, shipment_id, source_type, declared_eta_ts, confidence_code, created_at
                           FROM eta_updates WHERE shipment_id = ANY(:ids) ORDER BY created_at, eta_update_id""", ids=ids):
        updates.setdefault(r["shipment_id"], []).append(EtaUpdateFacts(**r))
    out = {}
    for sid, ship in ships.items():
        e = estimate_eta(ship, tuple(updates.get(sid, ())), now, settings)
        out[sid] = {"point": e.point, "earliest": e.earliest, "latest": e.latest, "confidence": e.confidence,
                    "source": e.source}
    return out


def chains(conn: Connection, shipment_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    """shipment_id -> live (not undone, booked) facility events in recording order, YARD_QUEUE excluded."""
    if not shipment_ids:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows(conn, """SELECT id, shipment_id, facility_id, event_type, dock_id, event_ts, recorded_at, source,
                                  recorded_by, is_late_entry, late_reason, details
                           FROM facility_events
                           WHERE shipment_id = ANY(:ids) AND undone_at IS NULL AND NOT is_unbooked
                             AND event_type <> 'YARD_QUEUE' ORDER BY id""", ids=list(shipment_ids)):
        out.setdefault(r["shipment_id"], []).append(r)
    return out


def driver_reports(conn: Connection, shipment_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    """Driver-reported facility times (kept beside the staff record, never moving a stage)."""
    if not shipment_ids:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows(conn, """SELECT shipment_id, report_type, reported_ts, received_at, reported_dock_code
                           FROM driver_facility_reports WHERE shipment_id = ANY(:ids) ORDER BY id""",
                  ids=list(shipment_ids)):
        out.setdefault(r["shipment_id"], []).append(r)
    return out


# driver report type -> the staff step it should match
REPORT_TO_STEP = {"GATE_IN": "GATE_IN", "DOCK_IN": "DOCK_IN", "DELIVERED": "UNLOAD_END"}


def times_side_by_side(chain: list[dict[str, Any]], reports: list[dict[str, Any]], gap_min: int) -> list[dict[str, Any]]:
    """One row per step that has a staff time and / or a driver-reported time, with the gap and a flag when the
    two differ by more than `gap_min`."""
    staff = {e["event_type"]: e for e in chain}
    driver: dict[str, dict[str, Any]] = {}
    for rep in reports:
        driver[REPORT_TO_STEP[rep["report_type"]]] = rep  # latest report per step wins
    out = []
    for step in ("GATE_IN", "SEND_TO_DOCK", "DOCK_IN", "UNLOAD_START", "UNLOAD_END", "GATE_OUT"):
        s, d = staff.get(step), driver.get(step)
        if s is None and d is None:
            continue
        gap = None
        if s is not None and d is not None:
            gap = round((d["reported_ts"] - s["event_ts"]).total_seconds() / 60, 1)
        out.append({
            "step": step,
            "staff_ts": s["event_ts"] if s else None, "staff_source": s["source"] if s else None,
            "staff_by": s["recorded_by"] if s else None, "is_late_entry": s["is_late_entry"] if s else False,
            "dock_id": s["dock_id"] if s else None,
            "driver_ts": d["reported_ts"] if d else None,
            "driver_dock_code": d["reported_dock_code"] if d else None,
            "gap_min": gap, "gap_flag": gap is not None and abs(gap) > gap_min,
        })
    return out


def open_alerts(conn: Connection, *, facility_id: str | None = None, shipment_ids: Sequence[str] | None = None,
                ) -> list[dict[str, Any]]:
    return rows(conn, """SELECT alert_id, alert_type, shipment_id, facility_id, dock_id, raised_at, details
                         FROM ops_alerts WHERE cleared_at IS NULL
                           AND (CAST(:f AS text) IS NULL OR facility_id = :f)
                           AND (CAST(:ids AS text[]) IS NULL OR shipment_id = ANY(CAST(:ids AS text[])))
                         ORDER BY raised_at, alert_id""",
                f=facility_id, ids=list(shipment_ids) if shipment_ids is not None else None)


def active_bookings(conn: Connection, *, facility_id: str | None = None, shipment_ids: Sequence[str] | None = None,
                    statuses: Sequence[str] = ("HELD", "REQUESTED", "CONFIRMED", "IN_PROGRESS")) -> list[dict[str, Any]]:
    """One row per booking (run): the primary claim row plus the run's slots, dock and window."""
    return rows(conn, """
        SELECT c.claim_id::text AS claim_id, c.booking_ref::text AS booking_ref, c.shipment_id, c.status,
               c.facility_id, s.dock_id, d.dock_code, c.slot_id AS start_slot_id, c.requested_at, c.created_at,
               c.expires_at, c.confirmed_at, c.appointment_id,
               g.slot_ids, g.slot_count, g.window_start, g.window_end
        FROM capacity_claims c
        JOIN appointment_slots s ON s.slot_id = c.slot_id
        JOIN docks d ON d.dock_id = s.dock_id
        JOIN LATERAL (SELECT array_agg(x.slot_id ORDER BY x.window_start) AS slot_ids, count(*) AS slot_count,
                             min(x.window_start) AS window_start, max(x.window_end) AS window_end
                      FROM capacity_claims x WHERE x.booking_ref = c.booking_ref) g ON true
        WHERE c.run_index = 0 AND c.status = ANY(:st)
          AND (CAST(:f AS text) IS NULL OR c.facility_id = :f)
          AND (CAST(:ids AS text[]) IS NULL OR c.shipment_id = ANY(CAST(:ids AS text[])))
        ORDER BY g.window_start, c.claim_id""",
                f=facility_id, st=list(statuses), ids=list(shipment_ids) if shipment_ids is not None else None)
