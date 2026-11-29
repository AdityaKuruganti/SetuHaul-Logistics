"""Scheduler merge: every dock compared at each start, weighted score (wait / scarce-dock / idle), driver daily slot cap.
Real PostgreSQL (synthetic worlds from capacity_fixtures)."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from setuhaul import capacity as cap
from setuhaul.capacity import DRIVER, Actor
from setuhaul.capacity import results as R
from setuhaul.config import Settings
from setuhaul.scheduling import ranked_options_for_shipment
from setuhaul.scheduling.suggest import suggest_slots
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import NOW, OPS_ACTOR, ist, key
from tests.test_capacity_concurrency import race

CAP_REASON = "DRIVER_DAILY_SLOTS_EXCEEDED"


def opts(engine, clock, sid, settings, **kw):
    with engine.connect() as c:
        return ranked_options_for_shipment(c, sid, clock.now(), settings, **kw)


def set_dock(world, dock_index, dock_type, refrigerated=False):
    with world.engine.begin() as c:
        c.execute(text("UPDATE docks SET dock_type = :t, supports_refrigerated = :r WHERE dock_id = :d"),
                  {"t": dock_type, "r": refrigerated, "d": world.dock_ids[dock_index]})


def set_load(world, sid, *, dock_type, temp=False):
    with world.engine.begin() as c:
        c.execute(text("UPDATE shipments SET required_dock_type = :t, temperature_control_required = :tc "
                       "WHERE shipment_id = :s"), {"t": dock_type, "tc": temp, "s": sid})
        if temp:
            c.execute(text("UPDATE vehicles SET refrigeration_capable = true WHERE vehicle_id = "
                           "(SELECT vehicle_id FROM shipments WHERE shipment_id = :s)"), {"s": sid})


def share_driver(world, sids):
    drv = f"DRV-{sids[0].split('SHP-')[1]}"
    with world.engine.begin() as c:
        c.execute(text("UPDATE shipments SET driver_id = :d WHERE shipment_id = ANY(:s)"), {"d": drv, "s": list(sids)})
    return Actor(DRIVER, drv)


def book(engine, clock, settings, sid, slot_id, **kw):
    return cap.book_initial(engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=sid,
                            start_slot_id=slot_id, **kw)


# ---------------------------------------------------------------------------------------------- all docks

def test_every_free_dock_is_compared_and_the_preferred_one_ranks_first(make_world, cap_engine, clock):
    w = make_world(docks=2, hours=range(8, 12))
    (sid,) = w.shipments(1)
    got = opts(cap_engine, clock, sid, Settings(max_options_shown=20))
    at_eight = [r for r in got if r.window.window_start == ist(8)]
    assert [r.window.dock_id for r in at_eight] == w.dock_ids  # both docks, D1 first on the tie
    assert got[0].window.dock_id == w.dock_ids[0] and got[0].window.window_start == ist(8)
    assert len(got) == 8  # 4 hours x 2 docks
    with cap_engine.connect() as c:
        sug = suggest_slots(c, sid, clock.now(), Settings(), limit=3)
    assert [o["dock_code"] for o in sug["options"]] == ["D1", "D2", "D1"]
    assert sug["options"][1]["window_start"] == sug["options"][0]["window_start"]


# ---------------------------------------------------------------------------------------------- scarce docks

def scarce_world(make_world):
    w = make_world(docks=3, hours=range(8, 14))
    set_dock(w, 1, "REEFER", True)
    set_dock(w, 2, "HEAVY")
    return w


def test_any_load_prefers_a_standard_dock_over_reefer_and_heavy(make_world, cap_engine, clock, settings):
    w = scarce_world(make_world)
    a, b = w.shipments(2)
    set_load(w, a, dock_type="ANY")
    set_load(w, b, dock_type="ANY")
    assert book(cap_engine, clock, settings, b, w.slot(0, 8)).outcome == R.CONFIRMED  # standard dock busy at 08:00
    got = opts(cap_engine, clock, a, Settings(max_options_shown=30))
    first = got[0]
    assert first.window.dock_id == w.dock_ids[0] and first.window.window_start == ist(9)  # waits 1 slot, keeps the others free
    assert first.score["wait_slots"] == 1 and first.score["reefer_misuse_penalty"] == 0
    reefer = next(r for r in got if r.window.dock_id == w.dock_ids[1] and r.window.window_start == ist(8))
    heavy = next(r for r in got if r.window.dock_id == w.dock_ids[2] and r.window.window_start == ist(8))
    assert reefer.score["reefer_misuse_penalty"] == 6.0 and heavy.score["heavy_misuse_penalty"] == 8.0
    assert reefer.score["total"] < heavy.score["total"]
    with cap_engine.connect() as c:
        sug = suggest_slots(c, a, clock.now(), Settings(), limit=1)
    assert "keeps the reefer dock free" in sug["options"][0]["reasons"]


def test_a_reefer_load_still_gets_the_reefer_dock(make_world, cap_engine, clock):
    w = scarce_world(make_world)
    (sid,) = w.shipments(1)
    set_load(w, sid, dock_type="REEFER", temp=True)
    got = opts(cap_engine, clock, sid, Settings(max_options_shown=30))
    assert got and {r.window.dock_id for r in got} == {w.dock_ids[1]}
    assert got[0].score["reefer_misuse_penalty"] == 0 and got[0].window.window_start == ist(8)


def test_weights_from_settings_change_the_order(make_world, cap_engine, clock, settings):
    w = scarce_world(make_world)
    a, b = w.shipments(2)
    set_load(w, a, dock_type="ANY")
    set_load(w, b, dock_type="ANY")
    assert book(cap_engine, clock, settings, b, w.slot(0, 8)).outcome == R.CONFIRMED
    default = opts(cap_engine, clock, a, Settings())[0]
    assert (default.window.dock_id, default.window.window_start) == (w.dock_ids[0], ist(9))
    free_misuse = Settings(rank_reefer_misuse_penalty=0, rank_heavy_misuse_penalty=0)
    flipped = opts(cap_engine, clock, a, free_misuse)[0]
    assert flipped.window.window_start == ist(8) and flipped.window.dock_id == w.dock_ids[1]  # earliest, reefer dock
    slow = Settings(rank_reefer_misuse_penalty=0.5, rank_heavy_misuse_penalty=0.5)
    assert opts(cap_engine, clock, a, slow)[0].window.window_start == ist(8)


# ---------------------------------------------------------------------------------------------- driver cap

def cap_world(make_world, n=3):
    w = make_world(docks=2, hours=range(8, 16))
    sids = w.shipments(n)
    return w, sids, share_driver(w, sids)


def test_suggestions_exclude_runs_over_the_daily_cap(make_world, cap_engine, clock):
    s = Settings(driver_daily_slot_cap=2)
    w, (a, b, c3), _ = cap_world(make_world)
    assert book(cap_engine, clock, s, a, w.slot(0, 8)).outcome == R.CONFIRMED
    assert opts(cap_engine, clock, c3, s)  # one slot used, room for one more
    assert book(cap_engine, clock, s, b, w.slot(0, 9)).outcome == R.CONFIRMED
    assert opts(cap_engine, clock, c3, s) == []
    with cap_engine.connect() as c:
        assert suggest_slots(c, c3, clock.now(), s)["options"] == []
    assert opts(cap_engine, clock, c3, Settings(driver_daily_slot_cap=0))  # off


def test_book_initial_and_hold_refuse_over_the_cap(make_world, cap_engine, clock):
    s = Settings(driver_daily_slot_cap=2)
    w, (a, b, c3), driver = cap_world(make_world)
    assert book(cap_engine, clock, s, a, w.slot(0, 8)).outcome == R.CONFIRMED
    assert book(cap_engine, clock, s, b, w.slot(0, 9)).outcome == R.CONFIRMED
    r = book(cap_engine, clock, s, c3, w.slot(0, 10))
    assert r.outcome == R.NOT_FEASIBLE and CAP_REASON in r.reasons
    h = cap.hold_window(cap_engine, clock, s, actor=driver, idempotency_key=key(), shipment_id=c3,
                        **w.window_kwargs(11))
    assert h.outcome == R.NOT_FEASIBLE and CAP_REASON in h.reasons
    assert w.count("capacity_claims", "shipment_id = :s", s=c3) == 0
    for off in (0, None):  # cap off
        r = book(cap_engine, clock, Settings(driver_daily_slot_cap=off), c3, w.slot(0, 10))
        assert r.outcome == R.CONFIRMED
        cap.cancel_for_shipment(cap_engine, clock, s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=c3)


def test_reassign_does_not_count_the_replaced_claim(make_world, cap_engine, clock):
    s = Settings(driver_daily_slot_cap=2)
    w, (a, b, _), _ = cap_world(make_world)
    first = book(cap_engine, clock, s, a, w.slot(0, 8))
    assert book(cap_engine, clock, s, b, w.slot(0, 9)).outcome == R.CONFIRMED  # driver is at the cap
    moved = cap.reassign_booking(cap_engine, clock, s, actor=OPS_ACTOR, idempotency_key=key(),
                                 claim_id=first.claim_id, target_start_slot_id=w.slot(1, 12), reason="swap")
    assert moved.outcome == R.CONFIRMED
    assert opts(cap_engine, clock, a, s)  # its own booking is not counted against it


def test_reassign_into_a_day_over_the_cap_is_refused(make_world, cap_engine, clock):
    w, (a, b, c3), _ = cap_world(make_world)
    s = Settings(driver_daily_slot_cap=2)
    # the cap is per local day: with cap 1 the second booking on the same day is refused
    s1 = Settings(driver_daily_slot_cap=1)
    first = book(cap_engine, clock, s1, a, w.slot(0, 8))
    assert first.outcome == R.CONFIRMED
    r = book(cap_engine, clock, s1, b, w.slot(1, 9))
    assert r.outcome == R.NOT_FEASIBLE and CAP_REASON in r.reasons
    assert book(cap_engine, clock, s, b, w.slot(1, 9)).outcome == R.CONFIRMED
    r = cap.reassign_booking(cap_engine, clock, s1, actor=OPS_ACTOR, idempotency_key=key(), claim_id=first.claim_id,
                             target_start_slot_id=w.slot(0, 10), reason="x")
    assert r.outcome == R.NOT_FEASIBLE and CAP_REASON in r.reasons  # b's slot still counts, a's own does not: 1 + 1 > 1


def test_parallel_bookings_for_one_driver_over_the_cap_only_one_wins(make_world, cap_engine, clock):
    s = Settings(driver_daily_slot_cap=1)
    w, (a, b, _), _ = cap_world(make_world)
    engine = create_engine(cap_engine.url, pool_size=6, max_overflow=0)
    try:
        results = race([lambda: book(engine, clock, s, a, w.slot(0, 8)),
                        lambda: book(engine, clock, s, b, w.slot(1, 8))])
    finally:
        engine.dispose()
    assert sorted(r.outcome for r in results) == sorted([R.CONFIRMED, R.NOT_FEASIBLE])
    assert w.count("capacity_claims", "status = 'CONFIRMED' AND facility_id = :f", f=w.facility_id) == 1
