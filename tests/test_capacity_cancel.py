"""B4: two-step driver cancel (prepare_cancel -> cancel_booking), token and explicit-YES rules, E9."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, ist, key
from tests.test_capacity_bookings import Ctx


@pytest.fixture
def ctx(world, cap_engine, clock, settings):
    return Ctx(world, cap_engine, clock, settings)


def prepare(ctx, claim_id, actor):
    return cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=actor, idempotency_key=key(), claim_id=claim_id)


def cancel(ctx, token, actor, yes=True, k=None):
    return cap.cancel_booking(ctx.e, ctx.c, ctx.s, actor=actor, idempotency_key=k or key(), token=token, explicit_yes=yes)


def snapshot(w, cid):
    c = w.claim(cid)
    return dict(c), dict(w.appt(c["appointment_id"])) if c["appointment_id"] else None


def test_prepare_returns_token_and_changes_nothing(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.confirmed(sid, 9)
    before = snapshot(w, cid)
    p = prepare(ctx, cid, DRIVER_OF(sid))
    assert p.outcome == R.CANCEL_PREPARED and p.token
    assert p.token_expires_at == NOW + timedelta(minutes=ctx.s.cancel_token_min)
    assert p.impact["frees_slot"] and p.impact["load_left_without_slot"] and p.impact["other_active_bookings"] == 0
    assert snapshot(w, cid) == before
    assert w.count("cancel_confirmations", "token = :t AND used_at IS NULL", t=p.token) == 1


def test_cancel_confirmed_with_explicit_yes(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.confirmed(sid, 9)
    slot = w.claim(cid)["slot_id"]
    drv = DRIVER_OF(sid)
    p = prepare(ctx, cid, drv)
    r = cancel(ctx, p.token, drv)
    assert r.outcome == R.CANCELLED and r.escalation_id
    c, a = snapshot(w, cid)
    assert (c["status"], c["end_reason"]) == ("CANCELLED", "DRIVER_CANCEL")
    assert (a["appointment_status"], a["cancellation_reason"], a["is_current"]) == ("CANCELLED", "DRIVER_CANCEL", False)
    assert w.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=slot) == 0  # Q12: internal event, not enqueued (see audit_log)
    assert w.count("outbox", "event_type = 'BOOKING_CANCELLED' AND aggregate_id = :c", c=cid) == 0  # Q12: internal event, not enqueued (see audit_log)
    assert w.one("SELECT used_at FROM cancel_confirmations WHERE token = :t", t=p.token)["used_at"] == NOW
    esc = w.one("SELECT trigger_code, dedupe_key FROM escalations WHERE escalation_id = :e", e=r.escalation_id)
    assert esc["trigger_code"] == "E9" and esc["dedupe_key"].startswith("B4:E9:")


def test_withdraw_requested_rebook_keeps_old_booking_and_raises_no_e9(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    old = ctx.booked(sid, 9)
    new = ctx.requested(sid, 11)
    drv = DRIVER_OF(sid)
    r = cancel(ctx, prepare(ctx, new, drv).token, drv)
    assert r.outcome == R.CANCELLED and r.escalation_id is None
    assert w.claim(new)["status"] == "CANCELLED" and w.claim(old)["status"] == "CONFIRMED"
    a = w.appt(w.claim(new)["appointment_id"])
    assert (a["appointment_status"], a["cancellation_reason"], a["is_current"]) == ("CANCELLED", "DRIVER_CANCEL", False)


def test_cancel_with_unknown_token(ctx):
    (sid,) = ctx.w.shipments()
    cid = ctx.confirmed(sid)
    before = snapshot(ctx.w, cid)
    r = cancel(ctx, "no-such-token", DRIVER_OF(sid))
    assert (r.outcome, r.reasons) == (R.TOKEN_INVALID, ("TOKEN_NOT_FOUND",))
    assert snapshot(ctx.w, cid) == before


def test_cancel_with_expired_token_boundary(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.confirmed(sid, 12)
    drv = DRIVER_OF(sid)
    p = prepare(ctx, cid, drv)
    before = snapshot(w, cid)
    ctx.c.set(p.token_expires_at)  # now == expires_at is expired
    r = cancel(ctx, p.token, drv)
    assert (r.outcome, r.reasons) == (R.TOKEN_INVALID, ("TOKEN_EXPIRED",))
    assert snapshot(w, cid) == before
    ctx.c.set(p.token_expires_at - timedelta(seconds=1))  # one second earlier it works
    assert cancel(ctx, p.token, drv).outcome == R.CANCELLED


def test_cancel_with_used_token(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    drv = DRIVER_OF(sid)
    cid = ctx.confirmed(sid, 12)
    p = prepare(ctx, cid, drv)
    assert cancel(ctx, p.token, drv).outcome == R.CANCELLED
    again = cancel(ctx, p.token, drv)  # a new idempotency key: not a replay
    assert (again.outcome, again.reasons) == (R.TOKEN_INVALID, ("TOKEN_USED",))


@pytest.mark.parametrize("answer", [False, None, 1, "yes", "YES"])
def test_cancel_needs_explicit_yes_true(ctx, answer):
    w = ctx.w
    (sid,) = w.shipments()
    drv = DRIVER_OF(sid)
    cid = ctx.confirmed(sid, 12)
    p = prepare(ctx, cid, drv)
    before = snapshot(w, cid)
    r = cancel(ctx, p.token, drv, yes=answer)
    assert (r.outcome, r.reasons) == (R.TOKEN_INVALID, ("EXPLICIT_YES_REQUIRED",))
    assert snapshot(w, cid) == before
    assert w.one("SELECT used_at FROM cancel_confirmations WHERE token = :t", t=p.token)["used_at"] is None
    assert cancel(ctx, p.token, drv, yes=True).outcome == R.CANCELLED  # the token survives a "no"


def test_cancel_by_other_driver_is_refused(ctx):
    w = ctx.w
    a, b = w.shipments(2)
    cid = ctx.confirmed(a, 12)
    p = prepare(ctx, cid, DRIVER_OF(a))
    before = snapshot(w, cid)
    r = cancel(ctx, p.token, DRIVER_OF(b))
    assert (r.outcome, r.reasons) == (R.TOKEN_INVALID, ("TOKEN_ACTOR_MISMATCH",))
    assert snapshot(w, cid) == before
    # and the other driver cannot even get a token for a booking that is not theirs
    r = prepare(ctx, cid, DRIVER_OF(b))
    assert r.outcome == R.NOT_YOUR_BOOKING and r.token is None
    assert w.count("cancel_confirmations", "claim_id = CAST(:c AS uuid)", c=cid) == 1


def test_cancel_is_for_drivers_only(ctx):
    (sid,) = ctx.w.shipments()
    cid = ctx.confirmed(sid)
    with pytest.raises(cap.ActorNotAllowed):
        prepare(ctx, cid, OPS_ACTOR)


def test_prepare_on_held_or_terminal_claim_is_invalid_state(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    h = ctx.hold(sid)
    r = prepare(ctx, h.claim_id, DRIVER_OF(sid))
    assert r.outcome == R.INVALID_STATE and r.status == "HELD"
    assert w.count("cancel_confirmations", "claim_id = CAST(:c AS uuid)", c=h.claim_id) == 0


def test_slot_started_escalates_e9_and_changes_nothing(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.confirmed(sid, 9)
    ctx.c.set(ist(9, 1))
    before = snapshot(w, cid)
    r = prepare(ctx, cid, DRIVER_OF(sid))
    assert r.outcome == R.ESCALATE and "SLOT_STARTED" in r.reasons and r.token is None and r.escalation_id
    esc = w.one("SELECT trigger_code, handoff FROM escalations WHERE escalation_id = :e", e=r.escalation_id)
    assert esc["trigger_code"] == "E9" and esc["handoff"]["facts"]["claim_id"] == cid
    assert snapshot(w, cid) == before
    assert w.count("cancel_confirmations", "claim_id = CAST(:c AS uuid)", c=cid) == 0


def test_slot_start_boundary(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.confirmed(sid, 9)
    ctx.c.set(ist(9) - timedelta(seconds=1))
    assert prepare(ctx, cid, DRIVER_OF(sid)).outcome == R.CANCEL_PREPARED
    ctx.c.set(ist(9))  # now == slot start: started
    assert prepare(ctx, cid, DRIVER_OF(sid)).outcome == R.ESCALATE


def test_in_progress_escalates(ctx):
    (sid,) = ctx.w.shipments()
    cid = ctx.booked(sid, 9)
    ctx.op(cap.start_unloading, cid)
    r = prepare(ctx, cid, DRIVER_OF(sid))
    assert r.outcome == R.ESCALATE and "IN_PROGRESS" in r.reasons
    assert ctx.w.claim(cid)["status"] == "IN_PROGRESS"


def test_gate_in_recorded_escalates(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.confirmed(sid, 12)
    with ctx.e.begin() as c:
        c.execute(text("INSERT INTO facility_events (shipment_id, facility_id, event_type, event_ts, recorded_at, "
                       "source, recorded_by) VALUES (:s, :f, 'GATE_IN', :t, :t, 'FACILITY_STAFF', 'gate')"),
                  {"s": sid, "f": w.facility_id, "t": NOW})
    r = prepare(ctx, cid, DRIVER_OF(sid))
    assert r.outcome == R.ESCALATE and "GATE_IN_RECORDED" in r.reasons


def test_truck_at_gate_escalates(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.confirmed(sid, 12)
    with ctx.e.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'WAITING' WHERE shipment_id = :s"), {"s": sid})
    assert prepare(ctx, cid, DRIVER_OF(sid)).reasons == ("TRUCK_AT_GATE",)


def test_state_change_between_prepare_and_cancel_escalates_instead(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    drv = DRIVER_OF(sid)
    cid = ctx.confirmed(sid, 9)
    ctx.c.set(ist(8, 58))
    p = prepare(ctx, cid, drv)
    ctx.c.set(ist(9, 1))  # token still valid (5 min) but the slot has started
    r = cancel(ctx, p.token, drv)
    assert r.outcome == R.ESCALATE and "SLOT_STARTED" in r.reasons
    assert w.claim(cid)["status"] == "CONFIRMED"
    assert w.one("SELECT used_at FROM cancel_confirmations WHERE token = :t", t=p.token)["used_at"] is None


def test_cancel_on_a_claim_that_ended_meanwhile_is_invalid_state(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    drv = DRIVER_OF(sid)
    cid = ctx.confirmed(sid, 12)
    p = prepare(ctx, cid, drv)
    cap.cancel_for_shipment(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=sid)
    r = cancel(ctx, p.token, drv)
    assert r.outcome == R.INVALID_STATE and r.status == "CANCELLED"
    assert w.claim(cid)["end_reason"] == "SHIPMENT_CANCELLED"


def test_refused_attempts_leave_no_audit_or_outbox(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    drv = DRIVER_OF(sid)
    cid = ctx.confirmed(sid, 12)
    p = prepare(ctx, cid, drv)
    n_audit, n_out = w.count("audit_log", "shipment_id = :s", s=sid), w.count("outbox", "shipment_id = :s", s=sid)
    cancel(ctx, p.token, drv, yes=False)
    cancel(ctx, "bogus", drv)
    assert (w.count("audit_log", "shipment_id = :s", s=sid), w.count("outbox", "shipment_id = :s", s=sid)) == (n_audit, n_out)
