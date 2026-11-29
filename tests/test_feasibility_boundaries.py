"""B3 boundary / semantics tests (added after mutation testing) and the B4-facing API."""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.engine import evaluate_slots
from setuhaul.feasibility.facts import (
    DockEventFacts, EtaUpdateFacts, RuleFacts, load_dock_events, load_facility_facts, load_rules, load_slot,
)
from setuhaul.feasibility.recheck import recheck_slot
from setuhaul.feasibility.rules import effective_event_end, invalid_rule_ids
from tests.feasibility_helpers import EARLY_NOW, at, bundle, generous_eta, run, slot_at

JAI, GGN = "FAC-JAI-01", "FAC-GGN-01"


def jai(conn, dock, hhmm):
    return slot_at(conn, JAI, f"DOCK-JAI-{dock}", hhmm)


def ev(i, dock, typ, start, end=None):
    return DockEventFacts(i, f"DOCK-JAI-{dock}", typ, at(start), at(end) if end else None)


# ---- dock type / weight / capacity boundaries ------------------------------------------------
@pytest.mark.parametrize("dock", ["D1", "D5", "D6"])
def test_any_dock_type_fits_standard_reefer_and_heavy_docks(conn, dock):
    b = bundle(conn, "SHP1003")
    any_ship = replace(b.shipment, required_dock_type="ANY")
    assert "DOCK_TYPE_MISMATCH" not in run(b, jai(conn, dock, "11:00"), shipment=any_ship).reasons


@pytest.mark.parametrize("req,dock,mismatch", [("REEFER", "D5", False), ("REEFER", "D1", True),
                                               ("HEAVY", "D6", False), ("HEAVY", "D1", True),
                                               ("STANDARD", "D1", False), ("STANDARD", "D6", True)])
def test_explicit_dock_type(conn, req, dock, mismatch):
    b = bundle(conn, "SHP1003")
    ship = replace(b.shipment, required_dock_type=req)
    assert ("DOCK_TYPE_MISMATCH" in run(b, jai(conn, dock, "11:00"), shipment=ship).reasons) is mismatch


def test_load_equal_to_dock_max_is_allowed(conn):
    b = bundle(conn, "SHP1003")
    truck = replace(b.vehicle, capacity_kg=30000)
    slot = jai(conn, "D1", "11:00")  # D1 max 20 000
    at_max = replace(b.shipment, load_weight_kg=20000)
    over = replace(b.shipment, load_weight_kg=20001)
    assert "OVERWEIGHT_FOR_DOCK" not in run(b, slot, shipment=at_max, vehicle=truck).reasons
    assert "OVERWEIGHT_FOR_DOCK" in run(b, slot, shipment=over, vehicle=truck).reasons


def test_truck_capacity_equal_to_load_is_allowed(conn):
    b = bundle(conn, "SHP1003")
    slot = jai(conn, "D1", "11:00")
    assert "TRUCK_UNFIT" not in run(b, slot, vehicle=replace(b.vehicle, capacity_kg=b.shipment.load_weight_kg)).reasons
    assert "TRUCK_UNFIT" in run(b, slot, vehicle=replace(b.vehicle, capacity_kg=b.shipment.load_weight_kg - 1)).reasons


def test_reefer_load_on_reefer_truck_and_non_reefer_truck(conn):
    b = bundle(conn, "SHP1010")
    slot = jai(conn, "D5", "11:00")
    assert "TRUCK_UNFIT" not in run(b, slot, vehicle=replace(b.vehicle, refrigeration_capable=True)).reasons
    assert "TRUCK_UNFIT" in run(b, slot, vehicle=replace(b.vehicle, refrigeration_capable=False)).reasons
    # a non-reefer load never needs a reefer truck
    plain = bundle(conn, "SHP1003")
    assert "TRUCK_UNFIT" not in run(plain, jai(conn, "D1", "11:00")).reasons


# ---- rule effective dates (inclusive) ---------------------------------------------------------
@pytest.mark.parametrize("frm,to,active", [
    ("2026-08-04", None, True), (None, "2026-08-04", True), ("2026-08-04", "2026-08-04", True),
    ("2026-08-05", None, False), (None, "2026-08-03", False),
])
def test_rule_effective_bounds_inclusive(conn, frm, to, active):
    from datetime import date
    b = bundle(conn, "SHP1020")
    r005 = next(r for r in b.rules if r.rule_type == "LAST_NEW_START_TIME")
    rule = replace(r005, effective_from=date.fromisoformat(frm) if frm else None,
                   effective_to=date.fromisoformat(to) if to else None)
    rules = tuple(rule if r is r005 else r for r in b.rules)
    slot = replace(jai(conn, "D1", "11:00"), slot_start_ts=at("21:30"), slot_end_ts=at("22:30"))
    assert run(b, slot, now=at("04:00"), rules=rules).needs_manual_approval is active


