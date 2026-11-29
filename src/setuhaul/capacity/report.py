"""Booking fit report: every CONFIRMED / REQUESTED booking re-checked with the CURRENT rules.

Seeded bookings predate the "unloading must fit inside the booked time" rule (B4.1) and are kept as they are;
this report lists the ones that no longer fit. Read-only and reusable: B5's sweeper raises a BOOKING_UNFIT ops
alert from it. Time-dependent reasons (ETA_TOO_LATE, SLOT_IN_PAST) are reported separately: they say where a
truck is, not whether the booking fits the dock.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Connection, text

from setuhaul.config import Settings, get_settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.engine import check_run
from setuhaul.feasibility.facts import load_facts, load_slot

TIME_REASONS = frozenset({"ETA_TOO_LATE", "SLOT_IN_PAST"})


@dataclass(frozen=True)
class UnfitBooking:
    shipment_id: str
    claim_id: str
    status: str
    dock_code: str
    slot_ids: tuple[str, ...]
    window_start: datetime
    window_end: datetime
    reasons: tuple[str, ...]  # structural: the booking cannot work on this dock / time
    time_reasons: tuple[str, ...]  # ETA-related, informational
    warnings: tuple[str, ...]
    required_min: int | None
    run_min: int


_HEADER_SQL = """
    SELECT c.booking_ref::text AS booking, c.shipment_id, c.status, d.dock_code, s.dock_id
    FROM capacity_claims c JOIN appointment_slots s ON s.slot_id = c.slot_id JOIN docks d ON d.dock_id = s.dock_id
    WHERE c.run_index = 0 AND c.status IN ('CONFIRMED','REQUESTED')"""


def _fit(conn: Connection, r, now: datetime, settings: Settings) -> UnfitBooking | None:
    slot_ids = conn.execute(text("SELECT slot_id FROM capacity_claims WHERE booking_ref = CAST(:b AS uuid) "
                                 "ORDER BY run_index"), {"b": r["booking"]}).scalars().all()
    slots = [load_slot(conn, sid) for sid in slot_ids]
    bundle = load_facts(conn, r["shipment_id"])
    eta = estimate_eta(bundle.shipment, bundle.eta_updates, now, settings)
    res = check_run(shipment=bundle.shipment, vehicle=bundle.vehicle, facility=bundle.facility, rules=bundle.rules,
                    dock=bundle.docks.get(r["dock_id"]) or _dock(conn, r["dock_id"]), slots=slots,
                    dock_events=bundle.dock_events, eta=eta, now=now, settings=settings,
                    target_facility_id=slots[0].facility_id)
    structural = tuple(x for x in res.reasons if x not in TIME_REASONS)
    if not structural:
        return None
    need = (bundle.shipment.expected_unload_min or 0) + settings.dock_turnover_buffer_min
    return UnfitBooking(
        shipment_id=r["shipment_id"], claim_id=r["booking"], status=r["status"], dock_code=r["dock_code"],
        slot_ids=tuple(slot_ids), window_start=slots[0].slot_start_ts, window_end=slots[-1].slot_end_ts,
        reasons=structural, time_reasons=tuple(x for x in res.reasons if x in TIME_REASONS), warnings=res.warnings,
        required_min=need if bundle.shipment.expected_unload_min else None,
        run_min=int((slots[-1].slot_end_ts - slots[0].slot_start_ts).total_seconds() // 60))


def booking_fit(conn: Connection, now: datetime, booking_ref: str, settings: Settings | None = None) -> UnfitBooking | None:
    """The fit check for ONE CONFIRMED / REQUESTED booking (`booking_ref` = the primary claim id): None when it
    fits (or is not such a booking), else an `UnfitBooking` whose `reasons` are the structural problems."""
    row = conn.execute(text(_HEADER_SQL + " AND c.booking_ref = CAST(:b AS uuid)"), {"b": booking_ref}).mappings().first()
    return None if row is None else _fit(conn, row, now, settings or get_settings())


def booking_fit_report(conn: Connection, now: datetime, settings: Settings | None = None) -> list[UnfitBooking]:
    """Bookings (CONFIRMED / REQUESTED) whose run no longer passes `check_run` for structural reasons
    (UNLOAD_EXCEEDS_SLOT, UNLOAD_PAST_CLOSE, OVERWEIGHT_FOR_DOCK, DOCK_EVENT_BLOCKS, ...). Sorted by shipment."""
    settings = settings or get_settings()
    rows = conn.execute(text(_HEADER_SQL + " ORDER BY c.shipment_id")).mappings().all()
    return [u for u in (_fit(conn, r, now, settings) for r in rows) if u is not None]


def _dock(conn: Connection, dock_id: str):
    from setuhaul.feasibility.facts import load_dock
    return load_dock(conn, dock_id)


def format_report(items: list[UnfitBooking]) -> str:
    if not items:
        return "all CONFIRMED / REQUESTED bookings fit"
    lines = [f"{len(items)} booking(s) no longer fit the current rules:"]
    for u in items:
        lines.append(f"  {u.shipment_id} {u.status:9} dock {u.dock_code} {u.window_start:%Y-%m-%d %H:%M}-"
                     f"{u.window_end:%H:%M} ({u.run_min} min, needs {u.required_min}) {', '.join(u.reasons)}"
                     + (f"  [time: {', '.join(u.time_reasons)}]" if u.time_reasons else ""))
    return "\n".join(lines)
