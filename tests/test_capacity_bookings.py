"""B4: confirm / reject / book_initial / reassign / rebook swap / lifecycle / cancel_for_shipment."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, SYS_ACTOR, ist, key


class Ctx:
    def __init__(self, world, engine, clock, settings):
        self.w, self.e, self.c, self.s = world, engine, clock, settings

    def hold(self, sid, hour=9):
        return cap.hold_window(self.e, self.c, self.s, actor=DRIVER_OF(sid), idempotency_key=key(), shipment_id=sid,
                               **self.w.window_kwargs(hour))

    def request(self, claim_id, sid):
        return cap.request_booking(self.e, self.c, self.s, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=claim_id)

    def requested(self, sid, hour=9) -> str:
        h = self.hold(sid, hour)
        assert h.outcome == R.HELD, h
        assert self.request(h.claim_id, sid).outcome == R.REQUESTED
        return h.claim_id

    def confirm(self, claim_id, target=None, actor=OPS_ACTOR):
        return cap.confirm_booking(self.e, self.c, self.s, actor=actor, idempotency_key=key(), claim_id=claim_id,
                                   target_start_slot_id=target)

    def booked(self, sid, hour=9) -> str:
        r = cap.book_initial(self.e, self.c, self.s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=sid,
                             start_slot_id=self.w.slot(0, hour))
        assert r.outcome == R.CONFIRMED, r
        return r.claim_id

    def confirmed(self, sid, hour=9) -> str:
        cid = self.requested(sid, hour)
        assert self.confirm(cid).outcome == R.CONFIRMED
        return cid

    def op(self, fn, claim_id, actor=SYS_ACTOR, **kw):
        return fn(self.e, self.c, self.s, actor=actor, idempotency_key=key(), claim_id=claim_id, **kw)


@pytest.fixture
def ctx(world, cap_engine, clock, settings):
    return Ctx(world, cap_engine, clock, settings)


# ---- confirm -----------------------------------------------------------------------------------------------

def test_confirm_booking_by_ops(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.requested(sid)
    r = ctx.confirm(cid)
    assert r.outcome == R.CONFIRMED and r.status == "CONFIRMED"
    c = w.claim(cid)
    a = w.appt(c["appointment_id"])
    assert (c["status"], c["confirmed_at"]) == ("CONFIRMED", NOW)
    assert (a["appointment_status"], a["is_current"], a["confirmed_at"]) == ("CONFIRMED", True, NOW)
    ev = w.one("SELECT payload FROM outbox WHERE event_type = 'BOOKING_CONFIRMED' AND aggregate_id = :a", a=cid)["payload"]
    assert ev["dock_code"] == "D1" and ev["window_start"] != ev["arrive_by"]
    assert w.count("audit_log", "action = 'BOOKING_CONFIRMED' AND entity_id = :e", e=cid) == 1
    assert r.detail["swapped_claim_id"] is None


def test_confirm_is_ops_only(ctx):
    (sid,) = ctx.w.shipments()
    cid = ctx.requested(sid)
    for actor in (DRIVER_OF(sid), SYS_ACTOR):
        with pytest.raises(cap.ActorNotAllowed):
            ctx.confirm(cid, actor=actor)
    assert ctx.w.claim(cid)["status"] == "REQUESTED"


def test_confirm_refuses_invalid_order(ctx):
    (sid,) = ctx.w.shipments()
    cid = ctx.requested(sid)
    ctx.w.invalidate(sid)
    r = ctx.confirm(cid)
    assert r.outcome == R.ORDER_NOT_BOOKABLE and ctx.w.claim(cid)["status"] == "REQUESTED"


def test_confirm_with_dock_reassignment(ctx):
    w = ctx.w
    a, b = w.shipments(2)
    cid = ctx.requested(a)  # D1 at 09:00
    old_slot = w.claim(cid)["slot_id"]
    r = ctx.confirm(cid, target=w.slot(2, 9))  # ops puts it on D3
    assert r.outcome == R.CONFIRMED and r.dock_code == "D3"
    c = w.claim(cid)
    assert c["slot_id"] == w.slot(2, 9) and w.appt(c["appointment_id"])["slot_id"] == w.slot(2, 9)
    assert w.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=old_slot) == 0  # Q12: internal event, not enqueued (see audit_log)
    # the freed D1 slot is holdable again
    assert ctx.hold(b).slot_id == old_slot


def test_confirm_target_not_free_changes_nothing(ctx):
    w = ctx.w
    a, b = w.shipments(2)
    ctx.requested(b, hour=9)  # takes D1 09:00
    cid = ctx.requested(a, hour=9)  # D2 09:00
    before = w.claim(cid)
    r = ctx.confirm(cid, target=w.slot(0, 9))  # D1 is taken
    assert r.outcome == R.SLOT_NOT_FREE
    assert dict(w.claim(cid)) == dict(before)


def test_confirm_target_infeasible(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.requested(sid, hour=9)
    w.set_slot_status(2, 9, "BLOCKED")
    r = ctx.confirm(cid, target=w.slot(2, 9))
    assert r.outcome == R.NOT_FEASIBLE and "SLOT_NOT_OPEN" in r.reasons
    assert w.claim(cid)["status"] == "REQUESTED"
    assert ctx.confirm(cid, target="SLOT-DOES-NOT-EXIST").outcome == R.SLOT_NOT_FREE


def test_confirm_with_reroute_updates_destination(ctx, make_world):
    w, other = ctx.w, make_world()
    (sid,) = w.shipments()
    cid = ctx.requested(sid)
    r = ctx.confirm(cid, target=other.slot(0, 12))
    assert r.outcome == R.CONFIRMED and r.facility_id == other.facility_id and r.detail["rerouted"] is True
    assert w.one("SELECT destination_facility_id AS d FROM shipments WHERE shipment_id = :s", s=sid)["d"] == other.facility_id
    assert w.claim(cid)["facility_id"] == other.facility_id
    audit = w.one("SELECT before, after FROM audit_log WHERE action = 'SHIPMENT_REROUTED' AND shipment_id = :s", s=sid)
    assert audit["before"]["destination_facility_id"] == w.facility_id and audit["after"]["destination_facility_id"] == other.facility_id


def test_confirm_on_slot_of_other_facility_without_target_escalates(ctx, make_world):
    """Planning changed the destination after the request: never silently keep the old facility's slot."""
    w, other = ctx.w, make_world()
    (sid,) = w.shipments()
    cid = ctx.requested(sid)
    with ctx.e.begin() as c:
        c.execute(text("UPDATE shipments SET destination_facility_id = :f WHERE shipment_id = :s"),
                  {"f": other.facility_id, "s": sid})
    r = ctx.confirm(cid)
    assert r.outcome == R.FACILITY_MISMATCH and r.escalation_id
    esc = w.one("SELECT trigger_code, status FROM escalations WHERE escalation_id = :e", e=r.escalation_id)
    assert (esc["trigger_code"], esc["status"]) == ("E7", "OPEN")
    assert w.claim(cid)["status"] == "REQUESTED"


