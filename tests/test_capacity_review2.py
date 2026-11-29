"""B4.1 review round: post-lock re-check, ops-path lock order, slot overlap guard, generator lock, downgrade,
group-update lock order, bounded backoff, unbooked gate-ins, permanent registration of priority_reschedule."""
from __future__ import annotations

import inspect
import threading
import time
from datetime import date

import pytest
from sqlalchemy import create_engine, event, text

from setuhaul import capacity as cap
from setuhaul.capacity import reschedule, results as R, service, states
from setuhaul.cli import downgrade, migrate, recreate_database
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.seed.loader import seed
from setuhaul.slots.generator import generate_slots
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, SYS_ACTOR, ist, key
from tests.test_capacity_bookings import Ctx
from tests.test_capacity_runs import hold_at, rows, statuses


@pytest.fixture
def ctx15(make_world, cap_engine, clock, settings):
    return Ctx(make_world(docks=2, hours=range(8, 14), slot_minutes=15), cap_engine, clock, settings)


def add_breakdown(engine, world, dock_index, start, end, tag):
    with engine.begin() as c:
        c.execute(text("""INSERT INTO dock_status_events (dock_event_id, dock_id, event_type, event_start_ts,
                          event_end_ts, reason, created_at) VALUES (:e, :d, 'BREAKDOWN', :a, :b, 'test', :now)"""),
                  {"e": f"DE-{tag}{world.n}", "d": world.dock_ids[dock_index], "a": start, "b": end, "now": NOW})


def wait_for_lock_wait(engine, like: str, timeout=20.0) -> str:
    end = time.time() + timeout
    while time.time() < end:
        with engine.connect() as c:
            q = c.execute(text("SELECT query FROM pg_stat_activity WHERE datname = current_database() AND "
                               "wait_event_type = 'Lock' AND query ILIKE :p LIMIT 1"), {"p": like}).scalar()
        if q:
            return q
        time.sleep(0.05)
    raise AssertionError(f"no backend waiting on a lock for {like!r}")


# ---- 1. the re-check after the lock is not optional -----------------------------------------------------------

@pytest.mark.parametrize("docks,expected", [(2, R.HELD), (1, R.NOT_FEASIBLE)])
def test_hold_rechecks_the_locked_run_with_fresh_dock_events(make_world, cap_engine, clock, settings, monkeypatch,
                                                              docks, expected):
    """The pre-read (evaluate_runs) says every run is fine; a dock breakdown inside D1's run is recorded after that
    read and before the lock. Only `recheck_run` on the locked slots can see it: the lock query looks at slot
    status and claims, not at dock events. Without the re-check the hold would pin a run on a broken dock."""
    ctx = Ctx(make_world(docks=docks, hours=range(8, 14), slot_minutes=15), cap_engine, clock, settings)
    w = ctx.w
    (sid,) = w.shipments()
    real = service.evaluate_runs
    seen = {}

    def stale_read(bundle, runs, eta, now, settings_):
        out = real(bundle, runs, eta, now, settings_)
        seen["pre_read_feasible"] = [r.feasible for _, r in out]
        add_breakdown(ctx.e, w, 0, ist(9, 20), ist(9, 40), "PL")  # after the read, before any lock
        return out

    monkeypatch.setattr(service, "evaluate_runs", stale_read)
    r = hold_at(ctx, sid, 9)
    monkeypatch.undo()
    assert all(seen["pre_read_feasible"]), "the pre-read must have looked fine"
    assert r.outcome == expected, r
    if expected == R.HELD:
        assert r.dock_code == "D2"
        assert w.count("capacity_claims", "slot_id = ANY(:s)", s=[w.slot(0, 9, m) for m in (0, 15, 30, 45)]) == 0
    else:
        assert "DOCK_EVENT_BLOCKS" in r.reasons and w.count("capacity_claims", "shipment_id = :s", s=sid) == 0


# ---- 3. ops path: the whole run is locked, in time order ------------------------------------------------------

