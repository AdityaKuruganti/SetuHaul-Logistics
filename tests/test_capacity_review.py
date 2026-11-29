"""B4 review fixes: confirm re-check, idempotency storage classes, ownership, INVALID_STATE races, the
connection-level API, undo transitions, orphan appointments."""
from __future__ import annotations

import inspect
from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import results as R, service
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, SYS_ACTOR, ist, key
from tests.test_capacity_bookings import Ctx


@pytest.fixture
def ctx(world, cap_engine, clock, settings):
    return Ctx(world, cap_engine, clock, settings)


# ---- 1. confirm re-checks feasibility ----------------------------------------------------------------------

def test_confirm_refused_when_the_slot_stopped_being_feasible(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.requested(sid, hour=9)
    with ctx.e.begin() as c:  # ops takes a while; meanwhile the truck's ETA slips past the slot
        c.execute(text("""INSERT INTO eta_updates (eta_update_id, shipment_id, source_type, declared_eta_ts,
                          confidence_code, created_at) VALUES (:e, :s, 'DRIVER_DECLARED', :eta, 'HIGH', :now)"""),
                  {"e": f"ETA-C{w.n}", "s": sid, "eta": ist(9, 30), "now": NOW + timedelta(minutes=1)})
    ctx.c.advance(minutes=2)
    before = dict(w.claim(cid))
    r = ctx.confirm(cid)
    assert r.outcome == R.NOT_FEASIBLE and "ETA_TOO_LATE" in r.reasons
    assert dict(w.claim(cid)) == before and w.appt(before["appointment_id"])["appointment_status"] == "PENDING_CONFIRMATION"
    # ops can reassign to a slot that works
    r2 = ctx.confirm(cid, target=w.slot(1, 11))
    assert r2.outcome == R.CONFIRMED and r2.dock_code == "D2"


def test_manual_approval_is_not_a_refusal_and_is_recorded(make_world, cap_engine, clock, settings):
    world = make_world(docks=2, hours=range(7, 22))
    with cap_engine.begin() as c:
        c.execute(text("""INSERT INTO facility_rules (rule_id, facility_id, rule_type, rule_value, description,
                          effective_from, active_flag) VALUES (:r, :f, 'LAST_NEW_START_TIME', '20:00', 'test',
                          '2026-01-01', true)"""), {"r": f"RULE-W{world.n}", "f": world.facility_id})
    ctx = Ctx(world, cap_engine, clock, settings)
    (sid,) = world.shipments()
    cid = ctx.requested(sid, hour=21)
    r = ctx.confirm(cid)
    assert r.outcome == R.CONFIRMED and r.needs_manual_approval and "AFTER_LAST_NEW_START" in r.warnings
    audit = world.one("SELECT after FROM audit_log WHERE action = 'BOOKING_CONFIRMED' AND entity_id = :e", e=cid)["after"]
    assert audit["needs_manual_approval"] is True and audit["manual_approval_by_ops_confirm"] is True


# ---- 2. idempotency storage classes ------------------------------------------------------------------------

def test_every_outcome_is_classified_for_storage():
    outcomes = {n for n, v in vars(R).items() if n.isupper() and isinstance(v, str) and v == n}
    assert outcomes == set(R.STORE_RESULT), outcomes ^ set(R.STORE_RESULT)
    transient = {o for o, final in R.STORE_RESULT.items() if not final}
    assert {R.NOT_EXPIRED, R.REQUEST_PENDING, R.ORDER_NOT_BOOKABLE, R.SLOT_NOT_FREE, R.ESCALATE} <= transient
    assert {R.WINDOW_TAKEN, R.NOT_FEASIBLE, R.TOKEN_INVALID, R.HELD, R.CONFIRMED, R.INVALID_STATE} <= set(R.STORE_RESULT) - transient


def test_expire_hold_before_expiry_is_not_stored_and_same_key_works_later(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    h = ctx.hold(sid)
    k = key("exp")
    call = lambda: cap.expire_hold(ctx.e, ctx.c, ctx.s, actor=SYS_ACTOR, idempotency_key=k, claim_id=h.claim_id)  # noqa: E731
    first = call()
    assert first.outcome == R.NOT_EXPIRED and w.count("idempotency_keys", "key = :k", k=k) == 0
    ctx.c.set(h.expires_at)
    second = call()
    assert second.outcome == R.EXPIRED and not second.replayed
    assert call().replayed  # the final answer is stored


def test_transient_refusals_are_never_stored(ctx):
    w = ctx.w
    a, b, c = w.shipments(3)
    keys = {}

    def k(name):
        keys[name] = key(name)
        return keys[name]

    h = ctx.hold(a)
    ctx.request(h.claim_id, a)
    assert cap.hold_window(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(a), idempotency_key=k("pending"), shipment_id=a,
                           **w.window_kwargs(11)).outcome == R.REQUEST_PENDING
    w.invalidate(b)
    assert cap.hold_window(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(b), idempotency_key=k("order"), shipment_id=b,
                           **w.window_kwargs(11)).outcome == R.ORDER_NOT_BOOKABLE
    w.set_slot_status(2, 17, "BLOCKED")
    assert cap.book_initial(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=k("slot"), shipment_id=c,
                            start_slot_id=w.slot(2, 17)).outcome == R.NOT_FEASIBLE  # final: stored
    cid = ctx.confirmed(c, 12)
    other = w.shipments()[0]
    ctx.booked(other, 13)
    assert cap.reassign_booking(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=k("notfree"), claim_id=cid,
                                target_start_slot_id=w.slot(0, 13), reason="x").outcome == R.SLOT_NOT_FREE
    ctx.c.set(ist(12, 1))
    assert cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(c), idempotency_key=k("esc"), claim_id=cid).outcome == R.ESCALATE
    for name in ("pending", "order", "notfree", "esc"):
        assert w.count("idempotency_keys", "key = :k", k=keys[name]) == 0, name
    assert w.count("idempotency_keys", "key = :k", k=keys["slot"]) == 1


# ---- 3. ownership and actor_ref ------------------------------------------------------------------------------

def test_driver_operations_check_ownership(ctx):
    w = ctx.w
    a, b = w.shipments(2)
    other = DRIVER_OF(b)
    h = ctx.hold(a, 9)
    cid_req = ctx.requested(b, 12)  # b owns this one; a's driver may not touch it
    r = cap.hold_window(ctx.e, ctx.c, ctx.s, actor=other, idempotency_key=key(), shipment_id=a, **w.window_kwargs(10))
    assert r.outcome == R.NOT_YOUR_BOOKING
    r = cap.release_hold(ctx.e, ctx.c, ctx.s, actor=other, idempotency_key=key(), claim_id=h.claim_id)
    assert r.outcome == R.NOT_YOUR_BOOKING and w.claim(h.claim_id)["status"] == "HELD"
    r = cap.request_booking(ctx.e, ctx.c, ctx.s, actor=other, idempotency_key=key(), claim_id=h.claim_id)
    assert r.outcome == R.NOT_YOUR_BOOKING and w.claim(h.claim_id)["status"] == "HELD"
    r = cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(a), idempotency_key=key(), claim_id=cid_req)
    assert r.outcome == R.NOT_YOUR_BOOKING and w.count("cancel_confirmations") >= 0
    assert w.count("capacity_claims", "shipment_id = :s", s=a) == 1  # nothing else was written for a


