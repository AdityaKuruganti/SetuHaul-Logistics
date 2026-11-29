"""Feasibility engine: combines the pure rules. No DB, no clock. Called by B4 (re-checks) and B6 (ranking)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Sequence

from setuhaul.config import Settings
from setuhaul.eta.service import EtaEstimate
from setuhaul.feasibility import rules as R
from setuhaul.feasibility.facts import (
    DockEventFacts, DockFacts, FacilityFacts, RuleFacts, ShipmentFacts, SlotFacts, VehicleFacts,
)


@dataclass(frozen=True)
class FeasibilityResult:
    feasible: bool  # no hard reasons
    needs_manual_approval: bool  # soft: feasible only with ops approval (AFTER_LAST_NEW_START)
    reasons: tuple[str, ...]  # hard
    warnings: tuple[str, ...]
    invalid_rule_ids: tuple[str, ...] = ()  # rule_ids behind RULE_CONFIG_INVALID


def check_run(
    *,
    shipment: ShipmentFacts,
    vehicle: VehicleFacts | None,
    facility: FacilityFacts,
    rules: Sequence[RuleFacts],
    dock: DockFacts,
    slots: Sequence[SlotFacts],
    dock_events: Sequence[DockEventFacts],
    eta: EtaEstimate,
    now: datetime,
    settings: Settings,
    target_facility_id: str | None = None,
) -> FeasibilityResult:
    """Feasibility of a RUN: k >= 1 consecutive base slots on one dock (all keyword-only). The slots must be
    ordered by time. `facility`, `rules`, `dock` and `dock_events` must be those of the run's facility.
    Dock-level rules run once; time-level rules see the run's span (first start .. last end); ETA and
    AFTER_LAST_NEW_START look at the run start; the fit rule needs unload + turnover buffer <= run length.
    Normally the run must be at the shipment's destination; only a reroute check passes `target_facility_id`."""
    run = list(slots)
    if not run:
        return FeasibilityResult(False, False, ("RUN_EMPTY",), ())
    hard: list[str] = []
    warn: list[str] = []
    first, last = run[0], run[-1]
    contiguous = all(a.slot_end_ts == b.slot_start_ts for a, b in zip(run, run[1:]))
    same_dock = all(s.dock_id == first.dock_id and s.facility_id == first.facility_id for s in run)
    if not (contiguous and same_dock):
        hard.append("RUN_NOT_CONTIGUOUS")
    if len(run) > settings.max_run_slots:
        hard.append("RUN_EXCEEDS_MAX_SLOTS")
    not_open = next((s.slot_status for s in run if s.slot_status != "OPEN"), "OPEN")
    span = SlotFacts(first.slot_id, first.facility_id, first.dock_id, first.slot_start_ts, last.slot_end_ts, not_open)
    local_date = R.local(span.slot_start_ts, facility).date()
    mode, buf = settings.unload_fit_mode, settings.dock_turnover_buffer_min

    hard += R.wrong_facility(target_facility_id or shipment.destination_facility_id, span, facility)
    hard += R.facility_inactive(facility)
    invalid = R.invalid_rule_ids(rules, local_date)
    if invalid:
        hard.append("RULE_CONFIG_INVALID")
    hard += R.load_details_missing(shipment)
    hard += R.dock_type_mismatch(shipment, dock)
    hard += R.reefer_required(shipment, dock)
    hard += R.heavy_dock_required(shipment, dock, rules, local_date)
    hard += R.overweight_for_dock(shipment, dock)
    hard += R.truck_unfit(shipment, vehicle)
    hard += R.dock_not_active(dock)
    hard += R.slot_not_open(span)
    hard += R.dock_event_blocks(dock, span, dock_events)
    warn += R.capacity_reduced(dock, span, dock_events)
    hard += R.outside_operating_hours(span, facility)
    hard += R.unload_past_close(shipment, span, facility, mode, buf)
    if R.unload_exceeds_slot(shipment, span, mode, buf):
        (hard if mode == "WITHIN_SLOT" else warn).append("UNLOAD_EXCEEDS_SLOT")
    needs_approval = R.after_last_new_start(span, facility, rules)
    if needs_approval:
        warn.append("AFTER_LAST_NEW_START")
    hard += R.eta_too_late(eta.latest, span, settings.arrive_by_buffer_min)
    hard += R.slot_in_past(span, now)
    warn += R.eta_low_confidence(eta.confidence)

    return FeasibilityResult(
        feasible=not hard, needs_manual_approval=needs_approval, reasons=tuple(hard), warnings=tuple(warn),
        invalid_rule_ids=invalid,
    )


