"""Dock timeline (B7 read model): per facility and local day, per dock: slots with claim state (free / held /
requested / confirmed / in progress / completed / blocked), one BAR per booking run spanning its slots, dock events, open
alerts (incl. BOOKING_UNFIT), the B6 facility schedule and priority-move proposals. Read-only."""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

from setuhaul.config import Settings
from setuhaul.ops_views.common import open_alerts, rows
from setuhaul.scheduling import facility_schedule, propose_priority_moves
from setuhaul.tracing import start_span

CLAIM_STATE = {"HELD": "held", "REQUESTED": "requested", "CONFIRMED": "confirmed", "IN_PROGRESS": "in_progress",
               "COMPLETED": "completed"}
PRIORITY_CODES = ("HIGH", "CRITICAL")


def to_plain(value: Any) -> Any:
    """dataclasses -> dicts (recursively), tuples -> lists; datetimes stay datetimes (the API encodes them)."""
    if is_dataclass(value) and not isinstance(value, type):
        return {k: to_plain(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {k: to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_plain(v) for v in value]
    return value


def day_bounds(conn: Connection, facility_id: str, day: date) -> tuple[datetime, datetime, str]:
    tz = conn.execute(text("SELECT timezone FROM facilities WHERE facility_id = :f"),
                      {"f": facility_id}).scalar_one_or_none()
    if tz is None:
        raise LookupError(f"unknown facility {facility_id!r}")
    zone = ZoneInfo(tz)
    start = datetime.combine(day, datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
    return start, end, tz


def dock_timeline(conn: Connection, facility_id: str, day: date, now: datetime, settings: Settings, *,
                  with_schedule: bool = True, with_proposals: bool = True) -> dict[str, Any]:
    with start_span("ops_views.dock_timeline", facility_id=facility_id):
        start, end, tz = day_bounds(conn, facility_id, day)
        docks = rows(conn, "SELECT dock_id, dock_code, dock_type, dock_status, max_vehicle_weight_kg FROM docks "
                           "WHERE facility_id = :f ORDER BY dock_code", f=facility_id)
        slots = rows(conn, """
            SELECT s.slot_id, s.dock_id, s.slot_start_ts AS start, s.slot_end_ts AS "end", s.slot_status, s.block_reason,
                   c.claim_id::text AS claim_row_id, c.booking_ref::text AS booking_ref, c.status AS claim_status,
                   c.shipment_id, c.run_index, c.run_length
            FROM appointment_slots s
            -- the active claim, else the latest COMPLETED one: an unloaded booking stays on the timeline for reference
            LEFT JOIN LATERAL (
                SELECT x.claim_id, x.booking_ref, x.status, x.shipment_id, x.run_index, x.run_length
                FROM capacity_claims x
                WHERE x.slot_id = s.slot_id AND x.status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS','COMPLETED')
                ORDER BY (x.status = 'COMPLETED'), x.created_at DESC LIMIT 1) c ON true
            WHERE s.facility_id = :f AND s.slot_start_ts >= :a AND s.slot_start_ts < :b
            ORDER BY s.dock_id, s.slot_start_ts""", f=facility_id, a=start, b=end)
        prio = {r["shipment_id"]: r["priority_code"] for r in rows(
            conn, "SELECT shipment_id, priority_code FROM shipments WHERE shipment_id = ANY(:i)",
            i=[s["shipment_id"] for s in slots if s["shipment_id"]])}
        events = rows(conn, """SELECT e.dock_event_id, e.dock_id, e.event_type, e.event_start_ts, e.event_end_ts, e.reason
                               FROM dock_status_events e JOIN docks d ON d.dock_id = e.dock_id
                               WHERE d.facility_id = :f AND e.event_start_ts < :b
                                 AND (e.event_end_ts IS NULL OR e.event_end_ts > :a) ORDER BY e.event_start_ts""",
                      f=facility_id, a=start, b=end)
        facility_events = rows(conn, """SELECT shipment_id, event_type, dock_id, event_ts, is_late_entry FROM facility_events
                                        WHERE facility_id = :f AND undone_at IS NULL AND NOT is_unbooked
                                          AND event_type <> 'YARD_QUEUE' AND event_ts >= :a AND event_ts < :b
                                        ORDER BY event_ts, id""", f=facility_id, a=start, b=end)
        alerts = open_alerts(conn, facility_id=facility_id)
        by_dock: dict[str, dict[str, Any]] = {
            d["dock_id"]: {**d, "slots": [], "bars": [], "events": [e for e in events if e["dock_id"] == d["dock_id"]],
                           "dock_events_feed": [e for e in facility_events if e["dock_id"] == d["dock_id"]],
                           "alerts": [a for a in alerts if a["dock_id"] == d["dock_id"]]} for d in docks}
        bars: dict[str, dict[str, Any]] = {}
        for s in slots:
            dock = by_dock.get(s["dock_id"])
            if dock is None:
                continue
            state = CLAIM_STATE.get(s["claim_status"]) or ("blocked" if s["slot_status"] != "OPEN" else "free")
            dock["slots"].append({"slot_id": s["slot_id"], "start": s["start"], "end": s["end"], "state": state,
                                  "shipment_id": s["shipment_id"], "booking_ref": s["booking_ref"],
                                  "block_reason": s["block_reason"] if state == "blocked" else None})
            if s["booking_ref"]:
                bar = bars.setdefault(s["booking_ref"], {
                    "booking_ref": s["booking_ref"], "claim_id": s["booking_ref"], "shipment_id": s["shipment_id"],
                    "priority_code": prio.get(s["shipment_id"]), "status": s["claim_status"], "state": state,
                    "dock_id": s["dock_id"], "slot_ids": [], "start": s["start"], "end": s["end"]})
                bar["slot_ids"].append(s["slot_id"])
                bar["start"], bar["end"] = min(bar["start"], s["start"]), max(bar["end"], s["end"])
        for bar in bars.values():
            by_dock[bar["dock_id"]]["bars"].append(bar)
        for d in by_dock.values():
            d["bars"].sort(key=lambda b: b["start"])
        out: dict[str, Any] = {
            "facility_id": facility_id, "day": day, "timezone": tz, "day_start": start, "day_end": end,
            "docks": list(by_dock.values()),
            "alerts": alerts, "unfit_alerts": [a for a in alerts if a["alert_type"] == "BOOKING_UNFIT"],
        }
        if with_schedule:
            out["schedule"] = to_plain(facility_schedule(conn, facility_id, now, settings))
        if with_proposals:
            out["priority_proposals"] = priority_proposals(conn, facility_id, now, settings)
        return out


def priority_proposals(conn: Connection, facility_id: str, now: datetime, settings: Settings,
                       limit: int = 5) -> list[dict[str, Any]]:
    """For HIGH / CRITICAL loads at this facility that have no confirmed booking yet and no free window, the B6
    candidates ops could move. Advice only."""
    pending = rows(conn, """
        SELECT s.shipment_id FROM shipments s
        JOIN order_checks oc ON oc.shipment_id = s.shipment_id AND oc.is_current AND oc.result = 'VALID'
        WHERE s.destination_facility_id = :f AND s.priority_code = ANY(:p)
          AND s.current_status NOT IN ('COMPLETED','CANCELLED')
          AND NOT EXISTS (SELECT 1 FROM capacity_claims c WHERE c.shipment_id = s.shipment_id
                          AND c.status IN ('CONFIRMED','IN_PROGRESS'))
        ORDER BY s.planned_departure_ts, s.shipment_id LIMIT :n""", f=facility_id, p=list(PRIORITY_CODES), n=limit)
    out = []
    for p in pending:
        proposal = propose_priority_moves(conn, p["shipment_id"], facility_id, now, settings)
        if proposal.free_window_available:
            continue
        out.append(to_plain(proposal))
    return out
