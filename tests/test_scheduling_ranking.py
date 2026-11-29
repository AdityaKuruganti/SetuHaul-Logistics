"""B6: option ranking (pure function + read-only helper). Deterministic order, fit tiers, overlap penalty, max 3."""
from __future__ import annotations

import random
from datetime import datetime, timedelta

import pytest

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from setuhaul.capacity.results import WindowOption
from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.facts import ShipmentFacts, load_facts
from setuhaul.scheduling import rank_options, rank_pairs, ranked_options_for_shipment
from setuhaul.scheduling.ranking import OVERLAP_WARNING, overlap_into_next, free_feasible_runs
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import IST, NOW, OPS_ACTOR, ist, key
from tests.test_capacity_bookings import Ctx
from tests.test_scheduling_reschedule import set_priority

FAC = "FAC-X"


def shp(sid="S1", prio="NORMAL", unload=45) -> ShipmentFacts:
    return ShipmentFacts(shipment_id=sid, destination_facility_id=FAC, carrier_id="C", driver_id="D", vehicle_id="V",
                         load_weight_kg=1000, required_dock_type="STANDARD", temperature_control_required=False,
                         expected_unload_min=unload, priority_code=prio, planned_departure_ts=None,
                         actual_departure_ts=None, original_eta_ts=ist(5), latest_eta_ts=ist(5), current_status="IN_TRANSIT")


