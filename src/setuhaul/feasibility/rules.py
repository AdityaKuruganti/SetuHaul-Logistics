"""Pure rule functions. Each returns a tuple of reason codes (empty = rule passes).
No I/O, no clock reads: `now` and every threshold are passed in."""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from typing import Sequence
from zoneinfo import ZoneInfo

from setuhaul.feasibility.facts import (
    DockEventFacts, DockFacts, FacilityFacts, RuleFacts, ShipmentFacts, SlotFacts, VehicleFacts,
)

log = logging.getLogger(__name__)

BLOCKING_EVENTS = frozenset({"BREAKDOWN", "MAINTENANCE", "MANUAL_BLOCK", "OUT_OF_SERVICE"})


# ---- helpers ---------------------------------------------------------------------------------
def local(ts: datetime, facility: FacilityFacts) -> datetime:
    return ts.astimezone(ZoneInfo(facility.timezone))


def active_rule(rules: Sequence[RuleFacts], rule_type: str, on: date) -> RuleFacts | None:
    """Active rule of a type effective on a date, bounds inclusive (latest effective_from wins).
    Unknown rule types are never looked up, so they are ignored (logged once at load)."""
    hits = [
        r for r in rules
        if r.rule_type == rule_type and r.active_flag
        and (r.effective_from is None or r.effective_from <= on)
        and (r.effective_to is None or on <= r.effective_to)
    ]
    return max(hits, key=lambda r: (r.effective_from or date.min, r.rule_id), default=None)


def effective_event_end(event: DockEventFacts, all_events: Sequence[DockEventFacts]) -> datetime | None:
    """End of a blocking event; None = still active.

    Semantics: a REOPENED event on the same dock ends an OPEN-ENDED blocking event
    (BREAKDOWN / MAINTENANCE / MANUAL_BLOCK with no event_end_ts) only if it starts STRICTLY after
    that block started (a REOPENED at the same instant or earlier does not cancel it: fail closed).
    The earliest such REOPENED wins. Finite-ended events keep their stated end; CAPACITY_REDUCTION
    is never ended by REOPENED."""
    end = event.event_end_ts
    if end is not None or event.event_type not in BLOCKING_EVENTS:
        return end
    later = [o.event_start_ts for o in all_events
             if o.dock_id == event.dock_id and o.event_type == "REOPENED" and o.event_start_ts > event.event_start_ts]
    return min(later, default=None)


def _overlaps(ev_start: datetime, ev_end: datetime | None, start: datetime, end: datetime) -> bool:
    return ev_start < end and (ev_end is None or ev_end > start)


def _events_of(types: frozenset[str] | set[str], dock: DockFacts, slot: SlotFacts,
               events: Sequence[DockEventFacts]) -> list[DockEventFacts]:
    out = []
    for e in events:
        if e.dock_id != dock.dock_id or e.event_type not in types:
            continue
        if _overlaps(e.event_start_ts, effective_event_end(e, events), slot.slot_start_ts, slot.slot_end_ts):
            out.append(e)
    return out


# ---- rules -----------------------------------------------------------------------------------
def wrong_facility(expected_facility_id: str, slot: SlotFacts, facility: FacilityFacts) -> tuple[str, ...]:
    """The slot must be at the expected facility (shipment destination, or an explicit reroute
    target) and the facility facts passed in must be that facility's."""
    if slot.facility_id != expected_facility_id or slot.facility_id != facility.facility_id:
        return ("WRONG_FACILITY",)
    return ()


def facility_inactive(facility: FacilityFacts) -> tuple[str, ...]:
    return ("FACILITY_INACTIVE",) if not facility.active_flag else ()


def _parse_int(v: str) -> int:
    return int(v.strip())


def invalid_rule_ids(rules: Sequence[RuleFacts], on: date) -> tuple[str, ...]:
    """Rule ids (active on `on`) whose value cannot be parsed. Fail closed: the engine turns any
    into a hard RULE_CONFIG_INVALID, and each is logged at ERROR."""
    bad = []
    for rule_type, parse in (("HEAVY_DOCK_REQUIRED_KG", _parse_int), ("LAST_NEW_START_TIME", time.fromisoformat)):
        rule = active_rule(rules, rule_type, on)
        if rule is None:
            continue
        try:
            parse(rule.rule_value)
        except ValueError:
            log.error("facility rule %s (%s) has an invalid value %r", rule.rule_id, rule.rule_type, rule.rule_value)
            bad.append(rule.rule_id)
    return tuple(bad)


def load_details_missing(shipment: ShipmentFacts) -> tuple[str, ...]:
    """Planning orders may lack load details / driver (migration 0003): hard, never a crash."""
    out = []
    if (shipment.load_weight_kg is None or shipment.required_dock_type is None
            or shipment.temperature_control_required is None or shipment.expected_unload_min is None):
        out.append("LOAD_DETAILS_MISSING")
    if shipment.driver_id is None:
        out.append("DRIVER_NOT_ASSIGNED")
    return tuple(out)


def dock_type_mismatch(shipment: ShipmentFacts, dock: DockFacts) -> tuple[str, ...]:
    req = shipment.required_dock_type
    if req is None or req == "ANY":
        return ()
    return ("DOCK_TYPE_MISMATCH",) if req != dock.dock_type else ()


def reefer_required(shipment: ShipmentFacts, dock: DockFacts) -> tuple[str, ...]:
    # Physical constraint, applied whether or not RULE003 (REEFER_DOCK_REQUIRED) is on file.
    if shipment.temperature_control_required and not dock.supports_refrigerated:
        return ("REEFER_REQUIRED",)
    return ()


