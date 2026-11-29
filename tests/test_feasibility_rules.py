"""B3 rule tests: table-driven, one pass and one fail per rule, on real seeded rows."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta, timezone

import pytest

from setuhaul.config import Settings
from setuhaul.eta.service import EtaEstimate, estimate_eta
from setuhaul.feasibility.engine import evaluate_slots
from setuhaul.feasibility.facts import DockEventFacts, RuleFacts, load_slots
from tests.feasibility_helpers import at, bundle, generous_eta, run, slot_at

JAI, GGN = "FAC-JAI-01", "FAC-GGN-01"


def jai(conn, dock, hhmm):
    return slot_at(conn, JAI, f"DOCK-JAI-{dock}", hhmm)


def shifted(slot, start, minutes=60):
    return replace(slot, slot_start_ts=at(start), slot_end_ts=at(start) + timedelta(minutes=minutes))


def replace_rule(rules, target, **changes):
    return tuple(replace(r, **changes) if r is target else r for r in rules)


# (id, shipment, dock, start, code, expected_present)
HARD_CASES = [
    # DOCK_TYPE_MISMATCH / REEFER_REQUIRED: SHP1010 reefer vs D5 (pass) / D1 (fail)
    ("type-fail", "SHP1010", "D1", "11:00", "DOCK_TYPE_MISMATCH", True),
    ("type-pass", "SHP1010", "D5", "11:00", "DOCK_TYPE_MISMATCH", False),
    ("reefer-fail", "SHP1010", "D1", "11:00", "REEFER_REQUIRED", True),
    ("reefer-pass", "SHP1010", "D5", "11:00", "REEFER_REQUIRED", False),
    # HEAVY_DOCK_REQUIRED (RULE004, 25 000 kg)
    ("heavy-fail-1011", "SHP1011", "D2", "11:00", "HEAVY_DOCK_REQUIRED", True),
    ("heavy-pass-1011", "SHP1011", "D6", "11:00", "HEAVY_DOCK_REQUIRED", False),
    ("heavy-fail-1016", "SHP1016", "D4", "11:00", "HEAVY_DOCK_REQUIRED", True),
    ("heavy-pass-1016", "SHP1016", "D6", "11:00", "HEAVY_DOCK_REQUIRED", False),
    # OVERWEIGHT_FOR_DOCK: SHP1005 20 500 kg vs D1 (20 000) / D2 (25 000)
    ("weight-fail", "SHP1005", "D1", "11:00", "OVERWEIGHT_FOR_DOCK", True),
    ("weight-pass", "SHP1005", "D2", "11:00", "OVERWEIGHT_FOR_DOCK", False),
    # DOCK_EVENT_BLOCKS: DEVT001 D3 breakdown 09:15-13:00 (a 13:00 slot is clear: end is exclusive)
    ("breakdown-fail", "SHP1005", "D3", "09:00", "DOCK_EVENT_BLOCKS", True),
    ("breakdown-pass-after", "SHP1005", "D3", "13:00", "DOCK_EVENT_BLOCKS", False),
    ("breakdown-pass-before", "SHP1005", "D3", "08:00", "DOCK_EVENT_BLOCKS", False),
    # DEVT002 D5 maintenance 18:00-22:00
    ("maint-fail", "SHP1015", "D5", "19:00", "DOCK_EVENT_BLOCKS", True),
    ("maint-pass", "SHP1015", "D5", "17:00", "DOCK_EVENT_BLOCKS", False),
    # SLOT_NOT_OPEN: SLOT-JAI-031 is a seeded BLOCKED slot
    ("slot-blocked", "SHP1003", "D3", "10:00", "SLOT_NOT_OPEN", True),
    ("slot-open", "SHP1003", "D3", "14:00", "SLOT_NOT_OPEN", False),
]


@pytest.mark.parametrize("name,sid,dock,start,code,present", HARD_CASES, ids=[c[0] for c in HARD_CASES])
def test_hard_rule_table(conn, name, sid, dock, start, code, present):
    res = run(bundle(conn, sid), jai(conn, dock, start))
    assert (code in res.reasons) is present
    if present:
        assert not res.feasible


def test_wrong_facility(conn):
    ggn = bundle(conn, "SHP1021")  # destination Gurugram
    jai_dock = bundle(conn, "SHP1003").docks["DOCK-JAI-D1"]
    fail = run(ggn, jai(conn, "D1", "11:00"), dock=jai_dock)
    assert "WRONG_FACILITY" in fail.reasons and not fail.feasible
    ok = run(ggn, slot_at(conn, GGN, "DOCK-GGN-D1", "11:00"))
    assert "WRONG_FACILITY" not in ok.reasons


def test_truck_unfit(conn):
    b = bundle(conn, "SHP1010")
    slot = jai(conn, "D5", "11:00")
    assert "TRUCK_UNFIT" not in run(b, slot).reasons  # VEH010: reefer, 18 000 >= 16 000
    for v in (replace(b.vehicle, active_flag=False), replace(b.vehicle, capacity_kg=15000),
              replace(b.vehicle, refrigeration_capable=False), None):
        assert "TRUCK_UNFIT" in run(b, slot, vehicle=v).reasons


def test_dock_not_active(conn):
    b = bundle(conn, "SHP1003")
    slot = jai(conn, "D1", "11:00")
    assert "DOCK_NOT_ACTIVE" not in run(b, slot).reasons
    for status in ("MAINTENANCE", "OUT_OF_SERVICE", "INACTIVE"):
        assert "DOCK_NOT_ACTIVE" in run(b, slot, dock=replace(b.docks[slot.dock_id], dock_status=status)).reasons


def test_dock_event_open_ended_and_reopened(conn):
    b = bundle(conn, "SHP1003")
    slot = jai(conn, "D1", "11:00")
    d1 = slot.dock_id
    open_ended = DockEventFacts("X1", d1, "MANUAL_BLOCK", at("10:00"), None)
    assert "DOCK_EVENT_BLOCKS" in run(b, slot, events=(open_ended,)).reasons
    reopened = DockEventFacts("X2", d1, "REOPENED", at("10:30"), None)
    assert "DOCK_EVENT_BLOCKS" not in run(b, slot, events=(open_ended, reopened)).reasons
    late = DockEventFacts("X3", d1, "REOPENED", at("11:30"), None)  # reopened mid-slot: still blocked
    assert "DOCK_EVENT_BLOCKS" in run(b, slot, events=(open_ended, late)).reasons
    other = DockEventFacts("X4", "DOCK-JAI-D2", "BREAKDOWN", at("10:00"), None)  # other dock: irrelevant
    assert "DOCK_EVENT_BLOCKS" not in run(b, slot, events=(other,)).reasons


@pytest.mark.parametrize("dock,start,expected", [("D2", "08:00", True), ("D2", "10:00", False), ("D1", "08:00", False)])
def test_capacity_reduced_warning(conn, dock, start, expected):
    # DEVT003: D2 capacity reduction 08:00-09:20 -> warning, never a hard reason
    res = run(bundle(conn, "SHP1003"), jai(conn, dock, start), now=at("06:30"))
    assert ("CAPACITY_REDUCED" in res.warnings) is expected
    assert "CAPACITY_REDUCED" not in res.reasons


@pytest.mark.parametrize("start,expected", [("05:30", True), ("06:00", False), ("21:30", False), ("22:00", True), ("22:30", True)])
def test_operating_hours_jaipur(conn, start, expected):
    slot = shifted(jai(conn, "D1", "11:00"), start)
    assert ("OUTSIDE_OPERATING_HOURS" in run(bundle(conn, "SHP1003"), slot, now=at("04:00")).reasons) is expected


def test_operating_hours_read_in_facility_timezone(conn):
    slot = jai(conn, "D1", "11:00")  # 11:00 IST == 05:30 UTC; naive UTC reading would say "before 06:00"
    utc_slot = replace(slot, slot_start_ts=slot.slot_start_ts.astimezone(timezone.utc))
    assert "OUTSIDE_OPERATING_HOURS" not in run(bundle(conn, "SHP1003"), utc_slot).reasons


@pytest.mark.parametrize("sid,start,expected", [
    ("SHP1005", "20:45", False),  # 75 min -> 22:00 exactly: allowed
    ("SHP1005", "20:46", True),   # 22:01
    ("SHP1003", "21:15", False),  # 45 min -> 22:00
    ("SHP1003", "21:16", True),
])
def test_unload_past_close_jaipur_start_window_mode(conn, sid, start, expected):
    """Legacy START_WINDOW reading: the unload (start + minutes) must end by close."""
    slot = shifted(jai(conn, "D1", "11:00"), start)
    res = run(bundle(conn, sid), slot, now=at("04:00"), settings=Settings(unload_fit_mode="START_WINDOW"))
    assert ("UNLOAD_PAST_CLOSE" in res.reasons) is expected


@pytest.mark.parametrize("start,expected", [("20:59", False), ("21:00", False), ("21:01", True)])
def test_run_end_must_not_pass_close_within_slot_mode(conn, start, expected):
    """B4.1: UNLOAD_PAST_CLOSE is run end > close (a 60-minute run starting 21:00 ends exactly at 22:00)."""
    slot = shifted(jai(conn, "D1", "11:00"), start)
    res = run(bundle(conn, "SHP1003"), slot, now=at("04:00"))
    assert ("UNLOAD_PAST_CLOSE" in res.reasons) is expected


def test_close_time_gurugram_differs(conn):
    b = bundle(conn, "SHP1021")  # 45 min unload; Gurugram closes 21:00
    base = slot_at(conn, GGN, "DOCK-GGN-D1", "11:00")
    sw = Settings(unload_fit_mode="START_WINDOW")
    assert "UNLOAD_PAST_CLOSE" not in run(b, shifted(base, "20:15"), now=at("04:00"), settings=sw).reasons
    assert "UNLOAD_PAST_CLOSE" in run(b, shifted(base, "20:30"), now=at("04:00"), settings=sw).reasons
    # inside-the-slot rule: the 60-minute run must end by 21:00
    assert "UNLOAD_PAST_CLOSE" not in run(b, shifted(base, "20:00"), now=at("04:00")).reasons
    assert "UNLOAD_PAST_CLOSE" in run(b, shifted(base, "20:01"), now=at("04:00")).reasons
    assert "OUTSIDE_OPERATING_HOURS" in run(b, shifted(base, "06:30"), now=at("04:00")).reasons  # opens 07:00


def test_unload_exceeds_slot_modes(conn):
    b = bundle(conn, "SHP1005")  # 75 min unload into a 60 min slot (Q1)
    slot = jai(conn, "D2", "11:00")
    sw = run(b, slot, settings=Settings(unload_fit_mode="START_WINDOW"))
    assert "UNLOAD_EXCEEDS_SLOT" in sw.warnings and "UNLOAD_EXCEEDS_SLOT" not in sw.reasons and sw.feasible
    strict = run(b, slot, settings=Settings(unload_fit_mode="WITHIN_SLOT"))
    assert "UNLOAD_EXCEEDS_SLOT" in strict.reasons and not strict.feasible
    strict_cfg = Settings(unload_fit_mode="WITHIN_SLOT")  # the default since B4.1: unload + 5 min buffer must fit
    heavy = run(bundle(conn, "SHP1011"), jai(conn, "D6", "11:00"), settings=strict_cfg)  # 90 + 5 > the 90-min slot
    assert "UNLOAD_EXCEEDS_SLOT" in heavy.reasons
    assert run(bundle(conn, "SHP1003"), jai(conn, "D1", "11:00"), settings=strict_cfg).feasible  # 45 + 5 <= 60
    assert Settings().unload_fit_mode == "WITHIN_SLOT"


def test_turnover_buffer_boundary(conn):
    """Unload + buffer must fit: 55 min fits a 60-min slot with the 5-min buffer, 56 does not."""
    slot = jai(conn, "D1", "11:00")
    b = bundle(conn, "SHP1003")
    assert "UNLOAD_EXCEEDS_SLOT" not in run(replace(b, shipment=replace(b.shipment, expected_unload_min=55)), slot).reasons
    assert "UNLOAD_EXCEEDS_SLOT" in run(replace(b, shipment=replace(b.shipment, expected_unload_min=56)), slot).reasons
    assert "UNLOAD_EXCEEDS_SLOT" not in run(replace(b, shipment=replace(b.shipment, expected_unload_min=56)), slot,
                                            settings=Settings(dock_turnover_buffer_min=4)).reasons


@pytest.mark.parametrize("start,approval", [("20:45", False), ("21:00", False), ("21:01", True), ("21:30", True)])
def test_after_last_new_start_jaipur(conn, start, approval):
    slot = shifted(jai(conn, "D1", "11:00"), start)
    res = run(bundle(conn, "SHP1020"), slot, now=at("04:00"))
    assert res.needs_manual_approval is approval
    assert ("AFTER_LAST_NEW_START" in res.warnings) is approval
    assert "AFTER_LAST_NEW_START" not in res.reasons


def test_last_new_start_rule_scope_and_dates(conn):
    b = bundle(conn, "SHP1020")
    slot = shifted(jai(conn, "D1", "11:00"), "21:30")
    r005 = next(r for r in b.rules if r.rule_type == "LAST_NEW_START_TIME")
    assert run(b, slot, now=at("04:00")).needs_manual_approval
    off = replace_rule(b.rules, r005, active_flag=False)
    assert not run(b, slot, now=at("04:00"), rules=off).needs_manual_approval
    expired = replace_rule(b.rules, r005, effective_to=at("00:00").date() - timedelta(days=1))
    assert not run(b, slot, now=at("04:00"), rules=expired).needs_manual_approval
    future = replace_rule(b.rules, r005, effective_from=at("00:00").date() + timedelta(days=1))
    assert not run(b, slot, now=at("04:00"), rules=future).needs_manual_approval


def test_gurugram_has_no_heavy_or_last_start_rule(conn):
    ggn = bundle(conn, "SHP1021")
    ggn_slot = slot_at(conn, GGN, "DOCK-GGN-D1", "11:00")
    assert not run(ggn, shifted(ggn_slot, "20:00"), now=at("04:00")).needs_manual_approval
    big = replace(ggn.shipment, load_weight_kg=21500)
    big_truck = replace(ggn.vehicle, capacity_kg=30000)
    assert "HEAVY_DOCK_REQUIRED" not in run(ggn, ggn_slot, shipment=big, vehicle=big_truck).reasons
    jb = bundle(conn, "SHP1005")
    big_j = replace(jb.shipment, load_weight_kg=26000)
    assert "HEAVY_DOCK_REQUIRED" in run(jb, jai(conn, "D4", "11:00"), shipment=big_j).reasons
    exactly = replace(jb.shipment, load_weight_kg=25000)  # strictly greater than the limit
    assert "HEAVY_DOCK_REQUIRED" not in run(jb, jai(conn, "D4", "11:00"), shipment=exactly).reasons


def test_unknown_rule_type_ignored(conn):
    b = bundle(conn, "SHP1003")
    weird = RuleFacts("RULEX", JAI, "SOMETHING_NEW", "42", None, None, True)
    assert run(b, jai(conn, "D1", "11:00"), rules=b.rules + (weird,)).feasible


@pytest.mark.parametrize("latest,expected", [("10:50", False), ("10:51", True), ("11:30", True)])
def test_eta_too_late(conn, latest, expected):
    eta = EtaEstimate(at(latest), at(latest), at(latest), "HIGH", "DRIVER_DECLARED")
    res = run(bundle(conn, "SHP1003"), jai(conn, "D1", "11:00"), eta=eta)  # 10 min buffer
    assert ("ETA_TOO_LATE" in res.reasons) is expected


def test_eta_buffer_is_configurable(conn):
    b = bundle(conn, "SHP1003")
    slot = jai(conn, "D1", "11:00")
    eta = EtaEstimate(at("10:55"), at("10:55"), at("10:55"), "HIGH", "DRIVER_DECLARED")
    assert "ETA_TOO_LATE" in run(b, slot, eta=eta).reasons
    assert "ETA_TOO_LATE" not in run(b, slot, eta=eta, settings=Settings(arrive_by_buffer_min=5)).reasons


@pytest.mark.parametrize("now,expected", [("10:59", False), ("11:00", False), ("11:01", True)])
def test_slot_in_past(conn, now, expected):
    res = run(bundle(conn, "SHP1003"), jai(conn, "D1", "11:00"), now=at(now), eta=generous_eta(at("06:00")))
    assert ("SLOT_IN_PAST" in res.reasons) is expected


def test_eta_low_confidence_warning(conn):
    b = bundle(conn, "SHP1003")  # 45 min unload fits a 60-min slot with the buffer
    slot = jai(conn, "D1", "14:00")
    low = EtaEstimate(at("11:00"), at("10:30"), at("11:30"), "LOW", "DRIVER_DECLARED")
    assert "ETA_LOW_CONFIDENCE" in run(b, slot, eta=low).warnings
    assert run(b, slot, eta=low).feasible
    assert "ETA_LOW_CONFIDENCE" not in run(b, slot, eta=replace(low, confidence="HIGH")).warnings


def test_missing_order_details_return_reasons_not_crash(conn):
    b = bundle(conn, "SHP1003")
    blank = replace(b.shipment, driver_id=None, vehicle_id=None, load_weight_kg=None, required_dock_type=None,
                    temperature_control_required=None, expected_unload_min=None)
    res = run(b, jai(conn, "D1", "11:00"), shipment=blank, vehicle=None)
    assert not res.feasible
    assert {"LOAD_DETAILS_MISSING", "DRIVER_NOT_ASSIGNED", "TRUCK_UNFIT"} <= set(res.reasons)


def test_reefer_no_feasible_slot_after_maintenance(conn):
    """Data guide 'No feasible slot': SHP1015 (reefer, declared ETA 18:30, D5 maintenance 18:00-22:00)."""
    b = bundle(conn, "SHP1015")
    now = at("16:30")
    eta = estimate_eta(b.shipment, b.eta_updates, now, Settings())
    slots = load_slots(conn, JAI, at("00:00"), at("23:59"))
    results = evaluate_slots(shipment=b.shipment, vehicle=b.vehicle, facility=b.facility, rules=b.rules, docks=b.docks,
                              slots=slots, dock_events=b.dock_events, eta=eta, now=now, settings=Settings())
    assert len(results) == len(slots) and results
    assert not any(r.feasible for _, r in results)
    keys = [(s.slot_start_ts, s.dock_id, s.slot_id) for s, _ in results]
    assert keys == sorted(keys)  # deterministic order
    d5_after_eta = [r for s, r in results if s.dock_id == "DOCK-JAI-D5" and s.slot_start_ts >= at("18:30")]
    assert d5_after_eta and all("DOCK_EVENT_BLOCKS" in r.reasons for r in d5_after_eta)