# ---- dock event semantics ---------------------------------------------------------------------
def test_event_touching_slot_edges_does_not_block(conn):
    b = bundle(conn, "SHP1003")
    slot = jai(conn, "D1", "11:00")  # 11:00-12:00
    assert "DOCK_EVENT_BLOCKS" not in run(b, slot, events=(ev("E", "D1", "BREAKDOWN", "12:00", "13:00"),)).reasons
    assert "DOCK_EVENT_BLOCKS" not in run(b, slot, events=(ev("E", "D1", "BREAKDOWN", "10:00", "11:00"),)).reasons
    assert "DOCK_EVENT_BLOCKS" in run(b, slot, events=(ev("E", "D1", "BREAKDOWN", "11:59", "13:00"),)).reasons


def test_reopened_before_a_later_block_does_not_cancel_it(conn):
    b = bundle(conn, "SHP1003")
    slot = jai(conn, "D1", "11:00")
    block = ev("B", "D1", "BREAKDOWN", "10:00")
    assert "DOCK_EVENT_BLOCKS" in run(b, slot, events=(ev("R", "D1", "REOPENED", "09:00"), block)).reasons
    # same instant: fail closed
    assert "DOCK_EVENT_BLOCKS" in run(b, slot, events=(ev("R", "D1", "REOPENED", "10:00"), block)).reasons
    # strictly later but before the slot: block ended
    assert "DOCK_EVENT_BLOCKS" not in run(b, slot, events=(ev("R", "D1", "REOPENED", "10:01"), block)).reasons


def test_reopened_only_ends_open_ended_blocks(conn):
    b = bundle(conn, "SHP1003")
    slot = jai(conn, "D1", "11:00")
    finite = ev("F", "D1", "BREAKDOWN", "10:00", "12:30")
    # REOPENED mid-block does not shorten a finite-ended event; nor does one after its end matter
    assert "DOCK_EVENT_BLOCKS" in run(b, slot, events=(finite, ev("R", "D1", "REOPENED", "10:30"))).reasons
    assert "DOCK_EVENT_BLOCKS" in run(b, slot, events=(finite, ev("R", "D1", "REOPENED", "13:00"))).reasons
    assert effective_event_end(finite, (finite, ev("R", "D1", "REOPENED", "10:30"))) == at("12:30")
    # the earliest later REOPENED wins for an open block
    op = ev("O", "D1", "MAINTENANCE", "09:00")
    assert effective_event_end(op, (op, ev("R2", "D1", "REOPENED", "12:00"), ev("R1", "D1", "REOPENED", "10:00"))) == at("10:00")
    assert effective_event_end(op, (op, ev("RX", "D2", "REOPENED", "10:00"))) is None  # other dock


def test_reopened_does_not_end_capacity_reduction(conn):
    b = bundle(conn, "SHP1003")
    slot = jai(conn, "D1", "11:00")
    red = ev("C", "D1", "CAPACITY_REDUCTION", "10:00")
    res = run(b, slot, events=(red, ev("R", "D1", "REOPENED", "10:30")))
    assert "CAPACITY_REDUCED" in res.warnings and res.feasible
    assert effective_event_end(red, (red, ev("R", "D1", "REOPENED", "10:30"))) is None


# ---- ETA --------------------------------------------------------------------------------------
def test_equal_created_at_ties_on_eta_update_id(conn):
    b = bundle(conn, "SHP1006")
    t = at("09:00")
    mk = lambda i, h: EtaUpdateFacts(i, "SHP1006", "DRIVER_DECLARED", at(h), "HIGH", t)
    for order in ((mk("ETA-A", "11:00"), mk("ETA-B", "12:00")), (mk("ETA-B", "12:00"), mk("ETA-A", "11:00"))):
        assert estimate_eta(b.shipment, order, EARLY_NOW, Settings()).point == at("12:00")


def test_planned_departure_instant_is_not_yet_late(conn):
    b = bundle(conn, "SHP1018")  # planned 08:00, not departed, original ETA 11:50
    s = Settings()
    on = estimate_eta(b.shipment, (), at("08:00"), s)
    assert (on.source, on.confidence, on.point) == ("ORIGINAL_PLAN", "HIGH", at("11:50"))
    after = estimate_eta(b.shipment, (), at("08:01"), s)
    assert (after.source, after.confidence, after.point) == ("NOT_DEPARTED", "LOW", at("11:51"))


