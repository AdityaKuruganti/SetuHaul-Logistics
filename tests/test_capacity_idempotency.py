"""B4: idempotency. Same key + same request -> the stored result and no second effect; same key + a different
request -> IDEMPOTENCY_KEY_REUSED. Covered for every write operation."""
from __future__ import annotations

import threading
from dataclasses import replace
from datetime import timedelta

import pytest

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from setuhaul.clock import FakeClock
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, SYS_ACTOR, ist, key
from tests.test_capacity_bookings import Ctx


def A(ctx, fn, actor, **kw):
    """A call factory: key -> result."""
    return lambda k: fn(ctx.e, ctx.c, ctx.s, actor=actor, idempotency_key=k, **kw)


def scenario_hold(ctx):
    a, = ctx.w.shipments()
    return (A(ctx, cap.hold_window, DRIVER_OF(a), shipment_id=a, **ctx.w.window_kwargs(9)),
            A(ctx, cap.hold_window, DRIVER_OF(a), shipment_id=a, **ctx.w.window_kwargs(10)))


def scenario_release(ctx):
    a, b = ctx.w.shipments(2)
    ca, cb = ctx.hold(a).claim_id, ctx.hold(b).claim_id
    return (A(ctx, cap.release_hold, DRIVER_OF(a), claim_id=ca), A(ctx, cap.release_hold, DRIVER_OF(a), claim_id=cb))


def scenario_expire(ctx):
    a, b = ctx.w.shipments(2)
    ha, hb = ctx.hold(a), ctx.hold(b)
    ctx.c.set(ha.expires_at + timedelta(minutes=1))
    return (A(ctx, cap.expire_hold, SYS_ACTOR, claim_id=ha.claim_id), A(ctx, cap.expire_hold, SYS_ACTOR, claim_id=hb.claim_id))


def scenario_request(ctx):
    a, b = ctx.w.shipments(2)
    ca, cb = ctx.hold(a).claim_id, ctx.hold(b).claim_id
    return (A(ctx, cap.request_booking, DRIVER_OF(a), claim_id=ca), A(ctx, cap.request_booking, DRIVER_OF(a), claim_id=cb))


def scenario_confirm(ctx):
    a, b = ctx.w.shipments(2)
    ca, cb = ctx.requested(a), ctx.requested(b)
    return (A(ctx, cap.confirm_booking, OPS_ACTOR, claim_id=ca), A(ctx, cap.confirm_booking, OPS_ACTOR, claim_id=cb))


def scenario_reject(ctx):
    a, b = ctx.w.shipments(2)
    ca, cb = ctx.requested(a), ctx.requested(b)
    return (A(ctx, cap.reject_booking, OPS_ACTOR, claim_id=ca, reason="r"),
            A(ctx, cap.reject_booking, OPS_ACTOR, claim_id=ca, reason="a different reason"))


def scenario_book_initial(ctx):
    a, = ctx.w.shipments()
    return (A(ctx, cap.book_initial, OPS_ACTOR, shipment_id=a, start_slot_id=ctx.w.slot(0, 9)),
            A(ctx, cap.book_initial, OPS_ACTOR, shipment_id=a, start_slot_id=ctx.w.slot(1, 9)))


def scenario_reassign(ctx):
    a, = ctx.w.shipments()
    ca = ctx.confirmed(a)
    return (A(ctx, cap.reassign_booking, OPS_ACTOR, claim_id=ca, target_start_slot_id=ctx.w.slot(1, 9), reason="r"),
            A(ctx, cap.reassign_booking, OPS_ACTOR, claim_id=ca, target_start_slot_id=ctx.w.slot(2, 9), reason="r"))


def scenario_prepare(ctx):
    a, = ctx.w.shipments()
    ca = ctx.confirmed(a, 12)
    b, = ctx.w.shipments()
    cb = ctx.confirmed(b, 13)
    return (A(ctx, cap.prepare_cancel, DRIVER_OF(a), claim_id=ca), A(ctx, cap.prepare_cancel, DRIVER_OF(b), claim_id=cb))