def check_slot(
    *,
    shipment: ShipmentFacts,
    vehicle: VehicleFacts | None,
    facility: FacilityFacts,
    rules: Sequence[RuleFacts],
    dock: DockFacts,
    slot: SlotFacts,
    dock_events: Sequence[DockEventFacts],
    eta: EtaEstimate,
    now: datetime,
    settings: Settings,
    target_facility_id: str | None = None,
) -> FeasibilityResult:
    """A run of length 1 (kept for single-slot callers)."""
    return check_run(shipment=shipment, vehicle=vehicle, facility=facility, rules=rules, dock=dock, slots=[slot],
                     dock_events=dock_events, eta=eta, now=now, settings=settings,
                     target_facility_id=target_facility_id)


def run_length_min(run: Sequence[SlotFacts]) -> float:
    return (run[-1].slot_end_ts - run[0].slot_start_ts).total_seconds() / 60


def build_run(
    dock_slots: Mapping[datetime, SlotFacts], start: datetime, shipment: ShipmentFacts, settings: Settings,
) -> tuple[SlotFacts, ...] | None:
    """The minimal run on ONE dock starting exactly at `start`: the slot at `start` plus following contiguous
    slots (each starting where the previous ends) until the length is >= required minutes (unload + turnover
    buffer under WITHIN_SLOT, one slot under START_WINDOW). None when there is no slot at `start`, the
    required time is unknown, or the dock runs out of contiguous slots. Slot status is not considered here."""
    need = R.required_minutes(shipment, settings.unload_fit_mode, settings.dock_turnover_buffer_min)
    first = dock_slots.get(start)
    if need is None or first is None:
        return None
    run = [first]
    while run_length_min(run) < need:
        nxt = dock_slots.get(run[-1].slot_end_ts)
        if nxt is None:
            return None
        run.append(nxt)
    return tuple(run)


def find_runs(
    *,
    shipment: ShipmentFacts,
    docks: Mapping[str, DockFacts],
    slots: Sequence[SlotFacts],
    start: datetime,
    settings: Settings,
) -> list[tuple[SlotFacts, ...]]:
    """The minimal run starting at `start` on each dock, ordered by (dock code, slot id). `slots` must cover
    [start, start + lookahead_min)."""
    by_dock: dict[str, dict[datetime, SlotFacts]] = {}
    for s in slots:
        by_dock.setdefault(s.dock_id, {})[s.slot_start_ts] = s
    runs = [r for r in (build_run(m, start, shipment, settings) for m in by_dock.values()) if r is not None]
    code = {d_id: d.dock_code for d_id, d in docks.items()}
    return sorted(runs, key=lambda r: (code.get(r[0].dock_id, ""), r[0].slot_id))


def lookahead_min(shipment: ShipmentFacts, settings: Settings) -> int:
    """How far past a run start slots must be loaded to build any run: required minutes + the longest slot (90)."""
    return (R.required_minutes(shipment, settings.unload_fit_mode, settings.dock_turnover_buffer_min) or 0) + 90


def evaluate_slots(
    *,
    shipment: ShipmentFacts,
    vehicle: VehicleFacts | None,
    facility: FacilityFacts,
    rules: Sequence[RuleFacts],
    docks: Mapping[str, DockFacts],
    slots: Sequence[SlotFacts],
    dock_events: Sequence[DockEventFacts],
    eta: EtaEstimate,
    now: datetime,
    settings: Settings,
    target_facility_id: str | None = None,
) -> list[tuple[SlotFacts, FeasibilityResult]]:
    """Check many slots; deterministic order (start, dock_id, slot_id)."""
    out: list[tuple[SlotFacts, FeasibilityResult]] = []
    for slot in sorted(slots, key=lambda s: (s.slot_start_ts, s.dock_id, s.slot_id)):
        dock = docks.get(slot.dock_id)
        if dock is None:
            out.append((slot, FeasibilityResult(False, False, ("DOCK_NOT_FOUND",), ())))
            continue
        out.append((slot, check_slot(
            shipment=shipment, vehicle=vehicle, facility=facility, rules=rules, dock=dock, slot=slot,
            dock_events=dock_events, eta=eta, now=now, settings=settings, target_facility_id=target_facility_id)))
    return out