def test_ops_move_blocks_on_every_slot_of_a_run_another_ops_move_holds(ctx15):
    """T1 moves booking A onto D2 10:30-11:30 through the ops path and keeps its transaction open. T2 asks for the
    overlapping D2 10:00-11:00. T2's FIRST slot (10:00) is free, so only a lock on ALL of the run's slots makes it
    wait: a lock on the first slot only would let it run on and meet the unique index later. After T1 commits, T2
    gets SLOT_NOT_FREE."""
    w = ctx15.w
    a, b = w.shipments(2)
    ha = hold_at(ctx15, a, 9)
    ctx15.request(ha.claim_id, a)
    hb = hold_at(ctx15, b, 9)
    ctx15.request(hb.claim_id, b)
    ctx15.confirm(hb.claim_id)
    c1 = ctx15.e.connect()
    t1 = c1.begin()
    out: list = []
    try:
        r1 = cap.confirm_booking_in_tx(c1, ctx15.c, ctx15.s, actor=OPS_ACTOR, claim_id=ha.claim_id,
                                       target_start_slot_id=w.slot(1, 10, 30))
        assert r1.outcome == R.CONFIRMED and r1.slot_count == 4
        t2 = threading.Thread(target=lambda: out.append(cap.reassign_booking(
            ctx15.e, ctx15.c, ctx15.s, actor=OPS_ACTOR, idempotency_key=key("t2"), claim_id=hb.claim_id,
            target_start_slot_id=w.slot(1, 10, 0), reason="overlap")))
        t2.start()
        waiting = wait_for_lock_wait(ctx15.e, "%appointment_slots%FOR UPDATE%")
        assert "ORDER BY" in waiting and not out  # T2 is parked on the slot-row lock, not past it
    finally:
        t1.commit()
        c1.close()
    t2.join(timeout=30)
    assert out and out[0].outcome == R.SLOT_NOT_FREE, out
    assert statuses(w, ha.claim_id) == {"CONFIRMED"} and rows(w, ha.claim_id)[0]["slot_id"] == w.slot(1, 10, 30)
    assert rows(w, hb.claim_id)[0]["slot_id"] != w.slot(1, 10, 0)  # b did not move


def test_the_ops_lock_statement_orders_slots_by_time(ctx15):
    """Lock order is part of the contract: every multi-slot lock statement is ORDER BY slot_start_ts, slot_id."""
    w = ctx15.w
    (a,) = w.shipments()
    h = hold_at(ctx15, a, 9)
    ctx15.request(h.claim_id, a)
    seen: list[str] = []

    @event.listens_for(ctx15.e, "before_cursor_execute")
    def spy(conn, cursor, statement, params, context, executemany):
        if " ".join(statement.split()).startswith("SELECT 1 FROM appointment_slots") and "FOR UPDATE" in statement:
            seen.append(" ".join(statement.split()))

    try:
        ctx15.confirm(h.claim_id, target=w.slot(1, 10))
    finally:
        event.remove(ctx15.e, "before_cursor_execute", spy)
    assert seen and all("ORDER BY slot_start_ts, slot_id" in q or "ORDER BY s.slot_start_ts, s.slot_id" in q for q in seen), seen


# ---- 4. slots of one dock never overlap ------------------------------------------------------------------------

def test_overlapping_slot_rows_on_one_dock_are_refused_by_the_database(ctx15):
    w = ctx15.w
    ins = text("""INSERT INTO appointment_slots (slot_id, facility_id, dock_id, slot_start_ts, slot_end_ts, slot_status,
                  created_at) VALUES (:id, :f, :d, :a, :b, 'OPEN', :now)""")
    base = {"f": w.facility_id, "now": NOW}
    with pytest.raises(Exception) as exc:
        with ctx15.e.begin() as c:  # half-way into an existing 15-minute slot of the same dock
            c.execute(ins, {**base, "id": f"X-{w.n}-1", "d": w.dock_ids[0], "a": ist(9, 7), "b": ist(9, 22)})
    assert "ex_slot_no_overlap_per_dock" in str(exc.value)
    with ctx15.e.begin() as c:  # a different dock may overlap, and adjacent slots of the same dock are fine
        c.execute(ins, {**base, "id": f"X-{w.n}-2", "d": w.dock_ids[1], "a": ist(15), "b": ist(15, 15)})
        c.execute(ins, {**base, "id": f"X-{w.n}-3", "d": w.dock_ids[0], "a": ist(14), "b": ist(14, 15)})
        c.execute(ins, {**base, "id": f"X-{w.n}-4", "d": w.dock_ids[0], "a": ist(14, 15), "b": ist(14, 30)})