# ---- rebook swap -------------------------------------------------------------------------------------------

def test_rebook_swap_old_stays_until_new_confirmed_then_cancelled_in_one_step(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    old = ctx.booked(sid, hour=9)
    old_row = w.claim(old)
    old_appt = old_row["appointment_id"]
    new = ctx.requested(sid, hour=11)
    nr = w.claim(new)
    na = w.appt(nr["appointment_id"])
    assert str(nr["replaces_claim_id"]) == old and na["replaced_appointment_id"] == old_appt
    assert na["is_current"] is False and na["appointment_status"] == "PENDING_CONFIRMATION"
    # old booking untouched while the new one waits for ops
    assert w.claim(old)["status"] == "CONFIRMED"
    assert w.appt(old_appt)["is_current"] is True and w.appt(old_appt)["appointment_status"] == "CONFIRMED"
    assert w.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=old_row["slot_id"]) == 0

    r = ctx.confirm(new)
    assert r.outcome == R.CONFIRMED and r.detail["swapped_claim_id"] == old
    oc, oa = w.claim(old), w.appt(old_appt)
    assert (oc["status"], oc["end_reason"]) == ("CANCELLED", "REBOOK_SWAP")
    assert (oa["appointment_status"], oa["cancellation_reason"], oa["is_current"]) == ("CANCELLED", "REBOOK_SWAP", False)
    na = w.appt(w.claim(new)["appointment_id"])
    assert (na["appointment_status"], na["is_current"]) == ("CONFIRMED", True)
    assert w.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=old_row["slot_id"]) == 0  # Q12: internal event, not enqueued (see audit_log)


