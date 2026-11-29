"""B4: the View 6 state machine, every (claim status x operation) pair.

LEGAL below is written by hand from View 6 and the operations table, independently of states.TRANSITIONS
(a consistency test ties the two together). Legal pairs must succeed and land in the stated status; every
other pair must return the typed result INVALID_STATE (current status attached) and change nothing (claim, appointment, audit, outbox, tokens).
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import results as R, states
from setuhaul.clock import FakeClock
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, SYS_ACTOR, key
from tests.test_capacity_bookings import Ctx

STATUSES = ["HELD", "REQUESTED", "CONFIRMED", "IN_PROGRESS", "EXPIRED", "RELEASED", "REJECTED", "CANCELLED",
            "COMPLETED", "NO_SHOW"]

# (claim status, operation) -> status after. Anything not listed is illegal.
LEGAL = {
    ("HELD", "release_hold"): "RELEASED",
    ("HELD", "expire_hold"): "EXPIRED",
    ("HELD", "request_booking"): "REQUESTED",
    ("REQUESTED", "confirm_booking"): "CONFIRMED",
    ("REQUESTED", "reject_booking"): "REJECTED",
    ("REQUESTED", "cancel"): "CANCELLED",  # prepare_cancel + cancel_booking (driver withdraws after YES)
    ("CONFIRMED", "reassign_booking"): "CONFIRMED",  # ops reassigns dock
    ("CONFIRMED", "start_unloading"): "IN_PROGRESS",
    ("CONFIRMED", "cancel"): "CANCELLED",
    ("CONFIRMED", "mark_no_show"): "NO_SHOW",
    ("IN_PROGRESS", "complete"): "COMPLETED",
}
# Undo table (B7 "undo within undo_window_min"): kept apart from LEGAL, mirrors states.UNDO_TRANSITIONS.
UNDO_LEGAL = {
    ("IN_PROGRESS", "undo_start_unloading"): "CONFIRMED",
    ("COMPLETED", "undo_complete"): "IN_PROGRESS",
}
OPERATIONS = ["undo_start_unloading", "undo_complete", "release_hold", "expire_hold", "request_booking", "confirm_booking", "reject_booking", "cancel",
              "reassign_booking", "start_unloading", "mark_no_show", "complete"]
# prepare_cancel on an IN_PROGRESS claim is not an illegal transition: it escalates (tested in test_capacity_cancel)
ESCALATES_INSTEAD = {("IN_PROGRESS", "cancel")}


def bring_to(ctx: Ctx, sid: str, status: str) -> str:
    """A claim for `sid` in `status`, created only through the public operations."""
    clock = ctx.c
    if status == "HELD":
        return ctx.hold(sid, 9).claim_id
    if status == "REQUESTED":
        return ctx.requested(sid, 9)
    if status in ("CONFIRMED", "IN_PROGRESS", "COMPLETED", "NO_SHOW"):
        cid = ctx.booked(sid, 9)
        if status == "CONFIRMED":
            return cid
        if status == "NO_SHOW":
            ctx.op(cap.mark_no_show, cid)
            return cid
        ctx.op(cap.start_unloading, cid)
        if status == "COMPLETED":
            ctx.op(cap.complete, cid)
        return cid
    if status == "RELEASED":
        cid = ctx.hold(sid, 9).claim_id
        ctx.op(cap.release_hold, cid, actor=DRIVER_OF(sid))
        return cid
    if status == "EXPIRED":
        h = ctx.hold(sid, 9)
        clock.set(h.expires_at)
        ctx.op(cap.expire_hold, h.claim_id)
        clock.set(NOW)
        return h.claim_id
    if status == "REJECTED":
        cid = ctx.requested(sid, 9)
        ctx.op(cap.reject_booking, cid, actor=OPS_ACTOR, reason="test")
        return cid
    if status == "CANCELLED":
        cid = ctx.confirmed(sid, 9)
        drv = DRIVER_OF(sid)
        p = cap.prepare_cancel(ctx.e, clock, ctx.s, actor=drv, idempotency_key=key(), claim_id=cid)
        cap.cancel_booking(ctx.e, clock, ctx.s, actor=drv, idempotency_key=key(), token=p.token, explicit_yes=True)
        return cid
    raise AssertionError(status)


def apply(ctx: Ctx, sid: str, claim_id: str, operation: str):
    drv = DRIVER_OF(sid)
    if operation == "release_hold":
        return ctx.op(cap.release_hold, claim_id, actor=drv)
    if operation == "expire_hold":
        ctx.c.set(NOW + timedelta(minutes=ctx.s.hold_ttl_min + 1))  # past any expiry, so only the status can refuse
        return ctx.op(cap.expire_hold, claim_id)
    if operation == "request_booking":
        return ctx.op(cap.request_booking, claim_id, actor=drv)
    if operation == "confirm_booking":
        return ctx.op(cap.confirm_booking, claim_id, actor=OPS_ACTOR)
    if operation == "reject_booking":
        return ctx.op(cap.reject_booking, claim_id, actor=OPS_ACTOR, reason="no")
    if operation == "reassign_booking":
        return ctx.op(cap.reassign_booking, claim_id, actor=OPS_ACTOR, target_start_slot_id=ctx.w.slot(2, 9), reason="dock")
    if operation == "cancel":
        p = cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=drv, idempotency_key=key(), claim_id=claim_id)
        if p.outcome != R.CANCEL_PREPARED:
            return p
        return cap.cancel_booking(ctx.e, ctx.c, ctx.s, actor=drv, idempotency_key=key(), token=p.token, explicit_yes=True)
    fn = {"undo_start_unloading": cap.undo_start_unloading, "undo_complete": cap.undo_complete,
          "start_unloading": cap.start_unloading, "mark_no_show": cap.mark_no_show, "complete": cap.complete}[operation]
    return ctx.op(fn, claim_id)


from datetime import timedelta  # noqa: E402


def state_of(w, sid):
    claims = [dict(r) for r in w.q("SELECT * FROM capacity_claims WHERE shipment_id = :s ORDER BY created_at, claim_id", s=sid)]
    appts = [dict(r) for r in w.q("SELECT * FROM appointments WHERE shipment_id = :s ORDER BY appointment_id", s=sid)]
    return (claims, appts, w.count("audit_log", "shipment_id = :s", s=sid), w.count("outbox", "shipment_id = :s", s=sid),
            w.count("cancel_confirmations", "shipment_id = :s", s=sid), w.count("escalations", "shipment_id = :s", s=sid))


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("status", STATUSES)
def test_every_status_operation_pair(world, cap_engine, settings, status, operation):
    ctx = Ctx(world, cap_engine, FakeClock(NOW), settings)
    (sid,) = world.shipments()
    cid = bring_to(ctx, sid, status)
    assert world.claim(cid)["status"] == status  # the set-up really produced this state
    ctx.c.set(NOW)
    before = state_of(world, sid)
    if (status, operation) in LEGAL or (status, operation) in UNDO_LEGAL:
        expected = {**LEGAL, **UNDO_LEGAL}[(status, operation)]
        result = apply(ctx, sid, cid, operation)
        assert result.status == expected or result.outcome in (R.CANCELLED, R.CONFIRMED), result
        assert world.claim(cid)["status"] == expected
        assert state_of(world, sid) != before
    elif (status, operation) in ESCALATES_INSTEAD:
        assert apply(ctx, sid, cid, operation).outcome == R.ESCALATE
        assert world.claim(cid)["status"] == status
    else:
        result = apply(ctx, sid, cid, operation)
        assert result.outcome == R.INVALID_STATE and result.status == status, result
        assert state_of(world, sid) == before  # nothing changed, nothing written
        assert apply(ctx, sid, cid, operation).outcome == R.INVALID_STATE  # still no exception, still nothing


def test_legal_table_matches_states_module():
    """The hand-written LEGAL table and states.TRANSITIONS describe the same claim -> claim moves."""
    alias = {"cancel": "cancel_booking"}
    for (frm, op), to in LEGAL.items():
        assert states.is_legal(frm, to, alias.get(op, op)), (frm, op, to)
    code_pairs = {pair for pair in states.TRANSITIONS if pair[0] != "[*]"}
    assert code_pairs == {(frm, to) for (frm, _op), to in LEGAL.items()}


def test_undo_table_matches_states_module():
    assert {pair: op for (_f, op), to in UNDO_LEGAL.items() for pair in [(_f, to)]} == states.UNDO_TRANSITIONS
    # undo moves are not in the normal table: no operation can reach them by accident
    assert not any(pair in states.TRANSITIONS for pair in states.UNDO_TRANSITIONS)


def test_initial_transitions():
    assert states.is_legal("[*]", "HELD", "hold_window") and states.is_legal("[*]", "CONFIRMED", "book_initial")
    assert not states.is_legal("[*]", "CONFIRMED", "confirm_booking")
    assert not states.is_legal("[*]", "REQUESTED", "request_booking")


@pytest.mark.parametrize("status", ["EXPIRED", "RELEASED", "REJECTED", "CANCELLED", "COMPLETED", "NO_SHOW"])
def test_terminal_states_have_no_exits(status):
    assert not any(frm == status for (frm, _to) in states.TRANSITIONS)


def test_shipment_cancel_path_covers_every_active_status(world, cap_engine, settings):
    """cancel_for_shipment: HELD -> RELEASED, REQUESTED / CONFIRMED -> CANCELLED; IN_PROGRESS is left alone."""
    ctx = Ctx(world, cap_engine, FakeClock(NOW), settings)
    expect = {"HELD": "RELEASED", "REQUESTED": "CANCELLED", "CONFIRMED": "CANCELLED", "IN_PROGRESS": "IN_PROGRESS"}
    for status, after in expect.items():
        (sid,) = world.shipments()
        cid = bring_to(ctx, sid, status)
        cap.cancel_for_shipment(cap_engine, ctx.c, settings, actor=SYS_ACTOR, idempotency_key=key(), shipment_id=sid)
        assert world.claim(cid)["status"] == after, status
