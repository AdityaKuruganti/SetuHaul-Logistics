"""B4.1: multi-slot bookings ("runs"), run sizing, group operations, ops on runs, invariants."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import results as R, service
from setuhaul.config import Settings
from setuhaul.feasibility.engine import build_run, find_runs
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, SYS_ACTOR, ist, key
from tests.test_capacity_bookings import Ctx


def hold_at(ctx, sid, hour, minute=0, **kw):
    return cap.hold_window(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(sid), idempotency_key=key("run"), shipment_id=sid,
                           **ctx.w.window_kwargs(hour, minute, with_end=False), **kw)


def rows(w, booking):
    return w.q("""SELECT c.run_index, c.run_length, c.status, c.slot_id, c.appointment_id, c.window_start, c.window_end,
                         c.booking_ref::text AS booking_ref, c.claim_id::text AS claim_id
                  FROM capacity_claims c WHERE c.booking_ref = CAST(:b AS uuid) ORDER BY c.run_index""", b=booking)


@pytest.fixture
def ctx15(make_world, cap_engine, clock, settings):
    return Ctx(make_world(docks=2, hours=range(8, 14), slot_minutes=15), cap_engine, clock, settings)


# ---- run sizing --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("slot_min,unload,expected_slots", [
    (15, 45, 4),   # 50 min -> 60
    (15, 70, 5),   # 75 -> 75
    (15, 75, 6),   # 80 -> 90
    (15, 90, 7),   # 95 -> 105
    (15, 10, 1),   # 15
    (30, 45, 2),   # 50 -> 60
    (30, 75, 3),   # 80 -> 90
    (60, 45, 1),   # 50 -> 60
    (60, 75, 2),   # 80 -> 120: a 75-minute load takes two consecutive 60-minute slots
])
def test_run_length_follows_the_load(make_world, cap_engine, clock, settings, slot_min, unload, expected_slots):
    ctx = Ctx(make_world(docks=1, hours=range(8, 14), slot_minutes=slot_min), cap_engine, clock, settings)
    (sid,) = ctx.w.shipments(unload_min=unload)
    r = hold_at(ctx, sid, 9)
    assert r.outcome == R.HELD and r.slot_count == expected_slots and len(r.slot_ids) == expected_slots
    assert r.window_end - r.window_start == timedelta(minutes=slot_min * expected_slots)
    found = rows(ctx.w, r.claim_id)
    assert [x["run_index"] for x in found] == list(range(expected_slots))
    assert {x["run_length"] for x in found} == {expected_slots}


def test_start_window_mode_keeps_single_slot_bookings(make_world, cap_engine, clock):
    ctx = Ctx(make_world(docks=1, hours=range(8, 14), slot_minutes=15), cap_engine, clock,
              Settings(unload_fit_mode="START_WINDOW"))
    (sid,) = ctx.w.shipments(unload_min=75)
    assert hold_at(ctx, sid, 9).slot_count == 1


def test_find_runs_and_build_run_pure(ctx15, cap_engine):
    from setuhaul.feasibility.facts import load_facts, load_slots
    w = ctx15.w
    (sid,) = w.shipments()
    with cap_engine.connect() as conn:
        b = load_facts(conn, sid)
        slots = load_slots(conn, w.facility_id, ist(9), ist(11))
    runs = find_runs(shipment=b.shipment, docks=b.docks, slots=slots, start=ist(9), settings=ctx15.s)
    assert [len(r) for r in runs] == [4, 4] and [r[0].dock_id for r in runs] == w.dock_ids  # dock-code order
    by_dock = {s.slot_start_ts: s for s in slots if s.dock_id == w.dock_ids[0]}
    assert build_run(by_dock, ist(10, 30), b.shipment, ctx15.s) is None  # runs out of slots
    assert build_run(by_dock, ist(9, 5), b.shipment, ctx15.s) is None  # no slot starts then
    del by_dock[ist(9, 30)]  # a gap in the middle breaks contiguity
    assert build_run(by_dock, ist(9), b.shipment, ctx15.s) is None


# ---- hold --------------------------------------------------------------------------------------------------

def test_search_returns_one_option_per_base_slot_start_with_run_end(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    res = cap.search_windows(ctx15.e, ctx15.c, sid, after=ist(9), before=ist(10), settings=ctx15.s)
    assert [o.window_start for o in res.options] == [ist(9), ist(9, 15), ist(9, 30), ist(9, 45)]
    assert all(o.window_end - o.window_start == timedelta(hours=1) and o.slot_count == 4 and o.free_slots == 2
               for o in res.options)
    # the last start that still has a full run before the slots end
    last = cap.search_windows(ctx15.e, ctx15.c, sid, after=ist(12, 45), before=ist(14), settings=ctx15.s)
    assert [o.window_start for o in last.options] == [ist(12, 45), ist(13)]  # 13:15 would end after 14:00


def test_hold_pins_the_whole_run_and_blocks_overlapping_starts(ctx15):
    w = ctx15.w
    a, b, c = w.shipments(3)
    ra = hold_at(ctx15, a, 9)
    assert ra.dock_code == "D1" and ra.slot_ids == tuple(w.slot(0, 9, m) for m in (0, 15, 30, 45))
    rb = hold_at(ctx15, b, 9, 30)  # overlaps a's run on D1 -> goes to D2
    assert rb.outcome == R.HELD and rb.dock_code == "D2"
    rc = hold_at(ctx15, c, 9, 15)  # overlaps both docks
    assert rc.outcome == R.WINDOW_TAKEN
    after = cap.search_windows(ctx15.e, ctx15.c, c, after=ist(9), before=ist(11), settings=ctx15.s)
    assert ist(9, 15) not in [o.window_start for o in after.options]
    assert ist(10) in [o.window_start for o in after.options]  # D1 is free again once a's run ends at 10:00


def test_a_taken_middle_slot_sends_the_run_to_the_next_dock(ctx15):
    w = ctx15.w
    short, main = w.shipments(1, unload_min=10) + w.shipments(1)
    assert hold_at(ctx15, short, 9, 30).dock_code == "D1"  # one slot on D1 at 09:30
    r = hold_at(ctx15, main, 9)
    assert r.outcome == R.HELD and r.dock_code == "D2" and r.slot_count == 4


def test_a_blocked_slot_or_dock_event_stops_a_run(ctx15):
    w = ctx15.w
    a, b = w.shipments(2)
    w.set_slot_status(0, 9, "BLOCKED", minute=30)  # D1 blocked mid-run
    r = hold_at(ctx15, a, 9)
    assert r.outcome == R.HELD and r.dock_code == "D2"
    w.set_slot_status(1, 9, "BLOCKED", minute=45)  # now D2 too (the run of a is on D2: other window)
    r2 = hold_at(ctx15, b, 9, 15)  # D1 blocked at 09:30, D2 taken by a
    assert r2.outcome in (R.WINDOW_TAKEN, R.NOT_FEASIBLE)


def test_dock_event_inside_the_run_blocks_that_dock_only(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    with ctx15.e.begin() as c:
        c.execute(text("""INSERT INTO dock_status_events (dock_event_id, dock_id, event_type, event_start_ts,
                          event_end_ts, reason, created_at) VALUES (:e, :d, 'BREAKDOWN', :a, :b, 'test', :now)"""),
                  {"e": f"DE-R{w.n}", "d": w.dock_ids[0], "a": ist(9, 40), "b": ist(9, 50), "now": NOW})
    r = hold_at(ctx15, sid, 9)
    assert r.outcome == R.HELD and r.dock_code == "D2"


def test_all_docks_blocked_in_the_middle_is_not_feasible(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    for d in range(2):
        w.set_slot_status(d, 9, "BLOCKED", minute=30)
    r = hold_at(ctx15, sid, 9)
    assert r.outcome == R.NOT_FEASIBLE and "SLOT_NOT_OPEN" in r.reasons


def test_a_run_never_crosses_the_end_of_the_slots(ctx15):
    (sid,) = ctx15.w.shipments()
    r = hold_at(ctx15, sid, 13, 30)  # slots end 14:00; 4 slots would reach 14:30
    assert r.outcome == R.NOT_FEASIBLE and r.reasons == ("WINDOW_NOT_FOUND",)


def test_window_end_is_checked_only_if_given(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    ok = hold_at(ctx15, sid, 9, window_end=ist(10))
    assert ok.outcome == R.HELD
    (other,) = w.shipments()
    bad = hold_at(ctx15, other, 9, window_end=ist(9, 45))
    assert bad.outcome == R.NOT_FEASIBLE and bad.reasons == ("WINDOW_END_MISMATCH",)


def test_a_second_pick_replaces_the_whole_old_run(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    first = hold_at(ctx15, sid, 9)
    second = hold_at(ctx15, sid, 11)
    assert second.outcome == R.HELD
    assert {x["status"] for x in rows(w, first.claim_id)} == {"RELEASED"} and len(rows(w, first.claim_id)) == 4
    assert w.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=first.slot_id) == 0  # Q12: not enqueued
    # overlapping re-pick keeps its own slots and frees nothing spuriously
    third = hold_at(ctx15, sid, 11, 15)
    assert third.outcome == R.HELD or third.outcome == R.WINDOW_TAKEN


# ---- group operations --------------------------------------------------------------------------------------

def statuses(w, booking):
    return {x["status"] for x in rows(w, booking)}


def test_every_transition_moves_all_rows_together(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    drv = DRIVER_OF(sid)
    h = hold_at(ctx15, sid, 9)
    assert statuses(w, h.claim_id) == {"HELD"}
    assert ctx15.request(h.claim_id, sid).outcome == R.REQUESTED
    found = rows(w, h.claim_id)
    assert {x["status"] for x in found} == {"REQUESTED"} and [x["appointment_id"] is not None for x in found] == [True, False, False, False]
    assert all(x["claim_id"] != x["booking_ref"] for x in found[1:]) and found[0]["claim_id"] == found[0]["booking_ref"]
    appt = w.appt(found[0]["appointment_id"])
    assert appt["slot_id"] == found[0]["slot_id"]  # the appointment sits on the run's FIRST slot
    assert ctx15.confirm(h.claim_id).outcome == R.CONFIRMED and statuses(w, h.claim_id) == {"CONFIRMED"}
    ctx15.op(cap.start_unloading, h.claim_id)
    assert statuses(w, h.claim_id) == {"IN_PROGRESS"}
    ctx15.c.advance(minutes=1)
    ctx15.op(cap.undo_start_unloading, h.claim_id)
    assert statuses(w, h.claim_id) == {"CONFIRMED"}
    ctx15.op(cap.start_unloading, h.claim_id)
    ctx15.op(cap.complete, h.claim_id)
    assert statuses(w, h.claim_id) == {"COMPLETED"} and {x["ended_at"] is not None for x in w.q(
        "SELECT ended_at FROM capacity_claims WHERE booking_ref = CAST(:b AS uuid)", b=h.claim_id)} == {True}
    ctx15.op(cap.undo_complete, h.claim_id)
    assert statuses(w, h.claim_id) == {"IN_PROGRESS"}


@pytest.mark.parametrize("how", ["release", "expire", "reject", "cancel", "no_show", "shipment_cancel", "request_infeasible"])
def test_ending_a_run_frees_every_one_of_its_slots(ctx15, how):
    w = ctx15.w
    a, other = w.shipments(2)
    drv = DRIVER_OF(a)
    h = hold_at(ctx15, a, 9)
    ids = list(h.slot_ids)
    if how == "release":
        cap.release_hold(ctx15.e, ctx15.c, ctx15.s, actor=drv, idempotency_key=key(), claim_id=h.claim_id)
    elif how == "expire":
        ctx15.c.set(h.expires_at)
        ctx15.op(cap.expire_hold, h.claim_id)
    elif how == "request_infeasible":
        with ctx15.e.begin() as c:
            c.execute(text("""INSERT INTO eta_updates (eta_update_id, shipment_id, source_type, declared_eta_ts,
                              confidence_code, created_at) VALUES (:e, :s, 'DRIVER_DECLARED', :eta, 'HIGH', :now)"""),
                      {"e": f"ETA-R{w.n}", "s": a, "eta": ist(9, 30), "now": NOW + timedelta(minutes=1)})
        ctx15.c.advance(minutes=2)
        assert ctx15.request(h.claim_id, a).outcome == R.NOT_FEASIBLE
    else:
        assert ctx15.request(h.claim_id, a).outcome == R.REQUESTED
        if how == "reject":
            cap.reject_booking(ctx15.e, ctx15.c, ctx15.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=h.claim_id, reason="x")
        elif how == "cancel":
            p = cap.prepare_cancel(ctx15.e, ctx15.c, ctx15.s, actor=drv, idempotency_key=key(), claim_id=h.claim_id)
            assert cap.cancel_booking(ctx15.e, ctx15.c, ctx15.s, actor=drv, idempotency_key=key(), token=p.token,
                                      explicit_yes=True).outcome == R.CANCELLED
        elif how == "no_show":
            ctx15.confirm(h.claim_id)
            ctx15.op(cap.mark_no_show, h.claim_id)
        else:
            cap.cancel_for_shipment(ctx15.e, ctx15.c, ctx15.s, actor=SYS_ACTOR, idempotency_key=key(), shipment_id=a)
    assert len(statuses(w, h.claim_id)) == 1 and statuses(w, h.claim_id) <= {"RELEASED", "EXPIRED", "REJECTED", "CANCELLED", "NO_SHOW"}
    free = w.q("""SELECT count(*) AS n FROM appointment_slots s WHERE s.slot_id = ANY(:ids) AND NOT EXISTS (
                  SELECT 1 FROM capacity_claims c WHERE c.slot_id = s.slot_id AND c.status IN
                  ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS'))""", ids=ids)[0]["n"]
    assert free == 4
    if how not in ("no_show",):  # a no-show slot is in the past of the driver, others can hold it again at once
        again = hold_at(ctx15, other, 9)
        assert again.outcome == R.HELD and again.dock_code == "D1"


def test_partial_failure_rolls_the_whole_run_back(ctx15, monkeypatch):
    w = ctx15.w
    (sid,) = w.shipments()
    h = hold_at(ctx15, sid, 9)
    real = service.write_outbox

    def boom(conn, clock, **kw):
        if kw["event_type"] == "BOOKING_REQUESTED":
            raise RuntimeError("outbox down")
        return real(conn, clock, **kw)

    monkeypatch.setattr(service, "write_outbox", boom)
    with pytest.raises(RuntimeError):
        ctx15.request(h.claim_id, sid)
    monkeypatch.undo()
    assert statuses(w, h.claim_id) == {"HELD"} and w.count("appointments", "shipment_id = :s", s=sid) == 0


def test_a_failed_hold_rolls_back_every_row(ctx15, monkeypatch):
    w = ctx15.w
    (sid,) = w.shipments()
    n = w.count("capacity_claims")
    monkeypatch.setattr(service, "write_audit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("audit down")))
    with pytest.raises(RuntimeError):
        hold_at(ctx15, sid, 9)
    monkeypatch.undo()
    assert w.count("capacity_claims") == n


def test_a_secondary_row_id_finds_its_booking(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    h = hold_at(ctx15, sid, 9)
    secondary = rows(w, h.claim_id)[2]["claim_id"]
    r = cap.release_hold(ctx15.e, ctx15.c, ctx15.s, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=secondary)
    assert r.outcome == R.RELEASED and r.claim_id == h.claim_id and statuses(w, h.claim_id) == {"RELEASED"}


# ---- ops on runs -------------------------------------------------------------------------------------------

def test_confirm_to_a_target_run_moves_every_row(ctx15):
    w = ctx15.w
    a, b = w.shipments(2)
    h = hold_at(ctx15, a, 9)
    ctx15.request(h.claim_id, a)
    old_ids = list(h.slot_ids)
    r = ctx15.confirm(h.claim_id, target=w.slot(1, 10, 15))  # D2 at 10:15
    assert r.outcome == R.CONFIRMED and r.dock_code == "D2" and r.window_start == ist(10, 15) and r.slot_count == 4
    found = rows(w, h.claim_id)
    assert [x["slot_id"] for x in found] == [w.slot(1, 10, m) for m in (15, 30, 45)] + [w.slot(1, 11, 0)]
    assert w.appt(found[0]["appointment_id"])["slot_id"] == w.slot(1, 10, 15)
    assert hold_at(ctx15, b, 9).slot_ids == tuple(old_ids)  # the old run is free again


def test_confirm_target_that_overlaps_a_taken_run_is_refused_and_untouched(ctx15):
    w = ctx15.w
    a, b = w.shipments(2)
    taken = hold_at(ctx15, b, 10)  # D1 10:00-11:00
    h = hold_at(ctx15, a, 9)
    ctx15.request(h.claim_id, a)
    before = [dict(x) for x in rows(w, h.claim_id)]
    r = ctx15.confirm(h.claim_id, target=w.slot(0, 10, 30))  # overlaps b's run on D1
    assert r.outcome == R.SLOT_NOT_FREE and [dict(x) for x in rows(w, h.claim_id)] == before
    assert r.outcome != R.CONFIRMED and statuses(w, taken.claim_id) == {"HELD"}


def test_reassign_a_confirmed_run_and_the_booking_stays_one_run(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    h = hold_at(ctx15, sid, 9)
    ctx15.request(h.claim_id, sid)
    ctx15.confirm(h.claim_id)
    r = cap.reassign_booking(ctx15.e, ctx15.c, ctx15.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=h.claim_id,
                             target_start_slot_id=w.slot(1, 11), reason="dock D1 down")
    assert r.outcome == R.CONFIRMED and r.dock_code == "D2" and r.slot_count == 4
    assert len(rows(w, h.claim_id)) == 4 and statuses(w, h.claim_id) == {"CONFIRMED"}
    moved = w.one("SELECT payload FROM outbox WHERE event_type = 'BOOKING_MOVED' AND aggregate_id = :c", c=h.claim_id)["payload"]
    assert moved["slot_count"] == 4 and len(moved["slot_ids"]) == 4


def test_ops_can_shift_a_booking_by_one_slot_onto_its_own_slots(ctx15):
    """B4.1 fix 8: the booking's own rows are excluded from the free check, so a 15-minute shift is allowed."""
    w = ctx15.w
    a, other = w.shipments(2)
    h = hold_at(ctx15, a, 9)
    ctx15.request(h.claim_id, a)
    ctx15.confirm(h.claim_id)
    old_first = h.slot_ids[0]
    shift = cap.reassign_booking(ctx15.e, ctx15.c, ctx15.s, actor=OPS_ACTOR, idempotency_key=key(),
                                 claim_id=h.claim_id, target_start_slot_id=w.slot(0, 9, 15), reason="shift")
    assert shift.outcome == R.CONFIRMED and shift.window_start == ist(9, 15) and shift.window_end == ist(10, 15)
    found = rows(w, h.claim_id)
    assert [x["slot_id"] for x in found] == [w.slot(0, 9, m) for m in (15, 30, 45)] + [w.slot(0, 10, 0)]
    assert w.appt(found[0]["appointment_id"])["slot_id"] == w.slot(0, 9, 15) and statuses(w, h.claim_id) == {"CONFIRMED"}
    # the vacated first slot is free again, the others still belong to the booking
    assert w.count("capacity_claims", "slot_id = :s AND status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')", s=old_first) == 0
    # and back one slot earlier
    back = cap.reassign_booking(ctx15.e, ctx15.c, ctx15.s, actor=OPS_ACTOR, idempotency_key=key(),
                                claim_id=h.claim_id, target_start_slot_id=w.slot(0, 9), reason="back")
    assert back.outcome == R.CONFIRMED and back.window_start == ist(9)
    # a different booking's slots still block a shift
    ob = hold_at(ctx15, other, 10, 15)  # D1 10:15-11:15 overlaps the shift target 09:30-10:30
    assert ob.dock_code == "D1"
    blocked = cap.reassign_booking(ctx15.e, ctx15.c, ctx15.s, actor=OPS_ACTOR, idempotency_key=key(),
                                   claim_id=h.claim_id, target_start_slot_id=w.slot(0, 9, 30), reason="shift")
    assert blocked.outcome == R.SLOT_NOT_FREE and statuses(w, h.claim_id) == {"CONFIRMED"}


def test_moving_a_long_run_recreates_its_secondary_rows(make_world, cap_engine, clock, settings):
    w = make_world(docks=1, hours=range(8, 12), slot_minutes=15)
    ctx = Ctx(w, cap_engine, clock, settings)
    (sid,) = w.shipments(unload_min=100)  # needs 105 -> 7 slots of 15
    h = hold_at(ctx, sid, 8)
    assert h.slot_count == 7
    ctx.request(h.claim_id, sid)
    r = ctx.confirm(h.claim_id, target=w.slot(0, 10))  # later on the same dock, no overlap with its own slots
    assert r.outcome == R.CONFIRMED and r.slot_count == 7 and len(rows(w, h.claim_id)) == 7
    assert [x["slot_id"] for x in rows(w, h.claim_id)][0] == w.slot(0, 10)
    # a shift onto its own slots is fine; a start that would run past the slots ends is refused untouched
    late = cap.reassign_booking(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=h.claim_id,
                                target_start_slot_id=w.slot(0, 11, 30), reason="x")
    assert late.outcome == R.NOT_FEASIBLE and len(rows(w, h.claim_id)) == 7


def test_swap_of_runs_releases_the_whole_old_run_when_the_new_one_is_confirmed(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    old = ctx15.booked(sid, 9)
    old_rows = rows(w, old)
    assert len(old_rows) == 4 and statuses(w, old) == {"CONFIRMED"}
    h = hold_at(ctx15, sid, 11)
    ctx15.request(h.claim_id, sid)
    assert statuses(w, old) == {"CONFIRMED"}  # untouched until ops confirms
    r = ctx15.confirm(h.claim_id)
    assert r.outcome == R.CONFIRMED and r.detail["swapped_claim_id"] == old
    assert statuses(w, old) == {"CANCELLED"} and statuses(w, h.claim_id) == {"CONFIRMED"}
    assert w.appt(old_rows[0]["appointment_id"])["cancellation_reason"] == "REBOOK_SWAP"


def test_book_initial_books_a_run(ctx15):
    w = ctx15.w
    (sid,) = w.shipments(unload_min=75)
    r = cap.book_initial(ctx15.e, ctx15.c, ctx15.s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=sid,
                         start_slot_id=w.slot(0, 9))
    assert r.outcome == R.CONFIRMED and r.slot_count == 6 and r.window_end == ist(10, 30)
    assert statuses(w, r.claim_id) == {"CONFIRMED"} and w.appt(r.appointment_id)["booking_source"] == "PLANNER"
    (other,) = w.shipments()
    clash = cap.book_initial(ctx15.e, ctx15.c, ctx15.s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=other,
                             start_slot_id=w.slot(0, 10))  # overlaps the end of the first run
    assert clash.outcome == R.SLOT_NOT_FREE


def test_seed_style_single_slot_booking_is_a_run_of_one(ctx15):
    w = ctx15.w
    (sid,) = w.shipments(unload_min=10)
    r = cap.book_initial(ctx15.e, ctx15.c, ctx15.s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=sid,
                         start_slot_id=w.slot(0, 9))
    assert r.slot_count == 1 and len(rows(w, r.claim_id)) == 1


# ---- invariants --------------------------------------------------------------------------------------------

def test_invariants_detect_a_broken_run(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    h = hold_at(ctx15, sid, 9)
    victim = rows(w, h.claim_id)[2]["claim_id"]
    from setuhaul.capacity import violations
    with ctx15.e.begin() as c:  # the DB itself does not stop a status disagreement inside a run: the check must
        c.execute(text("UPDATE capacity_claims SET status = 'RELEASED' WHERE claim_id = CAST(:c AS uuid)"), {"c": victim})
    try:
        with ctx15.e.connect() as c:
            assert "booking_rows_disagree" in violations(c)
    finally:
        with ctx15.e.begin() as c:
            c.execute(text("UPDATE capacity_claims SET status = 'HELD' WHERE claim_id = CAST(:c AS uuid)"), {"c": victim})


def test_db_rejects_bad_run_shapes(ctx15):
    w = ctx15.w
    (sid,) = w.shipments()
    h = hold_at(ctx15, sid, 9)
    with pytest.raises(Exception) as dup:  # (booking_ref, run_index) is unique
        with ctx15.e.begin() as c:
            c.execute(text("""INSERT INTO capacity_claims (booking_ref, run_index, run_length, shipment_id, slot_id,
                              facility_id, window_start, window_end, status, expires_at, created_by_type, created_at, updated_at)
                              SELECT booking_ref, 1, run_length, shipment_id, :s, facility_id, window_start, window_end,
                                     'HELD', expires_at, created_by_type, created_at, updated_at
                              FROM capacity_claims WHERE claim_id = CAST(:c AS uuid)"""),
                      {"s": w.slot(1, 12), "c": h.claim_id})
    assert "uq_claim_booking_run" in str(dup.value) or "fk_claim_slot_window" in str(dup.value)
    with pytest.raises(Exception) as bounds:  # 0 <= run_index < run_length
        with ctx15.e.begin() as c:
            c.execute(text("UPDATE capacity_claims SET run_index = 9 WHERE claim_id = CAST(:c AS uuid)"), {"c": h.claim_id})
    assert "ck_claim_run_bounds" in str(bounds.value)


# ---- max_run_slots (config, default 8 = 120 min on a 15-min grid) --------------------------------------------

def test_max_run_slots_default_is_eight():
    assert Settings().max_run_slots == 8


@pytest.mark.parametrize("slot_min,unload,ok", [
    (15, 110, True),    # 115 min -> exactly 8 slots
    (15, 116, False),   # 121 min -> 9 slots: rejected
    (60, 110, False),   # 115 min on 60-min seed-style slots = 2 slots: fine (cap is per base slot, see below)
])
def test_run_cap_boundary(make_world, cap_engine, clock, settings, slot_min, unload, ok):
    ctx = Ctx(make_world(docks=1, hours=range(6, 16), slot_minutes=slot_min), cap_engine, clock, settings)
    (sid,) = ctx.w.shipments(unload_min=unload)
    r = hold_at(ctx, sid, 8)
    if slot_min == 60:
        assert r.outcome == R.HELD and r.slot_count == 2
    elif ok:
        assert r.outcome == R.HELD and r.slot_count == 8
    else:
        assert r.outcome == R.NOT_FEASIBLE and "RUN_EXCEEDS_MAX_SLOTS" in r.reasons
        assert ctx.w.q("SELECT 1 FROM capacity_claims WHERE shipment_id = :s", s=sid) == []


def test_run_cap_is_configurable_and_applies_to_60_min_slots(make_world, cap_engine, clock):
    ctx = Ctx(make_world(docks=1, hours=range(6, 20), slot_minutes=60), cap_engine, clock, Settings(max_run_slots=1))
    (sid,) = ctx.w.shipments(unload_min=75)  # needs 2 x 60 min
    r = hold_at(ctx, sid, 8)
    assert r.outcome == R.NOT_FEASIBLE and "RUN_EXCEEDS_MAX_SLOTS" in r.reasons
