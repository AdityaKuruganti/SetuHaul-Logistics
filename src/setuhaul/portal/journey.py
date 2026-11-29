"""Journey builder (B13, architecture View 7): maps records the system already keeps into customer wording.

Pure mapping over a small read model of ONE shipment (`shipments`, current `order_checks`, `appointments` + slots,
`eta_updates`, official `facility_events` with `AND NOT is_unbooked`). It never reads `audit_log`, `chat_*`,
`escalations` or `driver_facility_reports`, and it never selects the driver, truck, priority or customer columns:
what is not selected cannot leak. Only CONFIRMED (or later) windows count: a HELD / REQUESTED rebook is invisible.
All wording is in `WORDING`; internal reason codes never reach the customer.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

DEFAULT_TZ = "Asia/Kolkata"

WORDING = {
    "created": "Order created",
    "confirmed": "Order confirmed",
    "hold": "On hold: order details being updated",
    "window": "Delivery window booked",
    "window_pending": "Delivery window being arranged",
    "picked_up": "Picked up",
    "on_the_way": "On the way",
    "arrived": "Arrived at facility",
    "unloading": "Unloading started",
    "delivered": "Delivered",
    "cancelled": "Cancelled",
    "missed": "Missed delivery window: SetuHaul is rebooking",
    "late": "On the way: running late",
    "change_late": "Delivery window changed: running late",
    "change_facility_to": "Delivery facility changed to {facility}",
    "change_other": "Delivery window changed: rescheduled by facility",
    "change_missed": "Delivery window changed: missed window, rebooked by SetuHaul",
}
# Internal cancellation_reason of the replaced booking -> wording key. Anything else (priority reschedule, ops
# reassign, unknown) is "rescheduled by facility": never whose load or why.
REASON_TO_WORDING = {"REBOOK_SWAP": "change_late"}
SHOWN = ("CONFIRMED", "IN_PROGRESS", "COMPLETED")


def _zone(tz: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(tz or DEFAULT_TZ)
    except Exception:  # noqa: BLE001
        return ZoneInfo(DEFAULT_TZ)


def _hm(ts: datetime | None, z: ZoneInfo) -> str:
    return "" if ts is None else ts.astimezone(z).strftime("%H:%M")


def _dt(ts: datetime | None, z: ZoneInfo) -> str:
    return "" if ts is None else ts.astimezone(z).strftime("%d %b %H:%M")


def _window(start: datetime, end: datetime, z: ZoneInfo) -> str:
    return f"{start.astimezone(z).strftime('%a %d %b')}, {_hm(start, z)}-{_hm(end, z)}"


_APPTS = """
SELECT a.appointment_id, a.appointment_status, a.booked_at, a.confirmed_at, a.cancellation_reason,
       a.replaced_appointment_id, sl.slot_start_ts, sl.facility_id, f.facility_name, f.timezone,
       COALESCE((SELECT max(s2.slot_end_ts) FROM capacity_claims c JOIN appointment_slots s2 ON s2.slot_id = c.slot_id
                 WHERE c.booking_ref = (SELECT c0.booking_ref FROM capacity_claims c0
                                        WHERE c0.appointment_id = a.appointment_id AND c0.run_index = 0 LIMIT 1)),
                sl.slot_end_ts) AS window_end
