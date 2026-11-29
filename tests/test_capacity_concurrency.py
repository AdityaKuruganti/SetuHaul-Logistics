"""B4: the concurrency integrity test (Phase 1 gate) and related races. Real threads, one connection each,
started together by a barrier.

Repetitions come from settings: INTEGRITY_TEST_REPETITIONS (default 3). The Phase 1 gate runs 100 and must
include BOTH the 50-thread test and the stale-snapshot safety-net test (the latter is what catches removal of
the partial unique index `ux_active_claim_per_slot`):

    INTEGRITY_TEST_REPETITIONS=100 pytest -m integrity_gate
"""
from __future__ import annotations

import threading
from collections import Counter

import pytest
from sqlalchemy import create_engine

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from setuhaul.config import Settings, get_settings
from setuhaul.clock import FakeClock
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, ist, key

REPS = get_settings().integrity_test_repetitions
PARALLEL = get_settings().integrity_test_parallel


@pytest.fixture(scope="module")
def big_engine(cap_engine):
    """Pool large enough for PARALLEL simultaneous transactions; connections opened up front so the
    threads really start together."""
    engine = create_engine(cap_engine.url, pool_size=PARALLEL + 10, max_overflow=0)
    warm = [engine.connect() for _ in range(PARALLEL + 5)]
    for c in warm:
        c.close()
    yield engine
    engine.dispose()


def race(calls):
    """Run every callable in its own thread, released together. Returns the results in call order."""
    barrier = threading.Barrier(len(calls))
    results = [None] * len(calls)
    errors: list[BaseException] = []

    def run(i, fn):
        try:
            barrier.wait(timeout=60)
            results[i] = fn()
        except BaseException as exc:  # noqa: BLE001 - reported below, never swallowed
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(calls)]
    [t.start() for t in threads]
    [t.join(timeout=120) for t in threads]
    assert not errors, errors
    assert all(r is not None for r in results), "a thread did not finish"
    return results


def holds(engine, clock, settings, world, sids, hour):
    return [lambda sid=sid: cap.hold_window(engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key("race"),
                                            shipment_id=sid, **world.window_kwargs(hour)) for sid in sids]


def active_claims_in_window(world, hour):
    return world.q("""SELECT claim_id::text AS claim_id, slot_id, status FROM capacity_claims
                      WHERE facility_id = :f AND window_start = :s
                        AND status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')""",
                   f=world.facility_id, s=ist(hour))


@pytest.mark.integrity_gate
@pytest.mark.parametrize("rep", range(REPS))
def test_integrity_50_parallel_holds_one_free_slot(rep, make_world, big_engine, settings):
    world = make_world(docks=3)
    world.leave_free(9, 1)  # window 09:00-10:00 has exactly one free compatible slot
    sids = world.shipments(PARALLEL)
    clock = FakeClock(NOW)
    results = race(holds(big_engine, clock, settings, world, sids, 9))
    counts = Counter(r.outcome for r in results)
    assert counts == {R.HELD: 1, R.WINDOW_TAKEN: PARALLEL - 1}, counts
    winner = next(r for r in results if r.outcome == R.HELD)
    assert all(r.alternatives for r in results if r.outcome == R.WINDOW_TAKEN)
    rows = active_claims_in_window(world, 9)
    assert [(r["claim_id"], r["status"]) for r in rows] == [(winner.claim_id, "HELD")]
    # nothing leaked from the 49 losers: no claim, appointment, audit or outbox row of their own
    losers = [s for s, r in zip(sids, results) if r.outcome == R.WINDOW_TAKEN]
    assert world.count("capacity_claims", "shipment_id = ANY(:s)", s=losers) == 0
    assert world.count("audit_log", "shipment_id = ANY(:s)", s=losers) == 0
    assert world.count("outbox", "shipment_id = ANY(:s)", s=losers) == 0
    # (the autouse fixture also runs the invariant queries: zero rows)