def test_cancel_rechecks_ownership_if_the_driver_was_reassigned(ctx):
    w = ctx.w
    a, b = w.shipments(2)
    drv = DRIVER_OF(a)
    cid = ctx.confirmed(a, 12)
    p = cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=drv, idempotency_key=key(), claim_id=cid)
    with ctx.e.begin() as c:  # dispatch gives the load to another driver
        c.execute(text("UPDATE shipments SET driver_id = :d WHERE shipment_id = :s"),
                  {"d": DRIVER_OF(b).actor_ref, "s": a})
    r = cap.cancel_booking(ctx.e, ctx.c, ctx.s, actor=drv, idempotency_key=key(), token=p.token, explicit_yes=True)
    assert r.outcome == R.NOT_YOUR_BOOKING and w.claim(cid)["status"] == "CONFIRMED"
    assert w.one("SELECT used_at FROM cancel_confirmations WHERE token = :t", t=p.token)["used_at"] is None


@pytest.mark.parametrize("actor", [cap.Actor(cap.DRIVER, None), cap.Actor(cap.DRIVER, " "), cap.Actor(cap.OPS, ""),
                                   cap.Actor(cap.OPS, None)])
def test_driver_and_ops_actors_need_an_actor_ref(ctx, actor):
    (sid,) = ctx.w.shipments()
    with pytest.raises(ValueError):
        if actor.actor_type == cap.OPS:
            cap.book_initial(ctx.e, ctx.c, ctx.s, actor=actor, idempotency_key=key(), shipment_id=sid, start_slot_id=ctx.w.slot(0, 9))
        else:
            cap.hold_window(ctx.e, ctx.c, ctx.s, actor=actor, idempotency_key=key(), shipment_id=sid, **ctx.w.window_kwargs(9))
    assert ctx.w.count("capacity_claims", "shipment_id = :s", s=sid) == 0