def test_invariant_flags_overlapping_active_claims_even_if_the_slot_guard_were_gone(ctx15):
    """The invariant is defence in depth next to the exclusion constraint. DDL is transactional: drop the
    constraint inside a transaction, create overlapping slots and claims, look, roll everything back."""
    from setuhaul.capacity import violations
    w = ctx15.w
    a, b = w.shipments(2)
    conn = ctx15.e.connect()
    trans = conn.begin()
    try:
        conn.execute(text("ALTER TABLE appointment_slots DROP CONSTRAINT ex_slot_no_overlap_per_dock"))
        conn.execute(text("""INSERT INTO appointment_slots (slot_id, facility_id, dock_id, slot_start_ts, slot_end_ts,
                             slot_status, created_at) VALUES (:id, :f, :d, :a, :b, 'OPEN', :now)"""),
                     {"id": f"OV-{w.n}", "f": w.facility_id, "d": w.dock_ids[0], "a": ist(9, 7), "b": ist(9, 22), "now": NOW})
        for sid, slot in ((a, w.slot(0, 9)), (b, f"OV-{w.n}")):
            conn.execute(text("""INSERT INTO capacity_claims (shipment_id, slot_id, facility_id, window_start, window_end,
                                 status, held_at, expires_at, created_by_type, created_at, updated_at)
                                 SELECT :sid, s.slot_id, s.facility_id, s.slot_start_ts, s.slot_end_ts, 'HELD', :now,
                                        :exp, 'DRIVER', :now, :now FROM appointment_slots s WHERE s.slot_id = :slot"""),
                         {"sid": sid, "slot": slot, "now": NOW, "exp": ist(23)})
        found = violations(conn)
        assert "overlapping_active_claims_on_a_dock" in found
        assert "slot_with_multiple_active_claims" not in found  # the per-slot unique index alone would not catch it
    finally:
        trans.rollback()
        conn.close()


def test_generator_serialises_per_facility_with_an_advisory_lock(world, cap_engine, clock):
    holder = cap_engine.connect()
    t = holder.begin()
    holder.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"slots:{world.facility_id}"})
    out: list = []

    def run():
        with cap_engine.begin() as c:
            out.append(generate_slots(c, clock, world.facility_id, date(2026, 8, 12), 1, Settings(slot_minutes_default=60)))

    th = threading.Thread(target=run)
    th.start()
    try:
        time.sleep(0.5)
        assert th.is_alive() and not out  # parked on the facility lock
    finally:
        t.commit()
        holder.close()
    th.join(timeout=30)
    assert out == [{"created": 16 * 3, "blocked": 0, "skipped_dock_days": 0}]


def test_two_generators_at_once_create_each_slot_once(world, cap_engine, clock):
    barrier = threading.Barrier(2)
    results: list = []

    def run():
        barrier.wait()
        with cap_engine.begin() as c:
            results.append(generate_slots(c, clock, world.facility_id, date(2026, 8, 13), 1, Settings(slot_minutes_default=30)))

    threads = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(timeout=60) for t in threads]
    assert sorted(r["created"] for r in results) == [0, 32 * 3] and sorted(r["skipped_dock_days"] for r in results) == [0, 3]


# ---- 5. downgrade ------------------------------------------------------------------------------------------------

