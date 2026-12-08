"""Orders and pickups board (B7 read model): every order with its check result, driver and truck, planned vs actual
pickup and source, latest ETA and source, booking status, alerts and stage. Filters: facility, status, alert."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Connection

from setuhaul.config import Settings
from setuhaul.ops_views.common import (
    TERMINAL_STATUSES, active_bookings, batch_eta, open_alerts, rows,
)

VALID_NOT_BOOKED = "VALID_NOT_BOOKED"  # computed alert (not in ops_alerts)
NOT_BOOKED = "NOT_BOOKED"


SHOWN_STATUSES = ("CONFIRMED", "IN_PROGRESS")


def _booking_cell(b: dict[str, Any]) -> dict[str, Any]:
    """Dock and window only once ops has confirmed; a HELD / REQUESTED claim shows its status and nothing else."""
    cell: dict[str, Any] = {"claim_id": b["claim_id"], "status": b["status"], "facility_id": b["facility_id"]}
    if b["status"] in SHOWN_STATUSES:
        cell.update(dock_code=b["dock_code"], window_start=b["window_start"], window_end=b["window_end"],
                    slot_count=b["slot_count"], slot_ids=list(b["slot_ids"]))
    return cell


def orders_board(conn: Connection, now: datetime, settings: Settings, *, facility_id: str | None = None,
                 status: str | None = None, alert: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
    """`status` matches the shipment stage (current_status) or the booking status; `alert` matches an open
    ops_alerts type or the computed VALID_NOT_BOOKED; `facility_id` matches the destination or the booking."""
    ships = rows(conn, """
        SELECT s.shipment_id, s.order_reference, s.destination_facility_id, s.customer_name, s.current_status,
               s.priority_code, s.planned_departure_ts, s.actual_departure_ts, s.expected_unload_min,
               dr.driver_name, v.registration_number AS truck_registration,
               oc.result AS check_result, oc.failures AS check_failures, oc.priority_defaulted,
               pk.source AS pickup_source, pk.departure_ts AS pickup_ts
        FROM shipments s
        LEFT JOIN drivers dr ON dr.driver_id = s.driver_id
        LEFT JOIN vehicles v ON v.vehicle_id = s.vehicle_id
        LEFT JOIN order_checks oc ON oc.shipment_id = s.shipment_id AND oc.is_current
        LEFT JOIN LATERAL (SELECT source, departure_ts FROM pickup_events p WHERE p.shipment_id = s.shipment_id
                           AND p.outcome = 'ACCEPTED' ORDER BY id LIMIT 1) pk ON true
        ORDER BY s.planned_departure_ts, s.shipment_id""")
    ids = [s["shipment_id"] for s in ships]
    bookings: dict[str, dict[str, Any]] = {}
    for b in active_bookings(conn):
        bookings.setdefault(b["shipment_id"], b)
    last_ended: dict[str, str] = {}
    for r in rows(conn, """SELECT DISTINCT ON (shipment_id) shipment_id, status FROM capacity_claims
                           WHERE run_index = 0 AND status IN ('COMPLETED','CANCELLED','NO_SHOW','REJECTED')
                           ORDER BY shipment_id, updated_at DESC"""):
        last_ended[r["shipment_id"]] = r["status"]
    alerts: dict[str, list[dict[str, Any]]] = {}
    for a in open_alerts(conn):
        alerts.setdefault(a["shipment_id"], []).append(a)
    etas = batch_eta(conn, [s["shipment_id"] for s in ships if s["current_status"] not in TERMINAL_STATUSES], now,
                     settings)
    out = []
    for s in ships:
        sid = s["shipment_id"]
        b = bookings.get(sid)
        valid = s["check_result"] == "VALID"
        types = [a["alert_type"] for a in alerts.get(sid, [])]
        if valid and b is None and s["current_status"] not in TERMINAL_STATUSES:
            types.append(VALID_NOT_BOOKED)
        booking_status = b["status"] if b else (last_ended.get(sid) or NOT_BOOKED)
        fac = b["facility_id"] if b else s["destination_facility_id"]
        if facility_id and facility_id not in (fac, s["destination_facility_id"]):
            continue
        if status and status not in (s["current_status"], booking_status):
            continue
        if alert and alert not in types:
            continue
        failures = [f["code"] for f in (s["check_failures"] or [])]
        out.append({
            "shipment_id": sid, "order_reference": s["order_reference"], "customer_name": s["customer_name"],
            "facility_id": s["destination_facility_id"], "stage": s["current_status"],
            "priority_code": s["priority_code"],
            "check": {"result": s["check_result"], "reasons": failures, "priority_defaulted": bool(s["priority_defaulted"])},
            "driver_name": s["driver_name"], "truck_registration": s["truck_registration"],
            "pickup": {"planned_ts": s["planned_departure_ts"], "actual_ts": s["actual_departure_ts"],
                       "source": s["pickup_source"]},
            "eta": etas.get(sid),
            "booking": None if b is None else _booking_cell(b),
            "booking_status": booking_status,
            "alerts": types,
        })
        if len(out) >= limit:
            break
    return out
