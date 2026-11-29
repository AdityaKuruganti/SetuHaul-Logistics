"""Cheap per-slot re-check for B4 (call after locking the slot). Read-only: reloads the slot, its
dock and that dock's events fresh, then runs the pure engine."""
from __future__ import annotations

from datetime import datetime
from typing import Sequence

from sqlalchemy import Connection

from setuhaul.config import Settings
from setuhaul.eta.service import EtaEstimate
from setuhaul.feasibility.engine import FeasibilityResult, check_run, check_slot
from setuhaul.feasibility.facts import (
    FacilityContext, FactsBundle, load_dock, load_dock_events, load_slot,
)


def recheck_slot(
    conn: Connection,
    bundle: FactsBundle,
    slot_id: str,
    eta: EtaEstimate,
    now: datetime,
    settings: Settings,
    *,
    target_facility: FacilityContext | None = None,
) -> FeasibilityResult:
    """Re-check one slot with fresh slot/dock/dock-event rows. Facility, rules and ETA come from
    the caller's bundle (stable within a transaction). For a reroute pass `target_facility`
    (from `load_facility_facts`); otherwise the slot must be at the shipment's destination."""
    slot = load_slot(conn, slot_id)
    if slot is None:
        return FeasibilityResult(False, False, ("SLOT_NOT_FOUND",), ())
    dock = load_dock(conn, slot.dock_id)
    if dock is None:
        return FeasibilityResult(False, False, ("DOCK_NOT_FOUND",), ())
    facility = target_facility.facility if target_facility else bundle.facility
    rules = target_facility.rules if target_facility else bundle.rules
    events = load_dock_events(conn, slot.facility_id, since=slot.slot_start_ts, until=slot.slot_end_ts,
                              dock_id=slot.dock_id)
    return check_slot(
        shipment=bundle.shipment, vehicle=bundle.vehicle, facility=facility, rules=rules, dock=dock,
        slot=slot, dock_events=events, eta=eta, now=now, settings=settings,
        target_facility_id=target_facility.facility.facility_id if target_facility else None,
    )


def recheck_run(
    conn: Connection,
    bundle: FactsBundle,
    slot_ids: Sequence[str],
    eta: EtaEstimate,
    now: datetime,
    settings: Settings,
    *,
    target_facility: FacilityContext | None = None,
) -> FeasibilityResult:
    """Re-check a whole run (slot ids in time order) after the caller locked its slots: every slot, the dock
    and the dock events over the run span are reloaded fresh; then `check_run`."""
    slots = []
    for sid in slot_ids:
        slot = load_slot(conn, sid)
        if slot is None:
            return FeasibilityResult(False, False, ("SLOT_NOT_FOUND",), ())
        slots.append(slot)
    if not slots:
        return FeasibilityResult(False, False, ("RUN_EMPTY",), ())
    dock = load_dock(conn, slots[0].dock_id)
    if dock is None:
        return FeasibilityResult(False, False, ("DOCK_NOT_FOUND",), ())
    facility = target_facility.facility if target_facility else bundle.facility
    rules = target_facility.rules if target_facility else bundle.rules
    events = load_dock_events(conn, slots[0].facility_id, since=slots[0].slot_start_ts, until=slots[-1].slot_end_ts,
                              dock_id=slots[0].dock_id)
    return check_run(
        shipment=bundle.shipment, vehicle=bundle.vehicle, facility=facility, rules=rules, dock=dock, slots=slots,
        dock_events=events, eta=eta, now=now, settings=settings,
        target_facility_id=target_facility.facility.facility_id if target_facility else None,
    )
