"""B6 review round: P must improve, midnight boundary end to end, overlapping-run races, internal events."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from setuhaul.ledger import INTERNAL_EVENTS
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, ist, key
from tests.test_capacity_bookings import Ctx
from tests.test_capacity_concurrency import race
from tests.test_scheduling_moves import Board
from tests.test_scheduling_reschedule import Scn, set_priority, snapshot, untouched


@pytest.fixture
def scn(make_world, cap_engine, clock, settings):
    return Scn(make_world, cap_engine, clock, settings)


@pytest.fixture
def board(make_world, cap_engine, clock, settings):
    return Board(make_world, cap_engine, clock, settings)


# ---------------------------------------------------------------------------------------------- MINOR 1

def test_priority_load_must_improve__fail_when_it_already_has_an_earlier_slot(scn):
    scn.ctx.confirmed(scn.p, 8)  # P is confirmed at 08:00 already; N's 09:00 slot would be later
    snap = snapshot(scn.w, [scn.n, scn.p])
    untouched(scn, scn.go(), R.NOT_ELIGIBLE, "PRIORITY_LOAD_NOT_IMPROVED")
    assert snapshot(scn.w, [scn.n, scn.p]) == snap  # nothing written
    assert scn.go(k=key("again")).outcome == R.NOT_ELIGIBLE  # transient: re-evaluated, not stored


def test_priority_load_must_improve__pass_when_the_new_slot_is_earlier(scn):
    scn.ctx.confirmed(scn.p, 12)
    assert scn.go().outcome == R.RESCHEDULED


def test_propose_excludes_bookings_that_would_not_improve_the_priority_loads_own_slot(board):
    board.w.set_slot_status(0, 8, "OPEN")
    board.ctx.confirmed(board.p, 8)
    prop = board.propose()
    assert not prop.candidates and len(prop.excluded) == 3
    assert {x.excluded_reason for x in prop.excluded} == {"PRIORITY_LOAD_NOT_IMPROVED"}


# ---------------------------------------------------------------------------------------------- MINOR 2

def _add_day_slots(w, day, hours):
    with w.engine.begin() as c:
        for h in hours:
            c.execute(text("""INSERT INTO appointment_slots (slot_id, facility_id, dock_id, slot_start_ts, slot_end_ts,
                              slot_status, created_at) VALUES (:s, :f, :d, :a, :b, 'OPEN', :now)"""),
                      {"s": f"SLOT-W{w.n}-D1-{day}-{h:02d}", "f": w.facility_id, "d": w.dock_ids[0],
                       "a": ist(h, day=day), "b": ist(h, day=day) + timedelta(hours=1), "now": NOW})
    return lambda h: f"SLOT-W{w.n}-D1-{day}-{h:02d}"


def test_the_daily_limit_resets_at_facility_local_midnight_end_to_end(make_world, cap_engine, clock, settings):
    w = make_world(docks=1, hours=range(8, 9))
    slot = _add_day_slots(w, 11, range(8, 17))
    (n,) = w.shipments(1)
    p1, p2 = w.shipments(2)
    for sid in (p1, p2):
        set_priority(w, sid, "CRITICAL")
    n_claim = cap.book_initial(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=n,
                               start_slot_id=slot(10)).claim_id

    def move(p, claim, alt):
        return cap.priority_reschedule(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("mid"),
                                       priority_shipment_id=p, moved_claim_id=claim, alternative_slot_id=alt)

    clock.set(ist(23, 59))
    first = move(p1, n_claim, slot(12))
    assert first.outcome == R.RESCHEDULED
    n_now = first.detail["moved_claim_id"]
    same_day = move(p2, n_now, slot(13))  # still 23:59 on the same local day
    assert same_day.outcome == R.NOT_ELIGIBLE and "MOVED_TODAY" in same_day.reasons
    clock.set(ist(0, 5, day=11))  # six minutes later: next local day
    assert move(p2, n_now, slot(13)).outcome == R.RESCHEDULED
    assert w.count("audit_log", "action = 'PRIORITY_RESCHEDULE' AND shipment_id = :s", s=n) == 2


# ---------------------------------------------------------------------------------------------- MINOR 3

def _requested_run(sc, sid, hour, minute=0):
    """HELD then REQUESTED on a 30-minute grid (the helper in Ctx assumes a one-hour window end)."""
    h = cap.hold_window(sc.e, sc.c, sc.s, actor=DRIVER_OF(sid), idempotency_key=key(), shipment_id=sid,
                        **sc.w.window_kwargs(hour, minute, with_end=False))
    assert h.outcome == R.HELD, h
    assert cap.request_booking(sc.e, sc.c, sc.s, actor=DRIVER_OF(sid), idempotency_key=key(),
                               claim_id=h.claim_id).outcome == R.REQUESTED
    return h.claim_id


def _world_30(make_world, cap_engine, clock, settings):
    return Scn(make_world, cap_engine, clock, settings, slot_minutes=30, n_unload=20, p_unload=45, alt_hour=11)


def test_a_booking_on_the_priority_tail_slot_refuses_the_reschedule(make_world, cap_engine, clock, settings):
    sc = _world_30(make_world, cap_engine, clock, settings)
    (x,) = sc.w.shipments(1, unload_min=20)
    x_claim = _requested_run(sc, x, 12)
    assert cap.confirm_booking(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), claim_id=x_claim,
                               target_start_slot_id=sc.w.slot(0, 9, 30)).outcome == R.CONFIRMED
    snap = snapshot(sc.w, [sc.n, sc.p, x])
    untouched(sc, sc.go(), R.SLOT_NOT_FREE, "PRIORITY_RUN_NOT_FREE")
    assert snapshot(sc.w, [sc.n, sc.p, x]) == snap


def test_reschedule_racing_an_ops_confirm_onto_the_priority_tail_slot_has_one_winner(make_world, cap_engine, clock,
                                                                                    settings):
    for _ in range(8):
        sc = _world_30(make_world, cap_engine, clock, settings)
        (x,) = sc.w.shipments(1, unload_min=20)
        x_claim = _requested_run(sc, x, 12)  # X waits for ops at 12:00
        resched, confirm = race([
            lambda: sc.go(),
            lambda: cap.confirm_booking(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(),
                                        claim_id=x_claim, target_start_slot_id=sc.w.slot(0, 9, 30)),
        ])
        tail = sc.w.slot(0, 9, 30)
        assert sc.w.count("capacity_claims", "slot_id = :s AND status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')",
                          s=tail) == 1
        assert (resched.outcome == R.RESCHEDULED) != (confirm.outcome == R.CONFIRMED), (resched, confirm)
        if resched.outcome == R.RESCHEDULED:
            assert confirm.outcome in (R.SLOT_NOT_FREE, R.NOT_FEASIBLE)
            assert sc.w.claim(x_claim)["status"] == "REQUESTED" and sc.w.claim(x_claim)["slot_id"] == sc.w.slot(0, 12)
        else:
            assert resched.outcome == R.SLOT_NOT_FREE and "PRIORITY_RUN_NOT_FREE" in resched.reasons
            assert sc.w.claim(sc.n_claim)["status"] == "CONFIRMED"
            assert sc.w.count("capacity_claims", "shipment_id = :s", s=sc.p) == 0


def test_two_reschedules_with_overlapping_priority_runs_have_one_winner(make_world, cap_engine, clock, settings):
    """N1 09:00 and N2 09:30 (30-minute slots). P1's two-slot run (09:00-10:00) needs N2's slot; P2's run
    (09:30-10:30) starts on it: the two runs overlap on 09:30."""
    for _ in range(8):
        sc = Scn(make_world, cap_engine, clock, settings, slot_minutes=30, n_unload=20, p_unload=45, alt_hour=12)
        (n2,) = sc.w.shipments(1, unload_min=20)
        n2_claim = cap.book_initial(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(),
                                    shipment_id=n2, start_slot_id=sc.w.slot(0, 9, 30)).claim_id
        (p2,) = sc.w.shipments(1, unload_min=45)
        set_priority(sc.w, p2, "CRITICAL")
        r1, r2 = race([
            lambda: sc.go(),  # P1 over N1, alternative 12:00
            lambda: sc.go(p=p2, claim=n2_claim, alt=sc.w.slot(0, 13)),
        ])
        done = [r for r in (r1, r2) if r.outcome == R.RESCHEDULED]
        refused = [r for r in (r1, r2) if r.outcome != R.RESCHEDULED]
        assert len(done) == 1 and len(refused) == 1, (r1, r2)
        assert refused[0].outcome in (R.SLOT_NOT_FREE, R.NOT_ELIGIBLE, R.NOT_FEASIBLE)
        assert sc.w.count("capacity_claims", "slot_id = :s AND status = 'CONFIRMED'", s=sc.w.slot(0, 9, 30)) == 1
        loser_claim = n2_claim if r1.outcome == R.RESCHEDULED else sc.n_claim
        assert sc.w.claim(loser_claim)["status"] == "CONFIRMED"  # the refused attempt changed nothing


# ---------------------------------------------------------------------------------------------- NIT 2 / NIT 3

def test_a_moved_bookings_order_failing_the_gate_names_the_moved_shipment(scn):
    scn.w.invalidate(scn.n)
    r = scn.go()
    assert r.outcome == R.ORDER_NOT_BOOKABLE and r.shipment_id == scn.n
    assert r.detail["priority_shipment_id"] == scn.p and all(x.startswith("MOVED_") for x in r.reasons)


def test_booking_released_for_move_is_an_internal_event_never_sent_to_drivers(scn):
    scn.go()
    events = {r["event_type"] for r in scn.w.q("SELECT event_type FROM outbox WHERE shipment_id = :s", s=scn.n)}
    # Q12: internal events are not enqueued at all, so no outbox row exists (nothing can reach a driver)
    assert "BOOKING_RELEASED_FOR_MOVE" not in events and "BOOKING_RELEASED_FOR_MOVE" in INTERNAL_EVENTS
    assert not ({"BOOKING_MOVED", "BOOKING_CONFIRMED", "BOOKING_CANCELLED"} & INTERNAL_EVENTS)
