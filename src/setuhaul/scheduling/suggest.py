"""'Suggest best slot' (ops console). Read-only: reuses `free_feasible_runs` + `rank_pairs`, so the feasibility and
ranking rules live only in B3 / B6. Reserves nothing; ops still confirms through `book_initial`.

The human reasons are generated from the ranking factors (fit tier, earliest start, idle tail, priority) and from the
dock facts; no rule is decided here. When nothing is feasible the reasons are the hard feasibility codes seen across the
runs in the search horizon (for example RUN_EXCEEDS_MAX_SLOTS), plus NO_FREE_SLOT when feasible runs exist but are taken.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Connection

from setuhaul.capacity.queries import evaluate_runs, free_slot_ids, order_gate
from setuhaul.capacity.results import WindowOption
from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.engine import build_run, lookahead_min
from setuhaul.feasibility.facts import load_facts, load_slots
from setuhaul.scheduling.ranking import free_feasible_runs, overlap_into_next, rank_pairs
from setuhaul.tracing import start_span

MAX_REASONS = 6


def _reasons(r, run, dock, shipment, *, earliest, least_idle) -> list[str]:
    out: list[str] = []
    if r.window.window_start == earliest:
        out.append("earliest feasible")
    elif r.score.get("wait_slots"):
        out.append(f"{r.score['wait_slots']:g} slot(s) after the earliest start")
    if dock is not None and shipment.required_dock_type and dock.dock_type == shipment.required_dock_type:
        out.append(f"dock type match ({dock.dock_type})")
    if shipment.temperature_control_required and dock is not None and dock.supports_refrigerated:
        out.append("reefer dock")
    if shipment.temperature_control_required is not True and r.score.get("reefer_misuse_penalty", 0) == 0             and shipment.required_dock_type in (None, "ANY") and dock is not None and not dock.supports_refrigerated             and dock.dock_type != "REEFER":
        out.append("keeps the reefer dock free")
    if shipment.required_dock_type in (None, "ANY") and dock is not None and dock.dock_type != "HEAVY"             and r.score.get("heavy_misuse_penalty", 0) == 0:
        out.append("keeps the heavy dock free")
    if r.idle_tail_min == 0:
        out.append("exact fit, no idle time")
    elif r.idle_tail_min == least_idle:
        out.append(f"least idle time ({r.idle_tail_min} min spare)")
    if r.priority_rank > 0 and r.window.window_start == earliest:
        out.append(f"priority fit ({shipment.priority_code} load gets the earliest slot)")
    if r.fit_tier == 0:
        out.append("no warnings")
    return out


def _no_window_reasons(conn: Connection, bundle, eta, now: datetime, settings: Settings) -> list[str]:
    """Why nothing is bookable: hard codes across every run in the horizon (taken or not), most common first."""
    shipment = bundle.shipment
    if shipment.expected_unload_min is None:
        return ["LOAD_DETAILS_MISSING"]
    after, before = now, now + timedelta(minutes=settings.search_horizon_min)
    slots = load_slots(conn, bundle.facility.facility_id, after, before + timedelta(minutes=lookahead_min(shipment, settings)))
    by_dock: dict[str, dict[datetime, Any]] = {}
    for sl in slots:
        by_dock.setdefault(sl.dock_id, {})[sl.slot_start_ts] = sl
    runs = []
    for start in sorted({sl.slot_start_ts for sl in slots if after <= sl.slot_start_ts < before}):
        runs += [r for r in (build_run(m, start, shipment, settings) for m in by_dock.values()) if r]
    if not runs:
        return ["NO_SLOTS_IN_HORIZON"]
    free = set(free_slot_ids(conn, [x.slot_id for r in runs for x in r]))
    counts: Counter[str] = Counter()
    feasible_taken = False
    for run, res in evaluate_runs(bundle, runs, eta, now, settings):
        if res.feasible:
            feasible_taken = feasible_taken or not all(x.slot_id in free for x in run)
        else:
            counts.update(res.reasons)
    out = [code for code, _ in counts.most_common(MAX_REASONS)]
    if feasible_taken:
        out.append("NO_FREE_SLOT")
    return out or ["NO_FEASIBLE_WINDOW"]


def suggest_slots(conn: Connection, shipment_id: str, now: datetime, settings: Settings, *, limit: int = 5,
                  after: datetime | None = None, before: datetime | None = None,
                  distinct_starts: bool = False) -> dict[str, Any]:
    """{"shipment_id", "feasible": bool, "options": [...], "reasons": [...], "eta_*"}; None when the shipment is unknown.
    Reads only. distinct_starts: keep only the best-ranked dock per start time (the driver picks a time, ops the dock),
    so the options are different times instead of one time on several docks."""
    with start_span("scheduling.suggest_slots", shipment_id=shipment_id) as span:
        _ship, gate_reasons = order_gate(conn, shipment_id, lock=False)
        if _ship is None:
            return {}
        if gate_reasons:
            return {"shipment_id": shipment_id, "feasible": False, "options": [], "reasons": gate_reasons}
        bundle = load_facts(conn, shipment_id)
        eta = estimate_eta(bundle.shipment, bundle.eta_updates, now, settings)
        found = free_feasible_runs(conn, bundle, eta, now, settings, after=after or now, before=before, all_docks=True, apply_driver_cap=True)
        pairs, over, by_start = [], {}, {}
        for run, res in found:
            w = WindowOption(facility_id=bundle.facility.facility_id, window_start=run[0].slot_start_ts,
                             window_end=run[-1].slot_end_ts, free_slots=1, warnings=tuple(res.warnings),
                             needs_manual_approval=res.needs_manual_approval, slot_count=len(run),
                             dock_id=run[0].dock_id)
            by_start[(w.window_start, w.dock_id)] = run
            pairs.append((bundle.shipment, w))
            over[(shipment_id, w.facility_id, w.window_start, w.dock_id)] = overlap_into_next(conn, run, bundle.shipment, settings)
        everything = rank_pairs(pairs, settings, overlap_min=over, limit=len(pairs), docks=bundle.docks)
        if distinct_starts:  # ranked order is kept, so the first one seen per start is its best dock
            seen: set = set()
            everything = [r for r in everything if not (r.window.window_start in seen or seen.add(r.window.window_start))]
        earliest = min((r.window.window_start for r in everything if r.fit_tier == everything[0].fit_tier), default=None)
        least_idle = min((r.idle_tail_min for r in everything), default=0)
        options = []
        for i, r in enumerate(everything[: max(1, limit)], start=1):
            run = by_start[(r.window.window_start, r.window.dock_id)]
            dock = bundle.docks.get(run[0].dock_id)
            options.append({
                "rank": i, "start_slot_id": run[0].slot_id, "slot_ids": [x.slot_id for x in run],
                "dock_id": run[0].dock_id, "dock_code": dock.dock_code if dock else None,
                "facility_id": r.window.facility_id, "window_start": r.window.window_start,
                "window_end": r.window.window_end, "slot_count": r.window.slot_count, "slack_min": r.idle_tail_min,
                "fit_tier": r.fit_tier, "warnings": list(r.warnings), "needs_manual_approval": r.window.needs_manual_approval,
                "reasons": _reasons(r, run, dock, bundle.shipment, earliest=earliest, least_idle=least_idle)})
        span.set_attribute("options", len(options))
        return {"shipment_id": shipment_id, "feasible": bool(options), "options": options,
                "reasons": [] if options else _no_window_reasons(conn, bundle, eta, now, settings),
                "eta_point": eta.point, "eta_earliest": eta.earliest, "eta_latest": eta.latest,
                "eta_confidence": eta.confidence}


def slot_picker(conn: Connection, shipment_id: str, now: datetime, settings: Settings, *, day) -> dict[str, Any]:
    """Free OPEN slots of the shipment's destination facility for one local day (plus a 12 h tail so a run can cross
    midnight), per dock, for the manual picker. Display data only: the run rules are enforced by `book_initial`.
    {} when the shipment is unknown."""
    from datetime import date as _date, time as _time
    from zoneinfo import ZoneInfo
    from setuhaul.capacity.states import ACTIVE_CLAIM_STATUSES  # noqa: F401  (free_slot_ids already uses them)

    ship, _ = order_gate(conn, shipment_id, lock=False)
    if ship is None:
        return {}
    bundle = load_facts(conn, shipment_id)
    tz = ZoneInfo(bundle.facility.timezone)
    day = day or now.astimezone(tz).date()
    start = datetime.combine(day, _time(0, 0), tzinfo=tz)
    slots = load_slots(conn, bundle.facility.facility_id, max(start, now - timedelta(minutes=0)),
                       start + timedelta(hours=36))
    free = set(free_slot_ids(conn, [s.slot_id for s in slots if s.slot_status == "OPEN"]))
    from setuhaul.feasibility.rules import required_minutes
    need = required_minutes(bundle.shipment, settings.unload_fit_mode, settings.dock_turnover_buffer_min)
    docks = sorted(bundle.docks.values(), key=lambda d: d.dock_code)
    return {
        "shipment_id": shipment_id, "facility_id": bundle.facility.facility_id, "timezone": bundle.facility.timezone,
        "day": day, "required_min": need, "max_run_slots": settings.max_run_slots,
        "docks": [{"dock_id": d.dock_id, "dock_code": d.dock_code, "dock_type": d.dock_type,
                   "slots": [{"slot_id": s.slot_id, "start": s.slot_start_ts, "end": s.slot_end_ts}
                             for s in slots if s.dock_id == d.dock_id and s.slot_id in free]} for d in docks]}
