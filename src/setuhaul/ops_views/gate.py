"""Gate and docks (B7 read model): Expected / In yard / At dock / Leaving columns and the closed-today count, an
alerts banner, and per card the single next valid step, staff times and driver-reported times side by side with a
gap flag. Read-only. Staff times come from `facility_events` (official record); driver reports never move a stage."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

from setuhaul.config import Settings
from setuhaul.facility import service as facility_service
from setuhaul.facility.service import NEXT_STEP
from setuhaul.ops_views.common import (
    batch_eta, chains, driver_reports, open_alerts, rows, times_side_by_side,
)
from setuhaul.ops_views.queues import age_min
from setuhaul.tracing import start_span

COLUMN_OF_LAST_STEP = {"GATE_IN": "in_yard", "SEND_TO_DOCK": "in_yard", "DOCK_IN": "at_dock",
                       "UNLOAD_START": "at_dock", "UNLOAD_END": "leaving"}


def _card(conn_row: dict[str, Any], chain: list[dict[str, Any]], reports: list[dict[str, Any]], now: datetime,
          settings: Settings) -> dict[str, Any]:
    last = chain[-1] if chain else None
    next_step = NEXT_STEP[last["event_type"] if last else None]
    steps = {e["event_type"]: e for e in chain}
    card = {
        "shipment_id": conn_row["shipment_id"], "order_reference": conn_row["order_reference"],
        "truck_registration": conn_row["truck_registration"], "driver_name": conn_row["driver_name"],
        "facility_id": conn_row["facility_id"], "booked_dock_id": conn_row["dock_id"],
        "booked_dock_code": conn_row["dock_code"], "window_start": conn_row["window_start"],
        "window_end": conn_row["window_end"], "claim_id": conn_row["claim_id"], "claim_status": conn_row["status"],
        "expected_unload_min": conn_row["expected_unload_min"],
        "next_step": next_step,
        "sent_dock_id": (steps.get("SEND_TO_DOCK") or {}).get("dock_id"),
        "actual_dock_id": (steps.get("DOCK_IN") or steps.get("SEND_TO_DOCK") or {}).get("dock_id"),
        "times": times_side_by_side(chain, reports, settings.driver_staff_gap_min),
        "driver_reports": reports,
        "undo_available": bool(last and now - last["recorded_at"] <= timedelta(minutes=settings.undo_window_min)),
        "last_step": last["event_type"] if last else None,
        "last_recorded_by": last["recorded_by"] if last else None,
        "history": [{"step": e["event_type"], "event_ts": e["event_ts"], "recorded_at": e["recorded_at"],
                     "source": e["source"], "recorded_by": e["recorded_by"], "is_late_entry": e["is_late_entry"],
                     "late_reason": e["late_reason"], "dock_id": e["dock_id"]} for e in chain],
    }
    card["gap_flag"] = any(t["gap_flag"] for t in card["times"])
    return card


def gate_and_docks(conn: Connection, facility_id: str, now: datetime, settings: Settings) -> dict[str, Any]:
    with start_span("ops_views.gate_and_docks", facility_id=facility_id):
        tz = rows(conn, "SELECT timezone FROM facilities WHERE facility_id = :f", f=facility_id)
        if not tz:
            raise LookupError(f"unknown facility {facility_id!r}")
        zone = ZoneInfo(tz[0]["timezone"])
        local_day = now.astimezone(zone).date()
        day_start = datetime.combine(local_day, datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
        day_end = day_start + timedelta(days=1)

        # every truck that has a live step here, or a confirmed / in-progress booking here
        base = rows(conn, """
            SELECT s.shipment_id, s.order_reference, s.expected_unload_min, v.registration_number AS truck_registration,
                   dr.driver_name, b.claim_id, b.status, b.facility_id, b.dock_id, b.dock_code, b.window_start, b.window_end
            FROM shipments s
            LEFT JOIN vehicles v ON v.vehicle_id = s.vehicle_id
            LEFT JOIN drivers dr ON dr.driver_id = s.driver_id
            LEFT JOIN LATERAL (
                SELECT c.claim_id::text AS claim_id, c.status, c.facility_id, sl.dock_id, d.dock_code, c.window_start,
                       (SELECT max(x.window_end) FROM capacity_claims x WHERE x.booking_ref = c.booking_ref) AS window_end
                FROM capacity_claims c JOIN appointment_slots sl ON sl.slot_id = c.slot_id
                JOIN docks d ON d.dock_id = sl.dock_id
                WHERE c.shipment_id = s.shipment_id AND c.run_index = 0
                  AND c.status IN ('CONFIRMED','IN_PROGRESS','COMPLETED') ORDER BY c.created_at DESC LIMIT 1) b ON true
            WHERE (b.facility_id = :f AND b.status IN ('CONFIRMED','IN_PROGRESS')
                   AND b.window_start < :horizon AND b.window_end > :day_start)
               OR EXISTS (SELECT 1 FROM facility_events e WHERE e.shipment_id = s.shipment_id AND e.facility_id = :f
                          AND e.undone_at IS NULL AND NOT e.is_unbooked AND e.event_ts >= :day_start
                          AND e.event_ts < :day_end)
            ORDER BY b.window_start, s.shipment_id""",
                    f=facility_id, horizon=now + timedelta(minutes=settings.expected_horizon_min),
                    day_start=day_start, day_end=day_end)
        ids = [b["shipment_id"] for b in base]
        ch, rep = chains(conn, ids), driver_reports(conn, ids)
        etas = batch_eta(conn, ids, now, settings)
        columns: dict[str, list[dict[str, Any]]] = {"expected": [], "in_yard": [], "at_dock": [], "leaving": []}
        closed_today = 0
        for b in base:
            chain = [e for e in ch.get(b["shipment_id"], []) if e["facility_id"] == facility_id]
            last = chain[-1]["event_type"] if chain else None
            if last == "GATE_OUT":
                if day_start <= chain[-1]["event_ts"] < day_end:
                    closed_today += 1
                continue
            card = _card(b, chain, rep.get(b["shipment_id"], []), now, settings)
            if last is None:
                if b["status"] != "CONFIRMED":
                    continue
                card["eta"] = etas.get(b["shipment_id"])
                card["arrive_by"] = b["window_start"] - timedelta(minutes=settings.arrive_by_buffer_min)
                card["minutes_to_window"] = round((b["window_start"] - now).total_seconds() / 60, 1)
                columns["expected"].append(card)
            else:
                col = COLUMN_OF_LAST_STEP[last]
                steps = {x["event_type"]: x for x in chain}
                if col == "in_yard":
                    card["wait_min"] = age_min(steps["GATE_IN"]["event_ts"], now)
                elif col == "at_dock":
                    began = (steps.get("UNLOAD_START") or steps["DOCK_IN"])["event_ts"]
                    card["unload_elapsed_min"] = age_min(began, now)
                    card["unload_expected_min"] = b["expected_unload_min"]
                    card["overrun"] = bool(b["expected_unload_min"]
                                           and card["unload_elapsed_min"] > b["expected_unload_min"])
                else:
                    card["since_min"] = age_min(steps["UNLOAD_END"]["event_ts"], now)
                columns[col].append(card)
        unexpected = rows(conn, """SELECT e.id AS event_id, e.shipment_id, e.event_ts, e.details FROM facility_events e
                                   WHERE e.facility_id = :f AND e.is_unbooked AND e.undone_at IS NULL
                                     AND e.event_ts >= :a AND e.event_ts < :b ORDER BY e.event_ts""",
                          f=facility_id, a=day_start, b=day_end)
        return {"facility_id": facility_id, "now": now, "local_day": local_day, **columns,
                "closed_today": closed_today, "unexpected_trucks": unexpected,
                "alerts": open_alerts(conn, facility_id=facility_id)}


def gate_card(conn: Connection, facility_id: str, shipment_id: str, now: datetime, settings: Settings
              ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """One truck's card plus the facility's active docks. A truck found by search that has no card yet gets an
    "uncarded" card whose next step is GATE_IN. None when the truck is not known at this facility. Read-only."""
    g = gate_and_docks(conn, facility_id, now, settings)
    docks = rows(conn, "SELECT dock_id, dock_code FROM docks WHERE facility_id = :f AND dock_status = 'ACTIVE' "
                       "ORDER BY dock_code", f=facility_id)
    card = next((c for col in ("expected", "in_yard", "at_dock", "leaving") for c in g[col]
                 if c["shipment_id"] == shipment_id), None)
    if card is None:
        found = next((r for r in facility_service.find_truck(conn, shipment_id, facility_id=facility_id)
                      if r["shipment_id"] == shipment_id), None)
        if found is None:
            return None
        card = {**found, "next_step": "GATE_IN", "times": [], "history": [], "undo_available": False,
                "booked_dock_code": None, "claim_status": None, "facility_id": facility_id,
                "truck_registration": found["registration_number"], "uncarded": True}
    return card, docks


def facility_panel(conn: Connection, shipment_id: str, now: datetime, settings: Settings) -> dict[str, Any] | None:
    """The shipment page's "Delivery and truck exit" panel: the truck's official steps, driver reports beside them and the
    next step, for ONE shipment wherever it is in its visit (also before gate-in and after gate-out, unlike the Gate
    screen). `next_step` is None when nothing can be recorded here (no booking and no gate-in, cancelled, finished).
    None when the shipment is unknown. Read-only."""
    ship = rows(conn, """
        SELECT s.shipment_id, s.order_reference, s.expected_unload_min, s.current_status, s.destination_facility_id,
               v.registration_number AS truck_registration, dr.driver_name FROM shipments s
        LEFT JOIN vehicles v ON v.vehicle_id = s.vehicle_id LEFT JOIN drivers dr ON dr.driver_id = s.driver_id
        WHERE s.shipment_id = :s""", s=shipment_id)
    if not ship:
        return None
    ship = ship[0]
    chain = chains(conn, [shipment_id]).get(shipment_id, [])
    claims = rows(conn, """
        SELECT c.claim_id::text AS claim_id, c.status, c.facility_id, sl.dock_id, d.dock_code, c.window_start,
               (SELECT max(x.window_end) FROM capacity_claims x WHERE x.booking_ref = c.booking_ref) AS window_end
        FROM capacity_claims c JOIN appointment_slots sl ON sl.slot_id = c.slot_id JOIN docks d ON d.dock_id = sl.dock_id
        WHERE c.shipment_id = :s AND c.run_index = 0 AND c.status IN ('CONFIRMED','IN_PROGRESS','COMPLETED')
        ORDER BY c.created_at DESC LIMIT 1""", s=shipment_id)
    claim = claims[0] if claims else {}
    facility_id = (chain[-1]["facility_id"] if chain else None) or claim.get("facility_id") \
        or ship["destination_facility_id"]
    row = {**ship, "facility_id": facility_id, "claim_id": claim.get("claim_id"), "status": claim.get("status"),
           "dock_id": claim.get("dock_id"), "dock_code": claim.get("dock_code"),
           "window_start": claim.get("window_start"), "window_end": claim.get("window_end")}
    card = _card(row, chain, driver_reports(conn, [shipment_id]).get(shipment_id, []), now, settings)
    blocked = None
    if ship["current_status"] == "CANCELLED":
        blocked = "SHIPMENT_CANCELLED"
    elif not chain and claim.get("status") not in ("CONFIRMED", "IN_PROGRESS"):
        blocked = "NO_BOOKING"
    if blocked:
        card["next_step"] = None
    docks = rows(conn, "SELECT dock_id, dock_code FROM docks WHERE facility_id = :f AND dock_status = 'ACTIVE' "
                       "ORDER BY dock_code", f=facility_id) if facility_id else []
    zone = rows(conn, "SELECT timezone FROM facilities WHERE facility_id = :f", f=facility_id) if facility_id else []
    return {"card": card, "docks": docks, "facility_id": facility_id,
            "timezone": zone[0]["timezone"] if zone else settings.default_timezone,
            "blocked_reason": blocked, "last_event_ts": chain[-1]["event_ts"] if chain else None}