def heavy_dock_required(shipment: ShipmentFacts, dock: DockFacts, rules: Sequence[RuleFacts], on: date) -> tuple[str, ...]:
    rule = active_rule(rules, "HEAVY_DOCK_REQUIRED_KG", on)
    if rule is None or shipment.load_weight_kg is None:
        return ()
    try:
        limit = _parse_int(rule.rule_value)
    except ValueError:
        return ()  # reported by invalid_rule_ids
    return ("HEAVY_DOCK_REQUIRED",) if shipment.load_weight_kg > limit and dock.dock_type != "HEAVY" else ()


def overweight_for_dock(shipment: ShipmentFacts, dock: DockFacts) -> tuple[str, ...]:
    # Q4: load weight vs dock max (no gross vehicle weight in the data).
    if shipment.load_weight_kg is not None and shipment.load_weight_kg > dock.max_vehicle_weight_kg:
        return ("OVERWEIGHT_FOR_DOCK",)
    return ()


def truck_unfit(shipment: ShipmentFacts, vehicle: VehicleFacts | None) -> tuple[str, ...]:
    if vehicle is None:
        return ("TRUCK_UNFIT",)
    if not vehicle.active_flag:
        return ("TRUCK_UNFIT",)
    if shipment.load_weight_kg is not None and vehicle.capacity_kg < shipment.load_weight_kg:
        return ("TRUCK_UNFIT",)
    if shipment.temperature_control_required and not vehicle.refrigeration_capable:
        return ("TRUCK_UNFIT",)
    return ()


def dock_not_active(dock: DockFacts) -> tuple[str, ...]:
    return ("DOCK_NOT_ACTIVE",) if dock.dock_status != "ACTIVE" else ()


def slot_not_open(slot: SlotFacts) -> tuple[str, ...]:
    return ("SLOT_NOT_OPEN",) if slot.slot_status != "OPEN" else ()


def dock_event_blocks(dock: DockFacts, slot: SlotFacts, events: Sequence[DockEventFacts]) -> tuple[str, ...]:
    return ("DOCK_EVENT_BLOCKS",) if _events_of(BLOCKING_EVENTS, dock, slot, events) else ()


def capacity_reduced(dock: DockFacts, slot: SlotFacts, events: Sequence[DockEventFacts]) -> tuple[str, ...]:
    return ("CAPACITY_REDUCED",) if _events_of({"CAPACITY_REDUCTION"}, dock, slot, events) else ()


def outside_operating_hours(slot: SlotFacts, facility: FacilityFacts) -> tuple[str, ...]:
    t = local(slot.slot_start_ts, facility).time()
    return ("OUTSIDE_OPERATING_HOURS",) if t < facility.open_time or t >= facility.close_time else ()


def required_minutes(shipment: ShipmentFacts, mode: str, buffer_min: int) -> int | None:
    """Minutes a booking must span. WITHIN_SLOT (default, user answer to Q1): unload + turnover buffer.
    START_WINDOW (legacy option): the unload may overrun the slot, so one slot is enough (0). None = unknown."""
    if shipment.expected_unload_min is None:
        return None
    return shipment.expected_unload_min + buffer_min if mode == "WITHIN_SLOT" else 0


def unload_past_close(shipment: ShipmentFacts, slot: SlotFacts, facility: FacilityFacts,
                      mode: str = "WITHIN_SLOT", buffer_min: int = 0) -> tuple[str, ...]:
    """`slot` is the run span. WITHIN_SLOT: the run (which holds unload + buffer) must end by close.
    START_WINDOW: the unload (start + unload minutes) must end by close."""
    need = required_minutes(shipment, mode, buffer_min)
    if need is None:
        return ()
    start = local(slot.slot_start_ts, facility)
    close = datetime.combine(start.date(), facility.close_time, tzinfo=start.tzinfo)
    if mode == "WITHIN_SLOT":
        end = slot.slot_end_ts
    else:
        end = slot.slot_start_ts + timedelta(minutes=shipment.expected_unload_min)
    return ("UNLOAD_PAST_CLOSE",) if end > close else ()


def unload_exceeds_slot(shipment: ShipmentFacts, slot: SlotFacts, mode: str = "WITHIN_SLOT",
                        buffer_min: int = 0) -> bool:
    """True when the run span is shorter than what the booking needs. Severity (warning / hard) is the engine's
    call from settings.unload_fit_mode. WITHIN_SLOT compares unload + buffer; START_WINDOW compares the unload."""
    if shipment.expected_unload_min is None:
        return False
    need = shipment.expected_unload_min + (buffer_min if mode == "WITHIN_SLOT" else 0)
    return timedelta(minutes=need) > slot.slot_end_ts - slot.slot_start_ts


def after_last_new_start(slot: SlotFacts, facility: FacilityFacts, rules: Sequence[RuleFacts]) -> bool:
    start = local(slot.slot_start_ts, facility)
    rule = active_rule(rules, "LAST_NEW_START_TIME", start.date())
    if rule is None:
        return False
    try:
        limit = time.fromisoformat(rule.rule_value)
    except ValueError:
        return False  # reported by invalid_rule_ids
    return start.time() > limit  # the limit itself (21:00) is allowed


def eta_too_late(eta_latest: datetime, slot: SlotFacts, buffer_min: int) -> tuple[str, ...]:
    return ("ETA_TOO_LATE",) if eta_latest + timedelta(minutes=buffer_min) > slot.slot_start_ts else ()


def slot_in_past(slot: SlotFacts, now: datetime) -> tuple[str, ...]:
    return ("SLOT_IN_PAST",) if slot.slot_start_ts < now else ()


def eta_low_confidence(confidence: str) -> tuple[str, ...]:
    return ("ETA_LOW_CONFIDENCE",) if confidence == "LOW" else ()