def test_clamp_only_for_in_transit(conn):
    b = bundle(conn, "SHP1013")  # declared 11:00 LOW, +-30
    now = at("12:00")
    transit = estimate_eta(replace(b.shipment, current_status="IN_TRANSIT"), b.eta_updates, now, Settings())
    assigned = estimate_eta(replace(b.shipment, current_status="ASSIGNED"), b.eta_updates, now, Settings())
    assert transit.earliest == now
    assert (assigned.earliest, assigned.latest) == (at("10:30"), at("11:30"))


def test_departed_without_plan_is_not_high_confidence(conn):
    b = bundle(conn, "SHP1007")
    e = estimate_eta(replace(b.shipment, planned_departure_ts=None), (), EARLY_NOW, Settings())
    assert (e.source, e.confidence, e.point) == ("DEPARTED_NO_PLAN", "MEDIUM", b.shipment.original_eta_ts)


# ---- engine misc ------------------------------------------------------------------------------
def test_evaluate_slots_unknown_dock(conn):
    b = bundle(conn, "SHP1003")
    slot = jai(conn, "D1", "11:00")
    ghost = replace(slot, slot_id="SLOT-GHOST", dock_id="DOCK-NOPE")
    out = evaluate_slots(shipment=b.shipment, vehicle=b.vehicle, facility=b.facility, rules=b.rules, docks=b.docks,
                         slots=[ghost, slot], dock_events=b.dock_events, eta=generous_eta(), now=EARLY_NOW,
                         settings=Settings())
    by_id = {s.slot_id: r for s, r in out}
    assert by_id["SLOT-GHOST"].reasons == ("DOCK_NOT_FOUND",) and not by_id["SLOT-GHOST"].feasible
    assert by_id[slot.slot_id].feasible


def test_facility_inactive(conn):
    b = bundle(conn, "SHP1003")
    slot = jai(conn, "D1", "11:00")
    assert "FACILITY_INACTIVE" not in run(b, slot).reasons
    res = run(b, slot, facility=replace(b.facility, active_flag=False))
    assert "FACILITY_INACTIVE" in res.reasons and not res.feasible


def test_malformed_rule_values_fail_closed_with_error_log(conn, caplog):
    b = bundle(conn, "SHP1020")
    heavy = next(r for r in b.rules if r.rule_type == "HEAVY_DOCK_REQUIRED_KG")
    last = next(r for r in b.rules if r.rule_type == "LAST_NEW_START_TIME")
    slot = jai(conn, "D1", "11:00")
    legacy = Settings(unload_fit_mode="START_WINDOW")  # SHP1020 (65 incl. buffer) would not fit a 60-min slot
    assert not run(b, slot, settings=legacy).reasons and run(b, slot, settings=legacy).invalid_rule_ids == ()
    for bad_rule, bad_value in ((heavy, "25,000"), (last, "9pm"), (heavy, "")):
        rules = tuple(replace(r, rule_value=bad_value) if r is bad_rule else r for r in b.rules)
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            res = run(b, slot, rules=rules, settings=legacy)
        assert "RULE_CONFIG_INVALID" in res.reasons and not res.feasible
        assert res.invalid_rule_ids == (bad_rule.rule_id,)
        assert any(r.levelno == logging.ERROR and bad_rule.rule_id in r.getMessage() for r in caplog.records)
    assert invalid_rule_ids(b.rules, at("00:00").date()) == ()


def test_unload_fit_mode_is_validated():
    with pytest.raises(ValidationError):
        Settings(unload_fit_mode="WITHIN_SLOTT")


def test_unknown_rule_type_logged_once_at_load(conn, caplog):
    conn.execute(text("""INSERT INTO facility_rules(rule_id, facility_id, rule_type, rule_value, description, effective_from, active_flag)
                         VALUES ('RULE-X','FAC-JAI-01','SOMETHING_NEW','1','test','2026-01-01', true)"""))
    with caplog.at_level(logging.WARNING):
        rules = load_rules(conn, JAI)
    assert any(r.rule_id == "RULE-X" for r in rules)
    assert sum("SOMETHING_NEW" in r.getMessage() for r in caplog.records) == 1