def test_downgrade_refuses_active_runs_but_collapses_ended_ones(scratch_db, test_url, clock, settings):
    url = scratch_db("setuhaul_b41_downgrade_test")
    recreate_database(url)
    migrate(url)
    eng = create_engine(url)
    try:
        seed(eng, clock=FakeClock(NOW))
        world = World(eng, 1, 2, range(8, 14), 15)
        (sid,) = world.shipments()
        ctx = Ctx(world, eng, clock, settings)
        held = hold_at(ctx, sid, 9)
        assert held.slot_count == 4
        with pytest.raises(Exception) as exc:
            downgrade(url, "0004")
        assert "active multi-slot bookings exist" in str(exc.value)
        assert world.count("capacity_claims", "booking_ref = CAST(:b AS uuid)", b=held.claim_id) == 4  # untouched
        cap.release_hold(eng, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=held.claim_id)
        downgrade(url, "0004")
        with eng.connect() as c:
            cols = c.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name = 'capacity_claims'")).scalars().all()
            left = c.execute(text("SELECT count(*) FROM capacity_claims WHERE shipment_id = :s"), {"s": sid}).scalar_one()
            idx = c.execute(text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ux_booked_claim_per_shipment'")).scalar_one()
        assert "run_length" not in cols and "booking_ref" not in cols
        assert left == 1 and "run_index" not in idx  # the ended run collapsed to its primary row
        migrate(url)  # and back up
    finally:
        eng.dispose()


# ---- 6. group updates lock the rows in run order first ----------------------------------------------------------

def test_group_updates_lock_the_booking_rows_in_run_order_first(ctx15):
    w = ctx15.w
    a, b = w.shipments(2)
    statements: list[str] = []

    @event.listens_for(ctx15.e, "before_cursor_execute")
    def spy(conn, cursor, statement, params, context, executemany):
        statements.append(" ".join(statement.split()))

    try:
        h = hold_at(ctx15, a, 9)
        ctx15.request(h.claim_id, a)  # _request_update
        ctx15.confirm(h.claim_id)  # _transition
        ctx15.op(cap.start_unloading, h.claim_id)
        ctx15.c.advance(minutes=1)
        ctx15.op(cap.undo_start_unloading, h.claim_id)  # _undo
        old = ctx15.booked(b, 11)  # swap: the OLD booking is only reloaded, never locked by _lock_claim
        nh = hold_at(ctx15, b, 12)
        ctx15.request(nh.claim_id, b)
        ctx15.confirm(nh.claim_id)
    finally:
        event.remove(ctx15.e, "before_cursor_execute", spy)
    lock = "SELECT 1 FROM capacity_claims WHERE booking_ref = CAST(%(b)s AS uuid) ORDER BY run_index FOR UPDATE"
    group_updates = [i for i, q in enumerate(statements) if q.startswith("UPDATE capacity_claims SET status")
                     and "WHERE booking_ref" in q]
    assert len(group_updates) >= 7
    for i in group_updates:
        assert any(q == lock for q in statements[max(0, i - 3):i]), statements[max(0, i - 3):i + 1]


# ---- 7. bounded backoff --------------------------------------------------------------------------------------------

def test_total_backoff_per_hold_is_bounded(make_world, cap_engine, clock):
    w = make_world(docks=1, hours=range(8, 12), slot_minutes=60)
    (sid,) = w.shipments()
    holder = cap_engine.connect()
    t = holder.begin()
    holder.execute(text("SELECT 1 FROM appointment_slots WHERE slot_id = :s FOR UPDATE"), {"s": w.slot(0, 9)})  # a rival's row lock
    try:
        loose = Settings(hold_lock_retries=50, hold_lock_backoff_ms=400, hold_lock_max_total_ms=150)
        start = time.perf_counter()
        r = cap.hold_window(cap_engine, clock, loose, actor=DRIVER_OF(sid), idempotency_key=key("cap"),
                            shipment_id=sid, **w.window_kwargs(9, 0, with_end=False))
        elapsed = time.perf_counter() - start
        assert r.outcome == R.WINDOW_TAKEN
        assert elapsed < 1.5  # unbounded this would sleep for tens of seconds (50 retries x up to 400 ms x attempt)
        none = Settings(hold_lock_retries=50, hold_lock_backoff_ms=400, hold_lock_max_total_ms=0)
        start = time.perf_counter()
        cap.hold_window(cap_engine, clock, none, actor=DRIVER_OF(sid), idempotency_key=key("cap0"),
                        shipment_id=sid, **w.window_kwargs(9, 0, with_end=False))
        assert time.perf_counter() - start < 1.0
    finally:
        t.rollback()
        holder.close()


# ---- 9. priority_reschedule is registered permanently ------------------------------------------------------------

def test_priority_reschedule_registration_lives_in_states_and_service():
    assert service.ALLOWED["priority_reschedule"] == (service.OPS,)
    for pair in ((states.CONFIRMED, states.CANCELLED), (states.HELD, states.RELEASED), (states.REQUESTED, states.CANCELLED)):
        assert "priority_reschedule" in states.TRANSITIONS[pair]
    src = inspect.getsource(reschedule)
    assert "TRANSITIONS[" not in src and "ALLOWED.setdefault" not in src and "_register" not in src


# ---- 10. unbooked gate-ins are not an official gate-in --------------------------------------------------------------

def test_an_unbooked_gate_in_does_not_stop_a_driver_cancel(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    drv = DRIVER_OF(sid)
    h = hold_at(ctx15, sid, 12)
    ctx15.request(h.claim_id, sid)
    ctx15.confirm(h.claim_id)
    ins = text("""INSERT INTO facility_events (shipment_id, facility_id, event_type, event_ts, recorded_at, source,
                  recorded_by, is_unbooked) VALUES (:s, :f, 'GATE_IN', :t, :t, 'FACILITY_STAFF', 'gate', :u)""")
    with ctx15.e.begin() as c:
        c.execute(ins, {"s": sid, "f": w.facility_id, "t": NOW, "u": True})
    p = cap.prepare_cancel(ctx15.e, ctx15.c, ctx15.s, actor=drv, idempotency_key=key(), claim_id=h.claim_id)
    assert p.outcome == R.CANCEL_PREPARED  # the unbooked tap is not the official gate-in of THIS booking
    with ctx15.e.begin() as c:
        c.execute(ins, {"s": sid, "f": w.facility_id, "t": NOW, "u": False})
    again = cap.prepare_cancel(ctx15.e, ctx15.c, ctx15.s, actor=drv, idempotency_key=key(), claim_id=h.claim_id)
    assert again.outcome == R.ESCALATE and "GATE_IN_RECORDED" in again.reasons  # a real one does
