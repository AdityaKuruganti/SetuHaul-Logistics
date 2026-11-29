"""Slot generator: creates OPEN base slots for new days at the facility's configured slot size (15 / 30 / 60).

* One slot per ACTIVE dock per grid step from open_time to close_time in the facility's LOCAL time; a slot must
  end by close_time (a remainder shorter than the slot size is not generated).
* A dock-day that already has any slot is skipped entirely, so the seeded day (supplied 60 / 90-minute slots)
  is never touched and a second run changes nothing. Inserts also rely on UNIQUE (dock_id, slot_start_ts,
  slot_end_ts) and the slot_id primary key (ON CONFLICT DO NOTHING).
* Slots that overlap a blocking dock event (BREAKDOWN, MAINTENANCE, MANUAL_BLOCK, OUT_OF_SERVICE; open-ended
  ones ended by a later REOPENED) are created BLOCKED with block_reason = 'DOCK_EVENT'.
* Time zones: local wall times are converted to UTC once and the grid is built by adding fixed durations, so
  the result is correct for DST-free zones (Asia/Kolkata) and does not depend on the host zone.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

from setuhaul.clock import Clock
from setuhaul.config import Settings, get_settings
from setuhaul.feasibility.facts import SlotFacts, load_dock_events, load_docks, load_facility
from setuhaul.feasibility.rules import dock_event_blocks
from setuhaul.tracing import start_span


def slot_id_for(facility_id: str, dock_code: str, local_start: datetime) -> str:
    return f"SLOT-{facility_id}-{dock_code}-{local_start:%Y%m%d-%H%M}"


def generate_slots(
    conn: Connection, clock: Clock, facility_id: str, from_date: date, days: int, settings: Settings | None = None,
) -> dict[str, int]:
    """Create the slots of `days` local days starting at `from_date`. Returns counts:
    created, blocked (created BLOCKED), skipped_dock_days (already had slots)."""
    settings = settings or get_settings()
    # One generator per facility at a time (two concurrent runs would otherwise race on the same dock-days).
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"slots:{facility_id}"})
    facility = load_facility(conn, facility_id)
    if facility is None:
        raise LookupError(f"unknown facility {facility_id!r}")
    size = timedelta(minutes=settings.slot_minutes_for(facility_id))
    zone = ZoneInfo(facility.timezone)
    docks = [d for d in load_docks(conn, facility_id).values() if d.dock_status == "ACTIVE"]
    events = load_dock_events(conn, facility_id)
    created = blocked = skipped = 0
    with start_span("slots.generate", facility_id=facility_id, days=days):
        for offset in range(days):
            day = from_date + timedelta(days=offset)
            open_utc = datetime.combine(day, facility.open_time, tzinfo=zone).astimezone(timezone.utc)
            close_utc = datetime.combine(day, facility.close_time, tzinfo=zone).astimezone(timezone.utc)
            day_start = datetime.combine(day, datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
            day_end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
            for dock in docks:
                existing = conn.execute(
                    text("SELECT count(*) FROM appointment_slots WHERE dock_id = :d AND slot_start_ts >= :a "
                         "AND slot_start_ts < :b"), {"d": dock.dock_id, "a": day_start, "b": day_end}).scalar_one()
                if existing:
                    skipped += 1
                    continue
                start = open_utc
                while start + size <= close_utc:
                    end = start + size
                    local_start = start.astimezone(zone)
                    slot = SlotFacts(slot_id_for(facility_id, dock.dock_code, local_start), facility_id,
                                     dock.dock_id, start, end, "OPEN")
                    is_blocked = bool(dock_event_blocks(dock, slot, events))
                    result = conn.execute(
                        text("""INSERT INTO appointment_slots (slot_id, facility_id, dock_id, slot_start_ts,
                                slot_end_ts, slot_status, block_reason, created_at)
                                VALUES (:id, :f, :d, :a, :b, :st, :why, :now) ON CONFLICT DO NOTHING"""),
                        {"id": slot.slot_id, "f": facility_id, "d": dock.dock_id, "a": start, "b": end,
                         "st": "BLOCKED" if is_blocked else "OPEN", "why": "DOCK_EVENT" if is_blocked else None,
                         "now": clock.now()})
                    if result.rowcount:
                        created += 1
                        blocked += is_blocked
                    start = end
    return {"created": created, "blocked": blocked, "skipped_dock_days": skipped}