@pytest.mark.parametrize("rep", range(min(REPS, 5)))
def test_integrity_50_parallel_holds_three_free_slots(rep, make_world, big_engine, settings):
    world = make_world(docks=4)
    world.leave_free(9, 3)
    sids = world.shipments(PARALLEL)
    results = race(holds(big_engine, FakeClock(NOW), settings, world, sids, 9))
    counts = Counter(r.outcome for r in results)
    assert counts == {R.HELD: 3, R.WINDOW_TAKEN: PARALLEL - 3}, counts
    rows = active_claims_in_window(world, 9)
    assert len(rows) == 3 and len({r["slot_id"] for r in rows}) == 3
    assert {r.slot_id for r in results if r.outcome == R.HELD} == {r["slot_id"] for r in rows}


def test_parallel_holds_on_free_window_all_succeed_on_distinct_slots(make_world, big_engine, settings):
    world = make_world(docks=PARALLEL)
    sids = world.shipments(PARALLEL)
    results = race(holds(big_engine, FakeClock(NOW), settings, world, sids, 9))
    assert Counter(r.outcome for r in results) == {R.HELD: PARALLEL}
    assert len({r.slot_id for r in results}) == PARALLEL


def test_same_shipment_picking_many_windows_at_once_keeps_one_hold(make_world, big_engine, settings):
    world = make_world(docks=2)
    (sid,) = world.shipments()
    clock = FakeClock(NOW)
    calls = [lambda h=h: cap.hold_window(big_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key("same"),
                                         shipment_id=sid, **world.window_kwargs(h)) for h in range(7, 17)]
    results = race(calls)
    assert all(r.outcome == R.HELD for r in results)  # the shipment lock serialises them: each pick replaces the last
    active = world.q("SELECT claim_id FROM capacity_claims WHERE shipment_id = :s AND status = 'HELD'", s=sid)
    assert len(active) == 1
    assert world.count("capacity_claims", "shipment_id = :s AND status = 'RELEASED'", s=sid) == 9


def test_hold_racing_ops_confirm_for_the_same_slot(make_world, big_engine, settings):
    """10 drivers hold while ops moves a confirmed booking onto the one free slot: one winner, no double booking."""
    world = make_world(docks=2)
    world.leave_free(10, 2)
    ops_ship, *drivers = world.shipments(11)
    clock = FakeClock(NOW)
    claim = cap.book_initial(big_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=ops_ship,
                             start_slot_id=world.slot(0, 9))
    assert claim.outcome == R.CONFIRMED
    target = world.slot(1, 10)
    world.set_slot_status(0, 10, "BLOCKED")  # the 10:00 window now has exactly one free slot: the target
    calls = [lambda: cap.reassign_booking(big_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(),
                                          claim_id=claim.claim_id, target_start_slot_id=target, reason="race")]
    calls += holds(big_engine, clock, settings, world, drivers, 10)
    results = race(calls)
    ops_result, hold_results = results[0], results[1:]
    taken = Counter(r.outcome for r in hold_results)
    if ops_result.outcome == R.CONFIRMED:
        assert taken == {R.WINDOW_TAKEN: 10}
    else:
        assert ops_result.outcome == R.SLOT_NOT_FREE and taken[R.HELD] == 1
    assert len(active_claims_in_window(world, 10)) == 1


def test_competing_ops_confirms_for_one_slot_only_one_wins(make_world, big_engine, settings):
    world = make_world(docks=3)
    sids = world.shipments(6)
    clock = FakeClock(NOW)
    claim_ids = []
    for i, sid in enumerate(sids):  # six requests, each on its own dock-hour
        h = cap.hold_window(big_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key(), shipment_id=sid,
                            **world.window_kwargs(9 + i))
        r = cap.request_booking(big_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=h.claim_id)
        assert r.outcome == R.REQUESTED
        claim_ids.append(h.claim_id)
    target = world.slot(2, 16)  # everybody wants the same dock slot
    calls = [lambda c=c: cap.confirm_booking(big_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(),
                                             claim_id=c, target_start_slot_id=target) for c in claim_ids]
    results = race(calls)
    counts = Counter(r.outcome for r in results)
    assert counts == {R.CONFIRMED: 1, R.SLOT_NOT_FREE: 5}, counts