# ---- 4. ordinary races are typed results --------------------------------------------------------------------

def test_races_return_invalid_state_with_the_current_status(ctx):
    w = ctx.w
    a, b, c = w.shipments(3)
    drv = DRIVER_OF(a)
    h = ctx.hold(a)
    k = key("rel")
    rel = lambda: cap.release_hold(ctx.e, ctx.c, ctx.s, actor=drv, idempotency_key=k, claim_id=h.claim_id)  # noqa: E731
    assert rel().outcome == R.RELEASED
    twice = cap.release_hold(ctx.e, ctx.c, ctx.s, actor=drv, idempotency_key=key(), claim_id=h.claim_id)
    assert twice.outcome == R.INVALID_STATE and twice.status == "RELEASED"
    assert rel().outcome == R.RELEASED and rel().replayed  # the first answer still replays for the same key
    # request after the sweeper expired the hold
    hb = ctx.hold(b)
    ctx.c.set(hb.expires_at)
    ctx.op(cap.expire_hold, hb.claim_id)
    late = cap.request_booking(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(b), idempotency_key=key(), claim_id=hb.claim_id)
    assert late.outcome == R.INVALID_STATE and late.status == "EXPIRED"
    # confirm after the driver cancelled
    ctx.c.set(NOW)
    cid = ctx.requested(c, 14)
    p = cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(c), idempotency_key=key(), claim_id=cid)
    cap.cancel_booking(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(c), idempotency_key=key(), token=p.token, explicit_yes=True)
    r = ctx.confirm(cid)
    assert r.outcome == R.INVALID_STATE and r.status == "CANCELLED"
    assert R.is_final(R.INVALID_STATE)


# ---- 5. connection-level API --------------------------------------------------------------------------------