def test_swap_rolls_back_entirely_when_confirm_fails(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    old = ctx.booked(sid, hour=9)
    new = ctx.requested(sid, hour=11)
    w.set_slot_status(2, 11, "BLOCKED")
    r = ctx.confirm(new, target=w.slot(2, 11))
    assert r.outcome == R.NOT_FEASIBLE
    assert w.claim(old)["status"] == "CONFIRMED" and w.claim(new)["status"] == "REQUESTED"


def test_reject_leaves_old_booking(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    old = ctx.booked(sid, hour=9)
    new = ctx.requested(sid, hour=11)
    r = cap.reject_booking(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=new,
                           reason="dock closed for cleaning")
    assert r.outcome == R.REJECTED
    nc = w.claim(new)
    na = w.appt(nc["appointment_id"])
    assert (nc["status"], na["appointment_status"], na["is_current"]) == ("REJECTED", "REJECTED", False)
    assert w.claim(old)["status"] == "CONFIRMED"
    assert w.appt(w.claim(old)["appointment_id"])["is_current"] is True
    assert w.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=nc["slot_id"]) == 0  # Q12: internal event, not enqueued (see audit_log)
    assert w.one("SELECT reason FROM audit_log WHERE action = 'CLAIM_REJECTED' AND entity_id = :e", e=new)["reason"]


def test_reject_is_ops_only_and_needs_reason(ctx):
    (sid,) = ctx.w.shipments()
    cid = ctx.requested(sid)
    with pytest.raises(cap.ActorNotAllowed):
        cap.reject_booking(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=cid, reason="x")
    with pytest.raises(ValueError):
        cap.reject_booking(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=cid, reason=" ")


def test_confirm_refused_when_old_booking_already_started(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    old = ctx.booked(sid, hour=9)
    new = ctx.requested(sid, hour=11)
    assert ctx.op(cap.start_unloading, old).outcome == R.IN_PROGRESS
    r = ctx.confirm(new)
    assert r.outcome == R.OLD_BOOKING_STARTED
    assert w.claim(new)["status"] == "REQUESTED" and w.claim(old)["status"] == "IN_PROGRESS"


def test_hold_refused_while_unloading(ctx):
    (sid,) = ctx.w.shipments()
    old = ctx.booked(sid, hour=9)
    ctx.op(cap.start_unloading, old)
    assert ctx.hold(sid, 11).outcome == R.ORDER_NOT_BOOKABLE


def test_confirmed_request_after_old_was_cancelled_just_confirms(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    old = ctx.booked(sid, hour=9)
    new = ctx.requested(sid, hour=11)
    tok = cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=old)
    r = cap.cancel_booking(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(sid), idempotency_key=key(), token=tok.token, explicit_yes=True)
    assert r.outcome == R.CANCELLED and r.escalation_id is None  # a request is still pending: not left without a slot
    assert ctx.confirm(new).detail["swapped_claim_id"] is None
    assert w.appt(w.claim(new)["appointment_id"])["is_current"] is True


# ---- book_initial ------------------------------------------------------------------------------------------

def test_book_initial(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    r = cap.book_initial(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=sid, start_slot_id=w.slot(1, 10))
    assert r.outcome == R.CONFIRMED and r.dock_code == "D2"
    c = w.claim(r.claim_id)
    a = w.appt(c["appointment_id"])
    assert (c["status"], a["appointment_status"], a["booking_source"], a["is_current"]) == ("CONFIRMED", "CONFIRMED", "PLANNER", True)
    assert w.count("outbox", "event_type = 'BOOKING_CONFIRMED' AND aggregate_id = :e", e=r.claim_id) == 1
    assert w.count("audit_log", "action = 'BOOKING_CONFIRMED' AND entity_id = :e", e=r.claim_id) == 1


def test_book_initial_refusals(ctx):
    w = ctx.w
    a, b, c = w.shipments(3)
    ctx.booked(a, hour=9)
    book = lambda sid, slot, actor=OPS_ACTOR: cap.book_initial(  # noqa: E731
        ctx.e, ctx.c, ctx.s, actor=actor, idempotency_key=key(), shipment_id=sid, start_slot_id=slot)
    assert book(a, w.slot(1, 10)).outcome == R.ALREADY_BOOKED
    assert book(b, w.slot(0, 9)).outcome == R.SLOT_NOT_FREE
    w.set_slot_status(1, 12, "BLOCKED")
    assert book(b, w.slot(1, 12)).outcome == R.NOT_FEASIBLE
    assert book(b, "SLOT-NOPE").reasons == ("SLOT_NOT_FOUND",)
    w.invalidate(c)
    assert book(c, w.slot(2, 9)).outcome == R.ORDER_NOT_BOOKABLE
    with pytest.raises(cap.ActorNotAllowed):
        book(b, w.slot(1, 11), actor=DRIVER_OF(b))
    assert w.count("capacity_claims", "shipment_id = ANY(:s)", s=[b, c]) == 0


def test_book_initial_refused_while_a_hold_exists(ctx):
    (sid,) = ctx.w.shipments()
    ctx.hold(sid, 9)
    r = cap.book_initial(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=sid, start_slot_id=ctx.w.slot(2, 12))
    assert r.outcome == R.ALREADY_BOOKED


# ---- reassign ---------------------------------------------------------------------------------------------

def test_reassign_confirmed_booking_to_another_dock(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.confirmed(sid, 9)
    old_slot = w.claim(cid)["slot_id"]
    r = cap.reassign_booking(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=cid,
                             target_start_slot_id=w.slot(1, 9), reason="D1 maintenance")
    assert r.outcome == R.CONFIRMED and r.dock_code == "D2" and r.detail["moved_from_slot_id"] == old_slot
    c = w.claim(cid)
    assert c["status"] == "CONFIRMED" and w.appt(c["appointment_id"])["slot_id"] == w.slot(1, 9)
    assert w.count("outbox", "event_type = 'BOOKING_MOVED' AND aggregate_id = :e", e=cid) == 1
    assert w.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=old_slot) == 0  # Q12: internal event, not enqueued (see audit_log)
    assert w.one("SELECT reason FROM audit_log WHERE action = 'BOOKING_MOVED' AND entity_id = :e", e=cid)["reason"]


def test_reassign_same_slot_or_taken_slot_is_refused(ctx):
    w = ctx.w
    a, b = w.shipments(2)
    ca = ctx.confirmed(a, 9)
    ctx.confirmed(b, 9)
    kw = dict(actor=OPS_ACTOR, claim_id=ca, reason="x")
    assert cap.reassign_booking(ctx.e, ctx.c, ctx.s, idempotency_key=key(), target_start_slot_id=w.claim(ca)["slot_id"], **kw).reasons == ("SAME_SLOT",)
    assert cap.reassign_booking(ctx.e, ctx.c, ctx.s, idempotency_key=key(), target_start_slot_id=w.slot(1, 9), **kw).outcome == R.SLOT_NOT_FREE


# ---- lifecycle --------------------------------------------------------------------------------------------

def test_start_complete_follow_appointment(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.booked(sid)
    aid = w.claim(cid)["appointment_id"]
    assert ctx.op(cap.start_unloading, cid).outcome == R.IN_PROGRESS
    assert (w.claim(cid)["status"], w.appt(aid)["appointment_status"]) == ("IN_PROGRESS", "IN_PROGRESS")
    assert ctx.op(cap.complete, cid).outcome == R.COMPLETED
    c, a = w.claim(cid), w.appt(aid)
    assert (c["status"], c["ended_at"], a["appointment_status"]) == ("COMPLETED", NOW, "COMPLETED")
    assert w.count("outbox", "event_type = 'BOOKING_COMPLETED' AND aggregate_id = :e", e=cid) == 0  # Q12: internal event, not enqueued (see audit_log)


def test_no_show_ends_current_flag(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    cid = ctx.booked(sid)
    assert ctx.op(cap.mark_no_show, cid).outcome == R.NO_SHOW
    a = w.appt(w.claim(cid)["appointment_id"])
    assert (a["appointment_status"], a["is_current"]) == ("NO_SHOW", False)


def test_lifecycle_not_for_drivers(ctx):
    (sid,) = ctx.w.shipments()
    cid = ctx.booked(sid)
    for fn in (cap.start_unloading, cap.complete, cap.mark_no_show):
        with pytest.raises(cap.ActorNotAllowed):
            ctx.op(fn, cid, actor=DRIVER_OF(sid))


def test_cancel_for_shipment(ctx):
    w = ctx.w
    a, b, c = w.shipments(3)
    ca = ctx.confirmed(a, 9)
    old = ctx.booked(b, 10)
    cb = ctx.requested(b, 12)  # rebook pending next to a confirmed booking
    cc = ctx.hold(c, 13).claim_id
    for sid in (a, b, c):
        r = cap.cancel_for_shipment(ctx.e, ctx.c, ctx.s, actor=SYS_ACTOR, idempotency_key=key(), shipment_id=sid)
        assert r.outcome == R.CANCELLED
    for cid, status in ((ca, "CANCELLED"), (old, "CANCELLED"), (cb, "CANCELLED"), (cc, "RELEASED")):
        row = w.claim(cid)
        assert (row["status"], row["end_reason"]) == (status, "SHIPMENT_CANCELLED")
    assert w.count("outbox", "event_type = 'SHIPMENT_CANCELLED' AND shipment_id = ANY(:s)", s=[a, b]) == 0  # Q12: internal event, not enqueued (see audit_log)
    assert w.appt(w.claim(ca)["appointment_id"])["cancellation_reason"] == "SHIPMENT_CANCELLED"


def test_cancel_for_shipment_leaves_unloading_claim(ctx):
    (sid,) = ctx.w.shipments()
    cid = ctx.booked(sid)
    ctx.op(cap.start_unloading, cid)
    r = cap.cancel_for_shipment(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=sid)
    assert r.detail["skipped_in_progress"] == [cid] and ctx.w.claim(cid)["status"] == "IN_PROGRESS"