FROM appointments a JOIN appointment_slots sl ON sl.slot_id = a.slot_id
JOIN facilities f ON f.facility_id = sl.facility_id
WHERE a.shipment_id = :s
ORDER BY COALESCE(a.confirmed_at, a.booked_at), a.appointment_id"""


def build_journey(conn: Connection, shipment_id: str, now: datetime) -> dict[str, Any] | None:
    """The customer-safe journey of one shipment as a plain dict, or None if the shipment is unknown."""
    ship = conn.execute(text("""
        SELECT s.order_reference, s.current_status, s.created_at, s.planned_departure_ts, s.actual_departure_ts,
               s.latest_eta_ts, s.original_eta_ts, f.facility_name, f.timezone
        FROM shipments s JOIN facilities f ON f.facility_id = s.destination_facility_id
        WHERE s.shipment_id = :s"""), {"s": shipment_id}).mappings().first()
    if ship is None:
        return None
    z = _zone(ship["timezone"])
    cancelled = ship["current_status"] == "CANCELLED"
    check = conn.execute(text("SELECT result FROM order_checks WHERE shipment_id = :s AND is_current"),
                         {"s": shipment_id}).scalar_one_or_none()
    on_hold = check == "INVALID" and not cancelled

    appts = [dict(r) for r in conn.execute(text(_APPTS), {"s": shipment_id}).mappings().all()]
    by_id = {a["appointment_id"]: a for a in appts}
    live = [a for a in appts if a["appointment_status"] in SHOWN]
    current = live[-1] if live else None
    missed_at = [a["confirmed_at"] or a["booked_at"] for a in appts if a["appointment_status"] == "NO_SHOW"]
    # missed until a window confirmed at or after the miss exists (ties go to the new window)
    missed = bool(missed_at) and not cancelled and not any(
        (a["confirmed_at"] or a["booked_at"]) >= max(missed_at) for a in live)

    changes: list[dict[str, Any]] = []
    for new in live:
        old = by_id.get(new["replaced_appointment_id"])
        if old is None or old["appointment_status"] not in ("CANCELLED", "NO_SHOW"):
            # a rebook after a no-show is a fresh booking: the missed window just before it is its predecessor
            earlier = [a for a in appts if a["appointment_status"] == "NO_SHOW" and a is not new
                       and (a["confirmed_at"] or a["booked_at"]) <= (new["confirmed_at"] or new["booked_at"])]
            old = earlier[-1] if earlier else None
        if old is None or old["confirmed_at"] is None:
            continue  # a replaced window that was never confirmed is not shown
        if old["facility_id"] != new["facility_id"]:
            title = WORDING["change_facility_to"].format(facility=new["facility_name"])
        elif old["appointment_status"] == "NO_SHOW":
            title = WORDING["change_missed"]
        else:
            title = WORDING[REASON_TO_WORDING.get(old["cancellation_reason"] or "", "change_other")]
        nz = _zone(new["timezone"])
        ts = new["confirmed_at"] or new["booked_at"]
        changes.append({"_ts": ts, "when": _dt(ts, nz), "text": title,
                        "new_window": _window(new["slot_start_ts"], new["window_end"], nz),
                        "facility": new["facility_name"]})
    changes.sort(key=lambda c: c["_ts"])
    for c in changes:
        del c["_ts"]

    ev = {r["event_type"]: r["ts"] for r in conn.execute(text("""
        SELECT event_type, min(event_ts) AS ts FROM facility_events
        WHERE shipment_id = :s AND undone_at IS NULL AND NOT is_unbooked
          AND event_type IN ('GATE_IN', 'DOCK_IN', 'UNLOAD_START', 'UNLOAD_END')
        GROUP BY event_type"""), {"s": shipment_id}).mappings().all()}
    arrived = ev.get("GATE_IN")
    unloading = min((t for k, t in ev.items() if k in ("DOCK_IN", "UNLOAD_START")), default=None)
    delivered = ev.get("UNLOAD_END")
    complete = delivered is not None or ship["current_status"] == "COMPLETED"
    picked = ship["actual_departure_ts"]

    eta = conn.execute(text("SELECT declared_eta_ts FROM eta_updates WHERE shipment_id = :s "
                            "ORDER BY created_at DESC, eta_update_id DESC LIMIT 1"), {"s": shipment_id}).scalar_one_or_none()
    eta = eta or ship["latest_eta_ts"] or ship["original_eta_ts"]
    en_route = picked is not None and arrived is None and not complete and not cancelled
    delayed = bool(current and eta and en_route and eta > current["slot_start_ts"])

    ms: list[dict[str, str]] = []

    def add(key: str, title: str, done: bool, ts: datetime | None = None, detail: str = "", state: str | None = None):
        ms.append({"key": key, "title": title, "state": state or ("DONE" if done else "PENDING"),
                   "time": _dt(ts, z) if done else "", "detail": detail})

    add("created", WORDING["created"], True, ship["created_at"])
    if on_hold:
        add("confirmed", WORDING["hold"], False, state="HOLD")
    else:
        add("confirmed", WORDING["confirmed"], check == "VALID")
        ms[-1]["time"] = ""  # the check time is internal; only the fact is shown
    if current is not None:
        cz = _zone(current["timezone"])
        add("window", WORDING["window"], True, current["confirmed_at"] or current["booked_at"],
            f"{_window(current['slot_start_ts'], current['window_end'], cz)} at {current['facility_name']}")
    else:
        add("window", WORDING["window_pending"], False)
    planned = ship["planned_departure_ts"]
    add("picked_up", WORDING["picked_up"], picked is not None, picked,
        f"Planned {_hm(planned, z)}" if picked is not None and planned is not None else "")
    if en_route:
        add("on_the_way", WORDING["on_the_way"], False, None, f"Expected {_hm(eta, z)}" if eta else "", state="CURRENT")
    else:
        add("on_the_way", WORDING["on_the_way"], picked is not None and (arrived is not None or complete))
    add("arrived", WORDING["arrived"], arrived is not None, arrived)
    add("unloading", WORDING["unloading"], unloading is not None, unloading)
    add("delivered", WORDING["delivered"], complete, delivered)
    if cancelled:
        ms = [m for m in ms if m["state"] == "DONE"]
        ms.append({"key": "cancelled", "title": WORDING["cancelled"], "state": "DONE", "time": "", "detail": ""})
    elif not any(m["state"] in ("CURRENT", "HOLD") for m in ms):
        nxt = next((m for m in ms if m["state"] == "PENDING"), None)
        if nxt is not None:
            nxt["state"] = "CURRENT"

    if cancelled:
        headline, state = WORDING["cancelled"], "CANCELLED"
    elif complete:
        headline, state = WORDING["delivered"], "DELIVERED"
    elif on_hold:
        headline, state = WORDING["hold"], "ON_HOLD"
    elif missed:
        headline, state = WORDING["missed"], "MISSED"
    elif delayed:
        headline, state = WORDING["late"], "DELAYED"
    else:
        cur = next((m for m in ms if m["state"] == "CURRENT"), None)
        headline, state = (cur["title"] if cur else WORDING["created"]), "ON_TRACK"

    window = None
    if current is not None and not cancelled:
        cz = _zone(current["timezone"])
        window = {"label": _window(current["slot_start_ts"], current["window_end"], cz),
                  "facility": current["facility_name"]}
    return {
        "order_reference": ship["order_reference"], "headline": headline, "state": state, "delayed": delayed,
        "window": window, "expected": f"Expected {_hm(eta, z)}" if en_route and eta else "",
        "missed_note": WORDING["missed"] if missed else "", "window_changes": changes, "milestones": ms,
        "complete": complete, "cancelled": cancelled, "on_hold": on_hold,
        "facility": ship["facility_name"], "updated_at": _hm(now, z),
    }