def scenario_cancel(ctx):
    a, = ctx.w.shipments()
    drv = DRIVER_OF(a)
    ca = ctx.confirmed(a, 12)
    t1 = cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=drv, idempotency_key=key(), claim_id=ca).token
    t2 = cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=drv, idempotency_key=key(), claim_id=ca).token
    return (A(ctx, cap.cancel_booking, drv, token=t1, explicit_yes=True),
            A(ctx, cap.cancel_booking, drv, token=t2, explicit_yes=True))


def lifecycle(fn, prep):
    def scenario(ctx):
        a, b = ctx.w.shipments(2)
        ca, cb = ctx.booked(a, 9), ctx.booked(b, 10)
        if prep:
            ctx.op(prep, ca)
            ctx.op(prep, cb)
        return (A(ctx, fn, SYS_ACTOR, claim_id=ca), A(ctx, fn, SYS_ACTOR, claim_id=cb))
    return scenario


def scenario_cancel_shipment(ctx):
    a, b = ctx.w.shipments(2)
    ctx.confirmed(a)
    ctx.confirmed(b, 10)
    return (A(ctx, cap.cancel_for_shipment, SYS_ACTOR, shipment_id=a), A(ctx, cap.cancel_for_shipment, SYS_ACTOR, shipment_id=b))


SCENARIOS = {
    "hold_window": scenario_hold, "release_hold": scenario_release, "expire_hold": scenario_expire,
    "request_booking": scenario_request, "confirm_booking": scenario_confirm, "reject_booking": scenario_reject,
    "book_initial": scenario_book_initial, "reassign_booking": scenario_reassign, "prepare_cancel": scenario_prepare,
    "cancel_booking": scenario_cancel, "start_unloading": lifecycle(cap.start_unloading, None),
    "complete": lifecycle(cap.complete, cap.start_unloading), "mark_no_show": lifecycle(cap.mark_no_show, None),
    "cancel_for_shipment": scenario_cancel_shipment,
}


def totals(w):
    return {t: w.count(t) for t in ("capacity_claims", "appointments", "audit_log", "outbox", "cancel_confirmations",
                                    "escalations", "idempotency_keys")}


@pytest.mark.parametrize("op", sorted(SCENARIOS))
def test_replay_returns_same_result_with_no_second_effect(world, cap_engine, settings, op):
    ctx = Ctx(world, cap_engine, FakeClock(NOW), settings)
    call, other = SCENARIOS[op](ctx)
    k = key("idem")
    first = call(k)
    assert not first.replayed
    after_first = totals(world)
    second = call(k)
    assert second.replayed is True
    assert replace(second, replayed=False) == first  # field for field the same answer (same claim id, token, ...)
    third = call(k)
    assert third.replayed and replace(third, replayed=False) == first
    assert totals(world) == after_first  # no second claim, appointment, audit row, outbox event, token, escalation


@pytest.mark.parametrize("op", sorted(SCENARIOS))
def test_same_key_different_request_is_refused(world, cap_engine, settings, op):
    ctx = Ctx(world, cap_engine, FakeClock(NOW), settings)
    call, other = SCENARIOS[op](ctx)
    k = key("idem")
    first = call(k)
    after_first = totals(world)
    clash = other(k)
    assert clash.outcome == R.IDEMPOTENCY_KEY_REUSED and clash.detail["original_operation"] == op
    assert totals(world) == after_first
    assert call(k).replayed and replace(call(k), replayed=False) == first  # the original key still replays


def test_a_key_is_bound_to_its_operation(world, cap_engine, clock, settings):
    ctx = Ctx(world, cap_engine, clock, settings)
    a, = world.shipments()
    k = key("shared")
    h = cap.hold_window(cap_engine, clock, settings, actor=DRIVER_OF(a), idempotency_key=k, shipment_id=a, **world.window_kwargs(9))
    r = cap.release_hold(cap_engine, clock, settings, actor=DRIVER_OF(a), idempotency_key=k, claim_id=h.claim_id)
    assert r.outcome == R.IDEMPOTENCY_KEY_REUSED
    assert world.claim(h.claim_id)["status"] == "HELD"


