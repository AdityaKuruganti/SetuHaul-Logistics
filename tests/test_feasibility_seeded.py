"""B3: feasibility of every seeded current appointment (data for ops) + read-only guarantee."""
from __future__ import annotations

import pytest
from sqlalchemy import bindparam, text

from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.engine import check_slot
from setuhaul.feasibility.facts import FacilityNotFound, ShipmentNotFound, SlotFacts, load_facts, load_slots
from tests.conftest import SEED_CLOCK_START
from tests.feasibility_helpers import at, bundle

ACTIVE = ("PENDING_CONFIRMATION", "CONFIRMED", "IN_PROGRESS")


def seeded_report(conn, now=SEED_CLOCK_START, settings=None):
    settings = settings or Settings(unload_fit_mode="START_WINDOW")  # the pre-B4.1 reading of the seed
    rows = conn.execute(text("""
        SELECT a.shipment_id, a.appointment_status, sl.slot_id
        FROM appointments a JOIN appointment_slots sl USING (slot_id)
        WHERE a.is_current AND a.appointment_status IN :st ORDER BY a.shipment_id"""
    ).bindparams(bindparam("st", expanding=True)), {"st": list(ACTIVE)}).all()
    report = {}
    for sid, status, slot_id in rows:
        b = bundle(conn, sid)
        s = conn.execute(text("""SELECT slot_id, facility_id, dock_id, slot_start_ts, slot_end_ts, slot_status
                                 FROM appointment_slots WHERE slot_id = :i"""), {"i": slot_id}).mappings().one()
        slot = SlotFacts(**s)
        eta = estimate_eta(b.shipment, b.eta_updates, now, settings)
        report[sid] = (status, slot_id, check_slot(
            shipment=b.shipment, vehicle=b.vehicle, facility=b.facility, rules=b.rules,
            dock=b.docks[slot.dock_id], slot=slot, dock_events=b.dock_events, eta=eta, now=now, settings=settings))
    return report


def test_seeded_current_appointments_report(conn, capsys):
    report = seeded_report(conn)
    with capsys.disabled():
        print("\nSEEDED CURRENT APPOINTMENTS (now = 2026-08-04 08:00 IST)")
        for sid, (status, slot_id, r) in report.items():
            print(f"  {sid} {status:21} {slot_id}  feasible={r.feasible!s:5} reasons={list(r.reasons)} warnings={list(r.warnings)}")
    assert len(report) == 14
    # data guide: SHP1005 on D3 hits the DEVT001 breakdown (and is over D3's 20 000 kg)
    assert {"DOCK_EVENT_BLOCKS", "OVERWEIGHT_FOR_DOCK"} <= set(report["SHP1005"][2].reasons)
    # SHP1015: confirmed on D5 17:00 but declared ETA is 18:30
    assert "ETA_TOO_LATE" in report["SHP1015"][2].reasons
    # SHP1014 (21 000 kg) sits on D1 (20 000 kg max)
    assert "OVERWEIGHT_FOR_DOCK" in report["SHP1014"][2].reasons
    # the only seeded booking with no hard reason today (others fail the 10-min arrive-by buffer)
    assert [sid for sid, (_, _, r) in report.items() if r.feasible] == ["SHP1003"]
    # seeded structural conflicts other than ETA: only the three above
    non_eta = {sid for sid, (_, _, r) in report.items() if set(r.reasons) - {"ETA_TOO_LATE"}}
    assert non_eta == {"SHP1005", "SHP1014"}
    # Q1: the 70-75 min loads in 60-min slots are warnings, not rejections, in START_WINDOW mode
    assert "UNLOAD_EXCEEDS_SLOT" in report["SHP1009"][2].warnings
    assert "UNLOAD_EXCEEDS_SLOT" not in report["SHP1009"][2].reasons


def test_seeded_report_under_the_inside_the_slot_rule(conn):
    """B4.1 (Q1 answered): unload + 5 min buffer must fit the slot, so the long loads in 60-minute slots fail."""
    report = seeded_report(conn, settings=Settings())  # default WITHIN_SLOT
    for sid in ("SHP1005", "SHP1009", "SHP1014"):
        assert "UNLOAD_EXCEEDS_SLOT" in report[sid][2].reasons, sid
    assert "UNLOAD_EXCEEDS_SLOT" not in report["SHP1003"][2].reasons  # 45 + 5 fits 60


def test_loaders_never_write(conn):
    conn.execute(text("SET TRANSACTION READ ONLY"))  # any write below would raise
    def counts():
        return conn.execute(text(
            "SELECT (SELECT count(*) FROM appointments), (SELECT count(*) FROM appointment_slots),"
            " (SELECT count(*) FROM shipments), (SELECT count(*) FROM eta_updates),"
            " (SELECT count(*) FROM dock_status_events)")).one()
    before = counts()
    assert load_facts(conn, "SHP1005").shipment.shipment_id == "SHP1005"
    load_slots(conn, "FAC-JAI-01", at("00:00"), at("23:59"))
    assert counts() == before


def test_load_facts_distinguishes_missing_shipment_and_facility(conn):
    with pytest.raises(ShipmentNotFound):
        load_facts(conn, "NOPE")
    from setuhaul.feasibility.facts import load_facility_facts
    with pytest.raises(FacilityNotFound):
        load_facility_facts(conn, "FAC-NOPE")