# ---- B4-facing loaders / reroute / recheck ----------------------------------------------------
def test_load_slot_and_dock_event_bounds(conn):
    s = load_slot(conn, "SLOT-JAI-030")
    assert s.dock_id == "DOCK-JAI-D3" and load_slot(conn, "NOPE") is None
    all_ev = load_dock_events(conn, JAI)
    assert {e.dock_event_id for e in all_ev} >= {"DEVT001", "DEVT002", "DEVT003"}
    assert {e.dock_event_id for e in load_dock_events(conn, JAI, dock_id="DOCK-JAI-D3")} == {"DEVT001"}
    # DEVT001 09:15-13:00: overlaps [12:00,14:00), not [13:00,14:00)
    assert "DEVT001" in {e.dock_event_id for e in load_dock_events(conn, JAI, since=at("12:00"), until=at("14:00"))}
    assert "DEVT001" not in {e.dock_event_id for e in load_dock_events(conn, JAI, since=at("13:00"), until=at("14:00"))}
    assert "DEVT002" not in {e.dock_event_id for e in load_dock_events(conn, JAI, since=at("08:00"), until=at("18:00"))}


def test_load_facility_facts(conn):
    ctx = load_facility_facts(conn, GGN)
    assert ctx.facility.facility_id == GGN and set(ctx.docks) == {"DOCK-GGN-D1", "DOCK-GGN-D2", "DOCK-GGN-D3"}
    assert ctx.rules and ctx.dock_events == ()


def test_reroute_requires_explicit_target_facility(conn):
    b = bundle(conn, "SHP1003")  # destination Jaipur
    ggn = load_facility_facts(conn, GGN)
    slot = slot_at(conn, GGN, "DOCK-GGN-D1", "11:00")
    kw = dict(facility=ggn.facility, rules=ggn.rules, dock=ggn.docks[slot.dock_id], events=ggn.dock_events)
    assert "WRONG_FACILITY" in run(b, slot, **kw).reasons  # normal check refuses
    ok = run(b, slot, target_facility_id=GGN, **kw)
    assert "WRONG_FACILITY" not in ok.reasons and ok.feasible
    # explicit target must still agree with the facts passed in
    assert "WRONG_FACILITY" in run(b, slot, target_facility_id=JAI, **kw).reasons
    assert "WRONG_FACILITY" in run(b, slot, target_facility_id=GGN, dock=ggn.docks[slot.dock_id]).reasons  # Jaipur facility facts with a GGN slot


def test_recheck_slot_sees_fresh_dock_events(conn):
    b = bundle(conn, "SHP1003")  # bundle loaded BEFORE the new event
    slot = jai(conn, "D1", "11:00")
    eta = generous_eta()
    assert recheck_slot(conn, b, slot.slot_id, eta, EARLY_NOW, Settings()).feasible
    conn.execute(text("""INSERT INTO dock_status_events(dock_event_id, dock_id, event_type, event_start_ts, event_end_ts, reason, created_at)
                         VALUES ('DEVT-NEW','DOCK-JAI-D1','BREAKDOWN', :s, :e, 'test', :c)"""),
                 {"s": at("10:30"), "e": at("12:30"), "c": at("10:31")})
    res = recheck_slot(conn, b, slot.slot_id, eta, EARLY_NOW, Settings())
    assert "DOCK_EVENT_BLOCKS" in res.reasons and not res.feasible
    # a reopened marker after the block start but before the slot clears it
    conn.execute(text("""INSERT INTO dock_status_events(dock_event_id, dock_id, event_type, event_start_ts, event_end_ts, reason, created_at)
                         VALUES ('DEVT-NEW2','DOCK-JAI-D1','MANUAL_BLOCK', :s, NULL, 'test', :c)"""),
                 {"s": at("10:00"), "c": at("10:01")})
    conn.execute(text("""INSERT INTO dock_status_events(dock_event_id, dock_id, event_type, event_start_ts, event_end_ts, reason, created_at)
                         VALUES ('DEVT-NEW3','DOCK-JAI-D1','REOPENED', :s, NULL, 'test', :c)"""),
                 {"s": at("10:20"), "c": at("10:21")})
    res2 = recheck_slot(conn, b, slot.slot_id, eta, EARLY_NOW, Settings())
    assert "DOCK_EVENT_BLOCKS" in res2.reasons  # DEVT-NEW still covers 10:30-12:30
    assert recheck_slot(conn, b, "SLOT-NOPE", eta, EARLY_NOW, Settings()).reasons == ("SLOT_NOT_FOUND",)


def test_recheck_slot_reroute(conn):
    b = bundle(conn, "SHP1003")
    ggn = load_facility_facts(conn, GGN)
    slot = slot_at(conn, GGN, "DOCK-GGN-D1", "11:00")
    eta = generous_eta()
    assert "WRONG_FACILITY" in recheck_slot(conn, b, slot.slot_id, eta, EARLY_NOW, Settings()).reasons
    assert recheck_slot(conn, b, slot.slot_id, eta, EARLY_NOW, Settings(), target_facility=ggn).feasible