def win(hour, minutes=60, *, warnings=(), approval=False, minute=0) -> WindowOption:
    start = ist(hour, minute)
    return WindowOption(facility_id=FAC, window_start=start, window_end=start + timedelta(minutes=minutes),
                        free_slots=1, warnings=tuple(warnings), needs_manual_approval=approval,
                        slot_count=max(1, minutes // 60))


S = Settings()


def test_order_is_by_fit_tier_then_start():
    windows = [win(8, warnings=("ETA_LOW_CONFIDENCE",)), win(9), win(10, approval=True), win(11), win(12)]
    got = rank_options(windows, shp(), Settings(max_options_shown=5))
    assert [r.window.window_start.astimezone(IST).hour for r in got] == [9, 11, 12, 8, 10]  # clean by start, warned, then approval
    assert [r.fit_tier for r in got] == [0, 0, 0, 1, 2]


def test_trimmed_to_max_options_shown_and_deterministic_under_shuffling():
    windows = [win(h) for h in range(8, 16)]
    expected = [r.window.window_start for r in rank_options(windows, shp(), S)]
    assert len(expected) == 3 == S.max_options_shown
    for seed in range(5):
        shuffled = windows[:]
        random.Random(seed).shuffle(shuffled)
        assert [r.window.window_start for r in rank_options(shuffled, shp(), S)] == expected
    assert [w.hour for w in expected] == [8, 9, 10]


def test_overlap_into_the_next_booking_is_a_fit_warning():
    windows = [win(9), win(10)]
    plain = rank_options(windows, shp(), S)
    over = rank_options(windows, shp(), S, overlap_min={ist(9): 15})
    assert [r.fit_tier for r in plain] == [0, 0] and plain[0].window.window_start.astimezone(IST).hour == 9
    assert [r.window.window_start.astimezone(IST).hour for r in over] == [10, 9]  # the clean later window beats the overlapping one
    assert over[1].overlap_min == 15 and OVERLAP_WARNING in over[1].warnings and over[1].score["overlap_min"] == 15


def test_priority_breaks_ties_when_ranking_shipment_window_pairs_facility_wide():
    same = win(9)
    pairs = [(shp("A", "LOW"), same), (shp("B", "CRITICAL"), same), (shp("C", "HIGH"), same)]
    got = rank_pairs(pairs, S)
    assert [r.shipment_id for r in got] == ["B", "C", "A"]
    assert [r.priority_rank for r in got] == [4, 3, 1]
    # for ONE shipment's options priority is a no-op: the order does not depend on it
    one = [win(9), win(10)]
    assert [r.window.window_start for r in rank_options(one, shp(prio="LOW"), S)] == \
           [r.window.window_start for r in rank_options(one, shp(prio="CRITICAL"), S)]


def test_idle_tail_is_a_mild_penalty_that_only_separates_equal_starts():
    long_run = win(9, minutes=120)  # 45 + 5 needed: 70 idle minutes
    tight = win(9, minutes=60)  # 10 idle
    later_tight = win(10, minutes=60)
    got = rank_pairs([(shp("A"), long_run), (shp("B"), tight), (shp("C"), later_tight)], S)
    assert [r.shipment_id for r in got] == ["B", "A", "C"]
    assert [r.idle_tail_min for r in got] == [10, 70, 10]
    assert got[0].score["idle_tail_min"] == 10 and "order" in got[0].score  # transparent components


def test_every_option_explains_its_score():
    (r,) = rank_options([win(9, warnings=("ETA_LOW_CONFIDENCE",))], shp(), S)
    assert set(r.score) >= {"fit_tier", "warnings", "needs_manual_approval", "window_start", "priority_rank",
                            "idle_tail_min", "overlap_min", "slot_count", "order"}
    assert r.score["fit_tier"] == 1 and r.score["warnings"] == ["ETA_LOW_CONFIDENCE"]


# ---------------------------------------------------------------------------------------------- read-only helper

def test_helper_ranks_real_windows_and_reserves_nothing(make_world, cap_engine, clock, settings):
    ctx = Ctx(make_world(docks=2, hours=range(8, 16)), cap_engine, clock, settings)
    (sid,) = ctx.w.shipments(1)
    before = ctx.w.count("capacity_claims")
    with cap_engine.connect() as c:
        got = ranked_options_for_shipment(c, sid, clock.now(), settings)
    # every dock is compared at each start: 08:00 on both docks (D1 first), then 09:00 on D1
    assert len(got) == 3 and [r.window.window_start.astimezone(IST).hour for r in got] == [8, 8, 9]
    assert [r.window.dock_id for r in got[:2]] == ctx.w.dock_ids
    assert ctx.w.count("capacity_claims") == before
    # the same starts B4's search returns (it lists one option per start)
    found = cap.search_windows(cap_engine, clock, sid, ist(8), settings=settings).options[:2]
    assert [o.window_start for o in found] == [ist(8), ist(9)] == sorted({r.window.window_start for r in got})


def test_overlap_into_the_next_booking_on_the_dock_is_measured(make_world, cap_engine, clock):
    start_window = Settings(unload_fit_mode="START_WINDOW")
    ctx = Ctx(make_world(docks=1, hours=range(8, 13)), cap_engine, clock, start_window)
    (long_load,) = ctx.w.shipments(1, unload_min=75)  # needs 75 minutes, a slot is 60
    (other,) = ctx.w.shipments(1, unload_min=30)
    ctx.booked(other, 10)  # next booking on the dock starts at 10:00
    with cap_engine.connect() as c:
        bundle = load_facts(c, long_load)
        eta = estimate_eta(bundle.shipment, bundle.eta_updates, clock.now(), start_window)
        runs = {r[0][0].slot_start_ts.astimezone(IST).hour: r[0] for r in free_feasible_runs(
            c, bundle, eta, clock.now(), start_window, after=ist(8))}
        assert overlap_into_next(c, runs[9], bundle.shipment, start_window) == 15  # 9:00 + 75 = 10:15, into 10:00
        assert overlap_into_next(c, runs[8], bundle.shipment, start_window) == 0  # 8:00 + 75 = 9:15, nothing at 9:00
        ranked = ranked_options_for_shipment(c, long_load, clock.now(), start_window)
    nine = next(r for r in ranked if r.window.window_start.astimezone(IST).hour == 9)
    assert nine.overlap_min == 15 and OVERLAP_WARNING in nine.warnings


def test_within_slot_mode_has_no_overlap_by_construction(make_world, cap_engine, clock, settings):
    ctx = Ctx(make_world(docks=1, hours=range(8, 13)), cap_engine, clock, settings)  # WITHIN_SLOT default
    (long_load,) = ctx.w.shipments(1, unload_min=75)
    (other,) = ctx.w.shipments(1, unload_min=30)
    ctx.booked(other, 10)
    with cap_engine.connect() as c:
        ranked = ranked_options_for_shipment(c, long_load, clock.now(), settings, after=ist(8), before=ist(12))
    assert ranked and all(r.overlap_min == 0 for r in ranked)
    assert all(r.window.slot_count == 2 for r in ranked)  # 80 minutes -> two 60-minute slots
