"""Facility schedule (B6): advice for ops, read-only. It never writes.

Every truck relevant to the facility today, with the stage it is in:
* IN_DOCK     unloading (claim IN_PROGRESS / gate record says dock): FIXED, never reordered;
* YARD_EARLY / YARD_LATE   at the gate or in the yard, before / after its booked start (or YARD_UNBOOKED);
* IN_TRANSIT  on the road, with the latest ETA (B3 estimate);
plus its booking (HELD / REQUESTED / CONFIRMED), the blocked slots and the dock events of the day.

Proposed sequence per dock = the dispatch rule: fixed unloads first, then by fit -> earliest ETA -> priority
(higher first) -> booked start. Every entry carries a transparent `score`. `fit_tier`: 0 fits, 1 fits with
warnings, 2 needs approval or the ETA is later than the booked start, 3 structurally unfit (e.g. load longer than
the run, overweight for the dock, dock event). Trucks without a booking are listed apart with their best ranked
options. Nothing here reserves, moves or confirms anything.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

from setuhaul.capacity import service as S
from setuhaul.capacity.reschedule import priority_rank
from setuhaul.capacity.report import TIME_REASONS
from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.engine import check_run
from setuhaul.feasibility.facts import load_dock_events, load_facts, load_slot
from setuhaul.scheduling.ranking import RankedOption, ranked_options_for_shipment
from setuhaul.tracing import start_span

LIVE_SHIPMENT = ("ASSIGNED", "IN_TRANSIT", "AT_GATE", "WAITING", "IN_DOCK")


@dataclass(frozen=True)
class TruckEntry:
    shipment_id: str
    priority_code: str
    stage: str  # IN_DOCK | YARD_EARLY | YARD_LATE | YARD_UNBOOKED | IN_TRANSIT
    eta: datetime | None
    eta_confidence: str | None
    arrival: datetime  # when it can be at the dock: gate-in time for yard trucks, else the ETA
    claim_id: str | None = None
    booking_status: str | None = None  # HELD | REQUESTED | CONFIRMED | IN_PROGRESS
    dock_id: str | None = None
    dock_code: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    fixed: bool = False
    fit_tier: int = 0
    fit_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class SequenceEntry:
    position: int
    truck: TruckEntry
    score: dict


@dataclass(frozen=True)
class DockSchedule:
    dock_id: str
    dock_code: str
    dock_status: str
    sequence: tuple[SequenceEntry, ...]


@dataclass(frozen=True)
class FacilitySchedule:
    facility_id: str
    now: datetime
    day_start: datetime
    day_end: datetime
    docks: tuple[DockSchedule, ...]
    unbooked: tuple[TruckEntry, ...]
    unbooked_options: dict[str, tuple[RankedOption, ...]] = field(default_factory=dict)
    blocked_slots: tuple[dict, ...] = ()
    dock_events: tuple[dict, ...] = ()


def _fit(bundle, eta, run_slots, dock, now, settings) -> tuple[int, tuple[str, ...]]:
    res = check_run(shipment=bundle.shipment, vehicle=bundle.vehicle, facility=bundle.facility, rules=bundle.rules,
                    dock=dock, slots=run_slots, dock_events=bundle.dock_events, eta=eta, now=now, settings=settings)
    structural = tuple(r for r in res.reasons if r not in TIME_REASONS)
    if structural:
        return 3, structural
    if "ETA_TOO_LATE" in res.reasons or res.needs_manual_approval:
        return 2, tuple(r for r in res.reasons if r == "ETA_TOO_LATE") + tuple(res.warnings)
    return (1 if res.warnings else 0), tuple(res.warnings)


def facility_schedule(conn: Connection, facility_id: str, now: datetime, settings: Settings | None = None
                      ) -> FacilitySchedule:
    from setuhaul.config import get_settings

    settings = settings or get_settings()
    with start_span("scheduling.facility_schedule", facility_id=facility_id) as span:
        sched = _build(conn, facility_id, now, settings)
        span.set_attribute("trucks", sum(len(d.sequence) for d in sched.docks) + len(sched.unbooked))
        return sched


def _build(conn, facility_id, now, settings) -> FacilitySchedule:
    tz_name = conn.execute(text("SELECT timezone FROM facilities WHERE facility_id = :f"),
                           {"f": facility_id}).scalar_one()
    tz = ZoneInfo(tz_name)
    local = now.astimezone(tz)
    day_start = datetime.combine(local.date(), datetime.min.time(), tzinfo=tz)
    day_end = day_start + timedelta(days=1)

    docks = {r["dock_id"]: r for r in conn.execute(
        text("SELECT dock_id, dock_code, dock_status FROM docks WHERE facility_id = :f ORDER BY dock_code"),
        {"f": facility_id}).mappings().all()}
    # every shipment with an active booking at the facility today, plus live shipments headed here
    booked = {r["shipment_id"]: r["booking_ref"] for r in conn.execute(
        text("""SELECT shipment_id, booking_ref::text AS booking_ref FROM capacity_claims
                WHERE facility_id = :f AND run_index = 0 AND status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')
                  AND window_start < :de AND (window_start >= :ds OR status = 'IN_PROGRESS')"""),
        {"f": facility_id, "ds": day_start, "de": day_end}).mappings().all()}
    live = [r["shipment_id"] for r in conn.execute(
        text("SELECT shipment_id FROM shipments WHERE destination_facility_id = :f AND current_status = ANY(:st) "
             "ORDER BY shipment_id"), {"f": facility_id, "st": list(LIVE_SHIPMENT)}).mappings().all()]
    trucks: list[TruckEntry] = []
    for sid in sorted(set(booked) | set(live)):
        entry = _truck(conn, sid, booked.get(sid), now, settings, day_start, day_end)
        if entry is not None:
            trucks.append(entry)

    by_dock: dict[str, list[TruckEntry]] = {d: [] for d in docks}
    unbooked: list[TruckEntry] = []
    for t in trucks:
        if t.dock_id in by_dock:
            by_dock[t.dock_id].append(t)
        elif t.booking_status is None:
            unbooked.append(t)
    dock_sched = []
    for dock_id, d in docks.items():
        ordered = sorted(by_dock[dock_id], key=lambda t: (
            0 if t.fixed else 1, (t.window_start or t.arrival) if t.fixed else t.fit_tier,
            t.arrival, -priority_rank(t.priority_code), t.window_start or t.arrival, t.shipment_id))
        seq = tuple(SequenceEntry(i + 1, t, {
            "fixed": t.fixed, "fit_tier": t.fit_tier, "eta": t.eta.isoformat() if t.eta else None,
            "arrival": t.arrival.isoformat(), "priority_rank": priority_rank(t.priority_code),
            "booked_start": t.window_start.isoformat() if t.window_start else None,
            "order": ["fixed first", "fit_tier", "arrival (earliest ETA)", "priority desc", "booked start"]})
            for i, t in enumerate(ordered))
        dock_sched.append(DockSchedule(dock_id, d["dock_code"], d["dock_status"], seq))

    options = {}
    for t in unbooked:
        try:
            options[t.shipment_id] = tuple(ranked_options_for_shipment(conn, t.shipment_id, now, settings))
        except Exception:  # an order that cannot be booked has no options; the entry still shows
            options[t.shipment_id] = ()
    blocked = tuple(dict(r) for r in conn.execute(
        text("""SELECT slot_id, dock_id, slot_start_ts, slot_end_ts, block_reason FROM appointment_slots
                WHERE facility_id = :f AND slot_status = 'BLOCKED' AND slot_start_ts >= :ds AND slot_start_ts < :de
                ORDER BY slot_start_ts, slot_id"""), {"f": facility_id, "ds": day_start, "de": day_end}).mappings().all())
    events = tuple({"dock_event_id": e.dock_event_id, "dock_id": e.dock_id, "event_type": e.event_type,
                    "event_start_ts": e.event_start_ts, "event_end_ts": e.event_end_ts}
                   for e in load_dock_events(conn, facility_id, since=day_start, until=day_end))
    return FacilitySchedule(facility_id, now, day_start, day_end, tuple(dock_sched), tuple(unbooked), options,
                            blocked, events)


def _truck(conn, sid, booking_ref, now, settings, day_start, day_end) -> TruckEntry | None:
    bundle = load_facts(conn, sid)
    ship = bundle.shipment
    eta = estimate_eta(ship, bundle.eta_updates, now, settings)
    checkin = conn.execute(
        text("SELECT gate_in_ts, dock_in_ts, unload_start_ts, gate_out_ts, queue_state FROM facility_checkins "
             "WHERE shipment_id = :s"), {"s": sid}).mappings().first()
    book = S._load_booking(conn, booking_ref) if booking_ref else None
    gate_in = checkin["gate_in_ts"] if checkin else None
    in_dock = bool(book and book["status"] == "IN_PROGRESS") or ship.current_status == "IN_DOCK"
    in_yard = ship.current_status in ("AT_GATE", "WAITING") or (gate_in is not None and not in_dock
                                                              and not (checkin and checkin["gate_out_ts"]))
    if book is None and not in_dock and not in_yard and not (day_start <= eta.point < day_end):
        return None  # not relevant today
    start = book["window_start"] if book else None
    if in_dock:
        stage = "IN_DOCK"
    elif in_yard:
        stage = ("YARD_UNBOOKED" if book is None else "YARD_EARLY" if now < start else "YARD_LATE")
    else:
        stage = "IN_TRANSIT"
    arrival = gate_in if (in_yard and gate_in) else (now if (in_yard or in_dock) else eta.point)
    tier, reasons = 0, ()
    if book is not None and not in_dock:
        run_slots = [load_slot(conn, x) for x in book["slot_ids"]]
        dock = bundle.docks.get(run_slots[0].dock_id)
        if dock is not None:
            tier, reasons = _fit(bundle, eta, run_slots, dock, now, settings)
    return TruckEntry(
        shipment_id=sid, priority_code=ship.priority_code, stage=stage, eta=eta.point, eta_confidence=eta.confidence,
        arrival=arrival, claim_id=book["claim_id"] if book else None, booking_status=book["status"] if book else None,
        dock_id=book["dock_id"] if book else None, dock_code=book["dock_code"] if book else None,
        window_start=start, window_end=book["window_end"] if book else None, fixed=in_dock, fit_tier=tier,
        fit_reasons=reasons)