def test_in_tx_functions_compose_in_the_callers_transaction(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    drv = DRIVER_OF(sid)
    with ctx.e.begin() as conn:  # hold + request as ONE transaction of the caller
        h = cap.hold_window_in_tx(conn, ctx.c, ctx.s, actor=drv, shipment_id=sid, **w.window_kwargs(9))
        r = cap.request_booking_in_tx(conn, ctx.c, ctx.s, actor=drv, claim_id=h.claim_id)
        c = cap.confirm_booking_in_tx(conn, ctx.c, ctx.s, actor=OPS_ACTOR, claim_id=h.claim_id)
        assert (h.outcome, r.outcome, c.outcome) == (R.HELD, R.REQUESTED, R.CONFIRMED)
    assert w.claim(h.claim_id)["status"] == "CONFIRMED"
    with ctx.e.begin() as conn:
        assert cap.start_unloading_in_tx(conn, ctx.c, ctx.s, actor=SYS_ACTOR, claim_id=h.claim_id).outcome == R.IN_PROGRESS
        assert cap.complete_in_tx(conn, ctx.c, ctx.s, actor=SYS_ACTOR, claim_id=h.claim_id).outcome == R.COMPLETED
    assert w.claim(h.claim_id)["status"] == "COMPLETED"


def test_in_tx_refusal_rolls_back_the_callers_whole_transaction(ctx):
    w = ctx.w
    a, b = w.shipments(2)
    w.leave_free(9, 1)
    ctx.hold(a, 9)
    n = w.count("capacity_claims")
    with pytest.raises(cap.Refusal) as exc:
        with ctx.e.begin() as conn:
            cap.hold_window_in_tx(conn, ctx.c, ctx.s, actor=DRIVER_OF(b), shipment_id=b, **w.window_kwargs(10))  # ok
            cap.hold_window_in_tx(conn, ctx.c, ctx.s, actor=DRIVER_OF(b), shipment_id=b, **w.window_kwargs(9))  # taken
    assert exc.value.result.outcome == R.WINDOW_TAKEN
    assert w.count("capacity_claims") == n  # the first hold of the same transaction is gone too


def test_every_operation_has_an_in_tx_twin():
    for name in ("hold_window", "release_hold", "expire_hold", "request_booking", "confirm_booking",
                 "reassign_booking", "reject_booking", "book_initial", "prepare_cancel", "cancel_booking",
                 "start_unloading", "complete", "mark_no_show", "undo_start_unloading", "undo_complete",
                 "cancel_for_shipment"):
        fn = getattr(cap, f"{name}_in_tx")
        assert next(iter(inspect.signature(fn).parameters)) == "conn", name


# ---- 6. undo ----------------------------------------------------------------------------------------------

def test_undo_start_unloading_inside_the_window(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.booked(sid)
    aid = w.claim(cid)["appointment_id"]
    ctx.op(cap.start_unloading, cid)
    ctx.c.advance(minutes=ctx.s.undo_window_min)  # exactly at the limit still counts
    r = ctx.op(cap.undo_start_unloading, cid)
    assert r.outcome == R.CONFIRMED and r.detail["undone"] and w.claim(cid)["status"] == "CONFIRMED"
    assert w.appt(aid)["appointment_status"] == "CONFIRMED" and w.appt(aid)["is_current"] is True
    assert w.count("audit_log", "action = 'CLAIM_UNDO_START_UNLOADING' AND entity_id = :e", e=cid) == 1
    assert ctx.op(cap.start_unloading, cid).outcome == R.IN_PROGRESS  # the real start can be recorded again


def test_undo_window_passed(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.booked(sid)
    ctx.op(cap.start_unloading, cid)
    ctx.c.advance(minutes=ctx.s.undo_window_min, seconds=1)
    before = dict(w.claim(cid))
    r = ctx.op(cap.undo_start_unloading, cid)
    assert r.outcome == R.UNDO_WINDOW_PASSED and dict(w.claim(cid)) == before
    ctx.op(cap.complete, cid)
    ctx.c.advance(minutes=ctx.s.undo_window_min + 1)
    assert ctx.op(cap.undo_complete, cid).outcome == R.UNDO_WINDOW_PASSED
    assert w.claim(cid)["status"] == "COMPLETED"


def test_undo_complete_reopens_the_claim(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.booked(sid)
    aid = w.claim(cid)["appointment_id"]
    ctx.op(cap.start_unloading, cid)
    ctx.op(cap.complete, cid)
    ctx.c.advance(minutes=1)
    r = ctx.op(cap.undo_complete, cid)
    assert r.outcome == R.IN_PROGRESS
    c = w.claim(cid)
    assert (c["status"], c["ended_at"], c["end_reason"]) == ("IN_PROGRESS", None, None)
    assert w.appt(aid)["appointment_status"] == "IN_PROGRESS"


def test_undo_complete_refused_if_the_shipment_got_another_booking_meanwhile(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.booked(sid, 9)
    ctx.op(cap.start_unloading, cid)
    ctx.op(cap.complete, cid)
    ctx.booked(sid, 10)  # ops books a second slot for the same shipment after completion
    r = ctx.op(cap.undo_complete, cid)
    assert r.outcome == R.ALREADY_BOOKED and w.claim(cid)["status"] == "COMPLETED"


def test_undo_is_system_or_ops_only(ctx):
    (sid,) = ctx.w.shipments()
    cid = ctx.booked(sid)
    ctx.op(cap.start_unloading, cid)
    with pytest.raises(cap.ActorNotAllowed):
        ctx.op(cap.undo_start_unloading, cid, actor=DRIVER_OF(sid))


# ---- 9. orphan appointments ---------------------------------------------------------------------------------

@pytest.fixture
def orphan(ctx):
    """An active appointment with no claim (data damage). Always removed again: it violates the invariants."""
    made: list[str] = []

    def make(slot_id: str, shipment_id: str) -> str:
        aid = f"APT-ORPHAN-{ctx.w.n}-{len(made)}"
        with ctx.e.begin() as c:
            c.execute(text("""INSERT INTO appointments (appointment_id, shipment_id, slot_id, appointment_status,
                              booking_source, is_current, booked_at, updated_at)
                              VALUES (:a, :s, :slot, 'CONFIRMED', 'PLANNER', false, :now, :now)"""),
                      {"a": aid, "s": shipment_id, "slot": slot_id, "now": NOW})
        made.append(aid)
        return aid

    yield make
    with ctx.e.begin() as c:
        for aid in made:
            c.execute(text("DELETE FROM appointments WHERE appointment_id = :a"), {"a": aid})


def test_orphan_appointment_blocks_the_slot_everywhere(ctx, orphan):
    w = ctx.w
    a, b, c = w.shipments(3)
    orphan(w.slot(0, 9), c)
    # search counts the window's free slots without the orphan-blocked D1
    res = cap.search_windows(ctx.e, ctx.c, a, after=ist(9), before=ist(10), settings=ctx.s)
    assert res.options[0].free_slots == 2
    h = ctx.hold(a, 9)
    assert h.outcome == R.HELD and h.dock_code == "D2"  # D1 is skipped
    r = cap.book_initial(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=b, start_slot_id=w.slot(0, 9))
    assert r.outcome == R.SLOT_NOT_FREE
    # a reassign onto it is refused as well
    ctx.confirmed(b, 10)
    claim_b = w.one("SELECT claim_id::text AS c FROM capacity_claims WHERE shipment_id = :s AND status = 'CONFIRMED'", s=b)["c"]
    r = cap.reassign_booking(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=claim_b,
                             target_start_slot_id=w.slot(0, 9), reason="x")
    assert r.outcome == R.SLOT_NOT_FREE


def test_request_maps_an_appointment_index_violation_to_slot_not_free(ctx, orphan):
    """An orphan appears on the held slot after the hold was taken: request_booking must refuse cleanly and
    leave the hold exactly as it was (SQLSTATE 23505 on ux_active_appointment_per_slot, not a crash)."""
    w = ctx.w
    a, b = w.shipments(2)
    h = ctx.hold(a, 9)
    orphan(h.slot_id, b)
    r = ctx.request(h.claim_id, a)
    assert r.outcome == R.SLOT_NOT_FREE
    c = w.claim(h.claim_id)
    assert c["status"] == "HELD" and c["appointment_id"] is None
    assert w.count("appointments", "shipment_id = :s", s=a) == 0