# ---- the stale-snapshot path, made deterministic ------------------------------------------------------------

def blind(monkeypatch):
    """Simulate a stale READ COMMITTED snapshot: every NOT-EXISTS-active-claim filter (the hold's lock query in
    service.py AND queries.free_slot_ids, which has its own constant) stops seeing committed claims, so the only
    thing left between a hold and a double booking is ux_active_claim_per_slot."""
    from setuhaul.capacity import queries, service
    monkeypatch.setattr(service, "_ACTIVE_SQL", "'NO_SUCH_STATUS'")
    monkeypatch.setattr(queries, "_ACTIVE", "'NO_SUCH_STATUS'")


@pytest.mark.integrity_gate
@pytest.mark.parametrize("free_slots,expected", [(2, R.HELD), (1, R.WINDOW_TAKEN)])
def test_unique_index_is_the_safety_net_when_the_snapshot_is_stale(free_slots, expected, make_world, big_engine,
                                                                   settings, monkeypatch):
    """Simulates the READ COMMITTED stale-snapshot race. In production a rival can commit its claim after the
    hold statement's snapshot was taken but before that statement reaches the slot row; the rival's lock is
    gone by then, so NOT EXISTS (old snapshot) says 'free' and the row lock succeeds. Here the NOT EXISTS
    filter of the lock query is neutralised, so the hold is offered a slot that already has a committed
    active claim. Only the partial unique index stands between us and a double booking: the service must map
    SQLSTATE 23505 on ux_active_claim_per_slot to 'try the next slot' (HELD on the other dock) or, when none
    is left, WINDOW_TAKEN, and never leave two active claims on a slot."""
    from sqlalchemy import text
    from setuhaul.capacity import service

    world = make_world(docks=2)
    world.leave_free(9, free_slots)
    rival, mine = world.shipments(2)
    with big_engine.begin() as c:
        c.execute(text("""INSERT INTO capacity_claims (shipment_id, slot_id, facility_id, window_start, window_end, status,
                          held_at, expires_at, created_by_type, created_at, updated_at)
                          SELECT :sid, s.slot_id, s.facility_id, s.slot_start_ts, s.slot_end_ts, 'HELD', :now, :exp,
                                 'DRIVER', :now, :now FROM appointment_slots s WHERE s.slot_id = :slot"""),
                  {"sid": rival, "slot": world.slot(0, 9), "now": NOW, "exp": ist(23)})
    blind(monkeypatch)  # neither the lock query nor the free-slot pre-filter sees active claims
    r = cap.hold_window(big_engine, FakeClock(NOW), settings, actor=DRIVER_OF(mine), idempotency_key=key("stale"),
                        shipment_id=mine, **world.window_kwargs(9))
    monkeypatch.undo()
    assert r.outcome == expected, r
    if expected == R.HELD:
        assert r.slot_id == world.slot(1, 9)
    assert len(active_claims_in_window(world, 9)) == (2 if expected == R.HELD else 1)
    assert world.count("capacity_claims", "shipment_id = :s", s=mine) == (1 if expected == R.HELD else 0)


# ---- B4.1: overlapping runs ------------------------------------------------------------------------------------

