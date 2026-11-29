"""Shared builders for B3 tests: real rows from the seeded test DB."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from setuhaul.config import Settings
from setuhaul.eta.service import EtaEstimate, estimate_eta
from setuhaul.feasibility.engine import FeasibilityResult, check_slot
from setuhaul.feasibility.facts import FactsBundle, SlotFacts, load_facts, load_slots

IST = timezone(timedelta(hours=5, minutes=30))
DAY = datetime(2026, 8, 4, 0, 0, tzinfo=IST)


def at(hhmm: str, day: int = 4) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 8, day, h, m, tzinfo=IST)


EARLY_NOW = at("07:00")


def bundle(conn, sid: str) -> FactsBundle:
    b = load_facts(conn, sid)
    assert b is not None
    return b


def slot_at(conn, facility_id: str, dock_id: str, hhmm: str) -> SlotFacts:
    s = [x for x in load_slots(conn, facility_id, DAY, DAY + timedelta(days=1))
         if x.dock_id == dock_id and x.slot_start_ts == at(hhmm)]
    assert len(s) == 1, (dock_id, hhmm, s)
    return s[0]


def generous_eta(now=EARLY_NOW) -> EtaEstimate:
    """ETA that never trips ETA_TOO_LATE, so a test isolates one rule."""
    return EtaEstimate(point=now, earliest=now, latest=now, confidence="HIGH", source="ORIGINAL_PLAN")


def run(b: FactsBundle, slot: SlotFacts, *, now=EARLY_NOW, eta=None, settings=None, shipment=None,
        vehicle="keep", dock=None, events=None, rules=None, facility=None,
        target_facility_id=None) -> FeasibilityResult:
    settings = settings or Settings()
    return check_slot(
        shipment=shipment or b.shipment,
        vehicle=b.vehicle if vehicle == "keep" else vehicle,
        facility=facility or b.facility,
        rules=b.rules if rules is None else rules,
        dock=dock or b.docks[slot.dock_id],
        slot=slot,
        dock_events=b.dock_events if events is None else events,
        eta=eta or generous_eta(now),
        now=now,
        settings=settings,
        target_facility_id=target_facility_id,
    )