def test_replay_of_an_earlier_step_survives_later_state_changes(world, cap_engine, clock, settings):
    """request_booking retried after ops already confirmed: the driver gets the original REQUESTED answer,
    not an INVALID_STATE."""
    ctx = Ctx(world, cap_engine, clock, settings)
    a, = world.shipments()
    h = ctx.hold(a)
    k = key("req")
    call = A(ctx, cap.request_booking, DRIVER_OF(a), claim_id=h.claim_id)
    first = call(k)
    assert ctx.confirm(h.claim_id).outcome == R.CONFIRMED
    again = call(k)
    assert again.outcome == R.REQUESTED and again.replayed
    now_illegal = call(key("new"))  # a genuinely new request is no longer possible
    assert now_illegal.outcome == R.INVALID_STATE and now_illegal.status == "CONFIRMED"


def test_window_taken_is_stored_and_replayed_after_rollback(world, cap_engine, clock, settings):
    ctx = Ctx(world, cap_engine, clock, settings)
    a, b = world.shipments(2)
    world.leave_free(9, 1)
    ha = ctx.hold(a, 9)
    k = key("b")
    call = A(ctx, cap.hold_window, DRIVER_OF(b), shipment_id=b, **world.window_kwargs(9))
    first = call(k)
    assert first.outcome == R.WINDOW_TAKEN and first.alternatives
    assert world.count("idempotency_keys", "key = :k", k=k) == 1  # stored by the follow-up transaction
    ctx.op(cap.release_hold, ha.claim_id, actor=DRIVER_OF(a))  # the window is free again
    replay = call(k)
    assert replay.outcome == R.WINDOW_TAKEN and replay.replayed  # same answer, no second attempt
    assert replace(replay, replayed=False) == first
    assert call(key("fresh")).outcome == R.HELD  # a new key is a new decision


def test_actor_is_part_of_the_request(world, cap_engine, clock, settings):
    a, = world.shipments()
    k = key("who")
    h = cap.hold_window(cap_engine, clock, settings, actor=DRIVER_OF(a), idempotency_key=k, shipment_id=a, **world.window_kwargs(9))
    r = cap.hold_window(cap_engine, clock, settings, actor=cap.Actor(cap.SYSTEM, "someone-else"), idempotency_key=k,
                        shipment_id=a, **world.window_kwargs(9))
    assert h.outcome == R.HELD and r.outcome == R.IDEMPOTENCY_KEY_REUSED


def test_missing_key_is_a_programming_error(world, cap_engine, clock, settings):
    a, = world.shipments()
    with pytest.raises(ValueError):
        cap.hold_window(cap_engine, clock, settings, actor=DRIVER_OF(a), idempotency_key="", shipment_id=a,
                        **world.window_kwargs(9))


def test_same_key_retried_concurrently_makes_one_claim(world, make_world, cap_engine, clock, settings):
    """10 simultaneous retries of the SAME request (a double-tapped message): one claim, identical answers."""
    from sqlalchemy import create_engine
    a, = world.shipments()
    engine = create_engine(cap_engine.url, pool_size=12, max_overflow=0)
    try:
        k = key("dup")
        barrier = threading.Barrier(10)
        out, errors = [], []

        def run():
            try:
                barrier.wait()
                out.append(cap.hold_window(engine, clock, settings, actor=DRIVER_OF(a), idempotency_key=k,
                                           shipment_id=a, **world.window_kwargs(9)))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        engine.dispose()
    assert not errors, errors
    assert {r.outcome for r in out} == {R.HELD} and len({r.claim_id for r in out}) == 1
    assert sum(not r.replayed for r in out) == 1
    assert world.count("capacity_claims", "shipment_id = :s", s=a) == 1