@pytest.mark.integrity_gate
@pytest.mark.parametrize("rep", range(REPS))
def test_integrity_50_parallel_overlapping_runs_on_one_dock(rep, make_world, big_engine, settings):
    """One dock free 09:00-11:00 on a 15-minute grid (8 slots). 50 threads each hold a 4-slot run, with starts
    09:00, 09:15, ..., 10:00 handed out round-robin, so almost every pair of runs overlaps. At most two runs can
    ever coexist (09:00 + 10:00); whatever wins: no slot has two active claims, every HELD run is contiguous
    and complete, the rest got WINDOW_TAKEN, and the invariant queries are empty (autouse fixture)."""
    world = make_world(docks=1, hours=range(9, 11), slot_minutes=15)
    sids = world.shipments(PARALLEL)
    clock = FakeClock(NOW)
    starts = [(9 + (i % 5) * 15 // 60, (i % 5) * 15 % 60) for i in range(PARALLEL)]  # 09:00 .. 10:00
    calls = [lambda sid=sid, h=h, m=m: cap.hold_window(
        big_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key("ovl"), shipment_id=sid,
        **world.window_kwargs(h, m, with_end=False)) for sid, (h, m) in zip(sids, starts)]
    results = race(calls)
    counts = Counter(r.outcome for r in results)
    assert set(counts) <= {R.HELD, R.WINDOW_TAKEN}, counts
    held = [r for r in results if r.outcome == R.HELD]
    assert 1 <= len(held) <= 2, counts
    assert all(r.slot_count == 4 and len(r.slot_ids) == 4 for r in held)
    claims = world.q("""SELECT booking_ref::text AS b, run_index, run_length, slot_id, window_start, window_end, status
                        FROM capacity_claims WHERE facility_id = :f AND status = 'HELD' ORDER BY booking_ref, run_index""",
                     f=world.facility_id)
    assert len(claims) == 4 * len(held) and len({c["slot_id"] for c in claims}) == len(claims)  # no slot twice
    for ref in {c["b"] for c in claims}:  # every held run is complete and contiguous
        run = [c for c in claims if c["b"] == ref]
        assert [c["run_index"] for c in run] == [0, 1, 2, 3] and {c["run_length"] for c in run} == {4}
        assert all(a["window_end"] == b["window_start"] for a, b in zip(run, run[1:]))
    if len(held) == 2:
        assert sorted(r.window_start for r in held) == [ist(9), ist(10)]
    losers = [s for s, r in zip(sids, results) if r.outcome == R.WINDOW_TAKEN]
    assert world.count("capacity_claims", "shipment_id = ANY(:s)", s=losers) == 0


@pytest.mark.integrity_gate
@pytest.mark.parametrize("docks,expected", [(2, R.HELD), (1, R.WINDOW_TAKEN)])
def test_unique_index_catches_a_rival_on_the_middle_slot_of_a_run(docks, expected, make_world, big_engine, settings,
                                                                   monkeypatch):
    """Stale-snapshot race for a 4-slot run: the rival owns only the MIDDLE slot (09:30) of D1's run. The hold
    inserts rows 0 and 1, then row 2 raises 23505 on ux_active_claim_per_slot. The whole attempt (its SAVEPOINT)
    must roll back: no partial run is left on D1, and the hold moves on to D2 (HELD) or gives up (WINDOW_TAKEN)."""
    from sqlalchemy import text
    world = make_world(docks=docks, hours=range(9, 11), slot_minutes=15)
    rival, mine = world.shipments(1, unload_min=10) + world.shipments(1)
    with big_engine.begin() as c:
        c.execute(text("""INSERT INTO capacity_claims (shipment_id, slot_id, facility_id, window_start, window_end, status,
                          held_at, expires_at, created_by_type, created_at, updated_at)
                          SELECT :sid, s.slot_id, s.facility_id, s.slot_start_ts, s.slot_end_ts, 'HELD', :now, :exp,
                                 'DRIVER', :now, :now FROM appointment_slots s WHERE s.slot_id = :slot"""),
                  {"sid": rival, "slot": world.slot(0, 9, 30), "now": NOW, "exp": ist(23)})
    blind(monkeypatch)
    r = cap.hold_window(big_engine, FakeClock(NOW), settings, actor=DRIVER_OF(mine), idempotency_key=key("mid"),
                        shipment_id=mine, **world.window_kwargs(9, 0, with_end=False))
    monkeypatch.undo()
    assert r.outcome == expected, r
    mine_rows = world.q("SELECT slot_id, status FROM capacity_claims WHERE shipment_id = :s", s=mine)
    if expected == R.HELD:
        assert r.dock_code == "D2" and len(mine_rows) == 4
        assert {x["slot_id"] for x in mine_rows} == {world.slot(1, 9, m) for m in (0, 15, 30, 45)}
    else:
        assert mine_rows == []  # no orphan rows of the failed D1 attempt
    assert world.count("capacity_claims", "facility_id = :f AND status = 'HELD'", f=world.facility_id) == 1 + len(mine_rows)


# ---- B4.1 review: ops-vs-ops (+ priority_reschedule + holds) overlap race -------------------------------------

@pytest.mark.integrity_gate
@pytest.mark.parametrize("rep", range(REPS))
def test_integrity_ops_moves_reschedules_and_holds_race_for_overlapping_runs(rep, make_world, big_engine, settings):
    """Everybody wants overlapping 4-slot runs on dock D6 (15-minute grid): 4 ops reassignments, 3 priority
    reschedules (the moved booking's alternative run is on D6) and 3 driver holds, all released together. They
    lock their runs through different code paths, so any lock-order difference between hold / ops / reschedule
    shows up as a deadlock (an exception), and any gap as two overlapping runs. Expected: no exception, every
    answer a legal outcome, claims on D6 pairwise disjoint (autouse invariants plus the check below)."""
    from sqlalchemy import text
    from tests.test_capacity_bookings import Ctx
    world = make_world(docks=6, hours=range(8, 14), slot_minutes=15)
    clock = FakeClock(NOW)
    ctx = Ctx(world, big_engine, clock, settings)
    ns = world.shipments(3)
    ps = world.shipments(3)
    ms = world.shipments(4)
    holders = world.shipments(3)
    with big_engine.begin() as c:
        for p in ps:
            c.execute(text("UPDATE shipments SET priority_code = 'CRITICAL' WHERE shipment_id = :s"), {"s": p})
    n_claims = [cap.book_initial(big_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=n,
                                 start_slot_id=world.slot(i, 9)).claim_id for i, n in enumerate(ns)]  # D1..D3 09:00
    m_claims = [cap.book_initial(big_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=m,
                                 start_slot_id=world.slot(4, h)).claim_id for m, h in zip(ms, (8, 9, 10, 12))]  # D5
    d6 = lambda hour, minute: world.slot(5, hour, minute)  # noqa: E731
    calls = []
    for j, claim in enumerate(m_claims):  # D6 11:00, 11:15, 11:30, 11:45
        calls.append(lambda c=claim, j=j: cap.reassign_booking(
            big_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("m"), claim_id=c,
            target_start_slot_id=d6(11, 15 * j), reason="race"))
    for i, (p, claim) in enumerate(zip(ps, n_claims)):  # alternatives on D6 12:00, 12:15, 12:30
        calls.append(lambda p=p, c=claim, i=i: cap.priority_reschedule(
            big_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("pr"), priority_shipment_id=p,
            moved_claim_id=c, alternative_slot_id=d6(12, 15 * i), reason=None))
    for k, h in enumerate(holders):  # holds on whatever D6 start is left (docks D1..D6 have other free runs too)
        calls.append(lambda h=h, k=k: cap.hold_window(
            big_engine, clock, settings, actor=DRIVER_OF(h), idempotency_key=key("h"), shipment_id=h,
            **world.window_kwargs(11, 30 + 15 * k if k < 2 else 0, with_end=False)))
    results = race(calls)
    legal = {R.CONFIRMED, R.SLOT_NOT_FREE, R.NOT_FEASIBLE, R.RESCHEDULED, R.HELD, R.WINDOW_TAKEN, R.INVALID_STATE}
    assert {r.outcome for r in results} <= legal, [(r.outcome, r.reasons) for r in results]
    d6_ids = [f"SLOT-W{world.n}-D6-{h:02d}{m:02d}" for h in range(8, 14) for m in (0, 15, 30, 45)]
    spans = world.q("""SELECT booking_ref::text AS b, min(window_start) AS s, max(window_end) AS e, count(*) AS n
                       FROM capacity_claims WHERE slot_id = ANY(:ids) AND status IN
                       ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS') GROUP BY booking_ref ORDER BY min(window_start)""",
                    ids=d6_ids)
    assert spans and all(x["n"] == 4 for x in spans)
    print("OUTCOMES", sorted(Counter(r.outcome for r in results).items()), "d6 runs", len(spans))
    assert all(a["e"] <= b["s"] for a, b in zip(spans, spans[1:])), spans  # pairwise disjoint in time
