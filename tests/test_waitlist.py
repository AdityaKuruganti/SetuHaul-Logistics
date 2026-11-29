"""B5 waiting list: join -> slot freed -> offer -> accept / expire / decline -> next in line. Real PostgreSQL,
FakeClock. An offer reserves nothing."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from setuhaul.waitlist import accept_offer, decline_offer, join_waitlist, leave_waitlist
from tests.sweeper_fixtures import *  # noqa: F401,F403
from tests.sweeper_fixtures import DRIVER_OF, NOW, OPS_ACTOR, SYS_ACTOR, Ctx, ist, key

WL = ["hold_expiry", "waitlist_offer_expiry", "waitlist_cleanup", "process_waitlists"]


def join(ctx, sid, hour=9, k=None):
    return join_waitlist(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(sid), shipment_id=sid, idempotency_key=k or key("join"),
                         **ctx.w.window_kwargs(hour, with_end=False))


def accept(ctx, entry_id, k=None):
    return accept_offer(ctx.e, ctx.c, ctx.s, actor=owner(ctx, entry_id), entry_id=entry_id,
                        idempotency_key=k or key("acc"))


def owner(ctx, entry_id):
    return DRIVER_OF(ctx.entry(entry_id)["shipment_id"])


def decline(ctx, entry_id):
    return decline_offer(ctx.e, ctx.c, actor=owner(ctx, entry_id), entry_id=entry_id)


def leave(ctx, entry_id):
    return leave_waitlist(ctx.e, ctx.c, actor=owner(ctx, entry_id), entry_id=entry_id)


def full_window(ctx, n_waiting=2):
    """A holds 09:00 on the only dock; the next `n_waiting` shipments wait for it."""
    holder, *waiting = ctx.w.shipments(1 + n_waiting)
    h = ctx.hold(holder)
    entries = [join(ctx, s) for s in waiting]
    ctx.c.advance(seconds=1)  # joined_at differs only by order anyway; ids break ties
    return holder, h, waiting, entries


# ---- join -----------------------------------------------------------------------------------------------------------

def test_join_gives_fifo_positions_and_is_idempotent(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    assert (eb.outcome, eb.position, eb.status) == ("WAITING", 1, "WAITING")
    assert (ec.outcome, ec.position) == ("WAITING", 2)
    again = join(ctx, b, k=ctx.w.one("SELECT idempotency_key AS k FROM waitlist_entries WHERE id = :i", i=eb.entry_id)["k"])
    assert again.replayed and again.entry_id == eb.entry_id
    dup = join(ctx, b)
    assert dup.outcome == "ALREADY_WAITING" and ctx.w.count("waitlist_entries", "shipment_id = :s", s=b) == 1
    assert ctx.outbox("WAITLIST_JOINED", b) == 0  # Q12: internal, not enqueued


def test_join_refuses_when_window_is_available_or_not_bookable_or_not_feasible(ctx):
    a, b, c = ctx.w.shipments(3)
    assert join(ctx, a, hour=10).outcome == "WINDOW_AVAILABLE"  # free: hold it instead
    ctx.w.invalidate(b)
    ctx.hold(c)  # makes 09:00 taken
    assert join(ctx, b).outcome == "ORDER_NOT_BOOKABLE"
    late, = ctx.w.shipments(1, eta_hour=12)
    r = join(ctx, late)
    assert r.outcome == "NOT_FEASIBLE" and "ETA_TOO_LATE" in r.reasons
    r = join_waitlist(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(a), shipment_id=a, facility_id=ctx.w.facility_id, window_start=ist(9, 30),
                      idempotency_key=key())
    assert r.outcome == "NOT_FEASIBLE"  # no run starts at 09:30 on an hourly grid
    assert ctx.w.count("waitlist_entries", "shipment_id IN (:a, :b, :l)", a=a, b=b, l=late) == 0


# ---- freed -> offer -> accept -------------------------------------------------------------------------------------------

def test_hold_expiry_frees_slot_and_first_in_line_is_offered_without_reserving(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    ctx.c.set(h.expires_at - timedelta(seconds=1))
    assert ctx.sweep(WL).total == 0  # before the threshold nothing happens, nobody is offered
    ctx.c.set(h.expires_at)
    rep = ctx.sweep(WL)
    assert rep.get("hold_expiry.EXPIRED") == 1 and rep.get("process_waitlists.OFFERED") == 1
    e = ctx.entry(eb.entry_id)
    assert e["status"] == "OFFERED" and e["offered_slot_id"] == ctx.w.slot(0, 9)
    assert e["offer_expires_at"] == h.expires_at + timedelta(minutes=ctx.s.waitlist_offer_min)
    assert ctx.entry(ec.entry_id)["status"] == "WAITING"
    assert ctx.w.count("capacity_claims", "shipment_id = :s", s=b) == 0  # an offer reserves nothing
    assert ctx.sweep(WL).total == 0 and ctx.outbox("WAITLIST_OFFER", b) == 1  # once per window


def test_offer_then_accept_gives_a_held_booking_and_the_rest_keep_waiting(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    ctx.c.set(h.expires_at)
    ctx.sweep(WL)
    k = key("acc")
    r = accept(ctx, eb.entry_id, k)
    assert r.outcome == "HELD" and r.status == "ACCEPTED" and r.claim_id
    claim = ctx.w.claim(r.claim_id)
    assert claim["status"] == "HELD" and claim["shipment_id"] == b and claim["window_start"] == ist(9)
    assert ctx.w.one("SELECT accepted_claim_id::text AS c FROM waitlist_entries WHERE id = :i", i=eb.entry_id)["c"] == r.claim_id
    assert accept(ctx, eb.entry_id, k).replayed  # same key: same answer, no second hold
    assert ctx.w.count("capacity_claims", "shipment_id = :s AND status = 'HELD'", s=b) == 1
    ctx.sweep(WL)
    assert ctx.entry(ec.entry_id)["status"] == "WAITING"  # the slot is HELD again: no offer for the next driver
    assert ctx.outbox("WAITLIST_ACCEPTED", b) == 0  # Q12: internal, not enqueued


def test_offer_expires_then_next_in_line_is_offered_in_the_same_sweep(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    ctx.c.set(h.expires_at)
    ctx.sweep(WL)
    offer_end = ctx.entry(eb.entry_id)["offer_expires_at"]
    ctx.c.set(offer_end - timedelta(seconds=1))
    assert ctx.sweep(WL).total == 0 and ctx.entry(eb.entry_id)["status"] == "OFFERED"
    ctx.c.set(offer_end)
    rep = ctx.sweep(WL)
    assert rep.get("waitlist_offer_expiry.EXPIRED") == 1 and rep.get("process_waitlists.OFFERED") == 1
    e = ctx.entry(eb.entry_id)
    assert e["status"] == "EXPIRED" and e["reason_code"] == "OFFER_EXPIRED"
    assert ctx.entry(ec.entry_id)["status"] == "OFFERED"
    assert ctx.sweep(WL).total == 0
    assert accept(ctx, eb.entry_id).outcome == "NOT_OFFERED"  # too late for the first driver
    assert accept(ctx, ec.entry_id).outcome == "HELD"


def test_accept_after_the_offer_ran_out_is_offer_expired(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    ctx.c.set(h.expires_at)
    ctx.sweep(WL)
    ctx.c.set(ctx.entry(eb.entry_id)["offer_expires_at"])  # the sweeper has not run yet
    r = accept(ctx, eb.entry_id)
    assert r.outcome == "OFFER_EXPIRED" and ctx.w.count("capacity_claims", "shipment_id = :s", s=b) == 0


def test_decline_then_next_driver_is_offered_on_the_next_sweep(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    ctx.c.set(h.expires_at)
    ctx.sweep(WL)
    d = decline(ctx, eb.entry_id)
    assert d.outcome == "DECLINED" and ctx.entry(eb.entry_id)["status"] == "DECLINED"
    assert ctx.entry(ec.entry_id)["status"] == "WAITING"  # not immediately
    assert ctx.sweep(WL).get("process_waitlists.OFFERED") == 1
    assert ctx.entry(ec.entry_id)["status"] == "OFFERED"
    assert decline(ctx, eb.entry_id).replayed
    assert decline(ctx, ec.entry_id).outcome == "DECLINED"


def test_accept_after_a_competing_hold_took_the_slot_goes_back_to_waiting_with_its_place(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    d, = ctx.w.shipments(1)
    ctx.c.set(h.expires_at)
    ctx.sweep(WL)
    joined_at = ctx.entry(eb.entry_id)["joined_at"]
    rival = ctx.hold(d)  # somebody (not on the list) holds the slot first: an offer reserved nothing
    assert rival.outcome == R.HELD
    r = accept(ctx, eb.entry_id)
    assert r.outcome == "WINDOW_TAKEN" and r.status == "WAITING" and r.position == 1
    e = ctx.entry(eb.entry_id)
    assert e["status"] == "WAITING" and e["joined_at"] == joined_at and e["offer_expires_at"] is None
    assert ctx.w.count("capacity_claims", "shipment_id = :s", s=b) == 0
    assert ctx.sweep(WL).total == 0  # nothing free: no new offer
    ctx.c.set(rival.expires_at)  # the rival's hold lapses: the same driver is offered again, still first
    rep = ctx.sweep(WL)
    assert rep.get("hold_expiry.EXPIRED") == 1 and ctx.entry(eb.entry_id)["status"] == "OFFERED"


def test_entry_no_longer_feasible_is_expired_and_the_next_one_offered(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    with ctx.e.begin() as conn:  # B's truck is now expected at 12:00: the 09:00 window cannot work for it
        conn.execute(text("UPDATE shipments SET original_eta_ts = :t WHERE shipment_id = :s"), {"t": ist(12), "s": b})
    ctx.c.set(h.expires_at)
    rep = ctx.sweep(WL)
    assert rep.get("process_waitlists.EXPIRED_NOT_FEASIBLE") == 1 and rep.get("process_waitlists.OFFERED") == 1
    e = ctx.entry(eb.entry_id)
    assert e["status"] == "EXPIRED" and e["reason_code"] == "NOT_FEASIBLE"
    assert ctx.entry(ec.entry_id)["status"] == "OFFERED"
    assert ctx.outbox("WAITLIST_EXPIRED", b) == 0  # Q12: internal, not enqueued


def test_leave_and_cleanup(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    left = leave(ctx, eb.entry_id)
    assert left.outcome == "CANCELLED" and ctx.entry(eb.entry_id)["status"] == "CANCELLED"
    assert leave(ctx, eb.entry_id).replayed
    # C's order is cancelled upstream: the sweeper cancels its entry
    with ctx.e.begin() as conn:
        conn.execute(text("UPDATE shipments SET current_status = 'CANCELLED' WHERE shipment_id = :s"), {"s": c})
    assert ctx.sweep(WL).get("waitlist_cleanup.CANCELLED") == 1
    e = ctx.entry(ec.entry_id)
    assert e["status"] == "CANCELLED" and e["reason_code"] == "SHIPMENT_ENDED"


def test_cleanup_when_the_driver_got_a_confirmed_booking_in_that_window(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    assert cap.release_hold(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(holder), idempotency_key=key(),
                            claim_id=h.claim_id).outcome == R.RELEASED
    ctx.booked(b, 9)  # ops books B directly into the freed window
    rep = ctx.sweep(["waitlist_cleanup", "process_waitlists"])
    assert rep.get("waitlist_cleanup.CANCELLED") == 1
    assert ctx.entry(eb.entry_id)["reason_code"] == "BOOKING_CONFIRMED"
    assert ctx.entry(ec.entry_id)["status"] == "WAITING"  # the slot is booked: nothing to offer


# ---- no head-of-line blocking (open question Q9) --------------------------------------------------------------------

def test_a_later_entry_that_fits_is_offered_while_the_first_keeps_its_place(make_world, sw_engine, clock, settings):
    ctx = Ctx(make_world(docks=1, slot_minutes=30), sw_engine, clock, settings)
    (w,) = ctx.w.shipments(1, unload_min=25)   # 1 slot of 30 min
    (x,) = ctx.w.shipments(1, unload_min=25)
    (z,) = ctx.w.shipments(1, unload_min=45)   # 50 min: needs 2 slots
    (y,) = ctx.w.shipments(1, unload_min=25)
    held = cap.hold_window(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(w), idempotency_key=key(), shipment_id=w,
                           facility_id=ctx.w.facility_id, window_start=ist(9))
    assert held.outcome == R.HELD and held.slot_count == 1
    booked = cap.book_initial(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=x,
                              start_slot_id=ctx.w.slot(0, 9, 30))
    assert booked.outcome == R.CONFIRMED
    ez, ey = join(ctx, z), join(ctx, y)  # Z first in line (needs 09:00-10:00), Y second (needs 09:00-09:30)
    assert (ez.position, ey.position) == (1, 2)
    ctx.c.set(held.expires_at)
    rep = ctx.sweep(WL)
    assert rep.get("hold_expiry.EXPIRED") == 1 and rep.get("process_waitlists.OFFERED") == 1
    assert ctx.entry(ey.entry_id)["status"] == "OFFERED"  # Y fits the free 09:00 slot
    assert ctx.entry(ez.entry_id)["status"] == "WAITING"  # Z keeps its place at the head of the line
    assert ctx.w.count("capacity_claims", "shipment_id IN (:z, :y)", z=z, y=y) == 0  # offers reserve nothing
    assert decline(ctx, ey.entry_id).outcome == "DECLINED"
    assert ctx.sweep(WL).total == 0  # 09:30 is still X's: nothing fits Z yet
    assert ctx.entry(ez.entry_id)["status"] == "WAITING"
    # X's booking ends: now the run that fits Z is free and Z, still first in line, is offered
    assert cap.cancel_for_shipment(ctx.e, ctx.c, ctx.s, actor=SYS_ACTOR, idempotency_key=key(),
                                   shipment_id=x).outcome == R.CANCELLED
    assert ctx.sweep(WL).get("process_waitlists.OFFERED") == 1
    e = ctx.entry(ez.entry_id)
    assert e["status"] == "OFFERED" and ctx.w.count("outbox", "event_type = 'WAITLIST_OFFER' AND shipment_id = :s", s=z) == 1


# ---- ownership (required actor) ------------------------------------------------------------------------------------------

def test_join_by_another_driver_is_refused_and_changes_nothing(ctx):
    holder, b, other = ctx.w.shipments(3)
    ctx.hold(holder)
    r = join_waitlist(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(other), shipment_id=b, idempotency_key=key(),
                      **ctx.w.window_kwargs(9, with_end=False))
    assert r.outcome == "NOT_YOUR_BOOKING"
    assert ctx.w.count("waitlist_entries", "shipment_id = :s", s=b) == 0 and ctx.outbox("WAITLIST_JOINED", b) == 0
    ok = join_waitlist(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, shipment_id=b, idempotency_key=key(),
                       **ctx.w.window_kwargs(9, with_end=False))
    assert ok.outcome == "WAITING"  # OPS may join for a driver
    assert ctx.w.one("SELECT actor_type FROM audit_log WHERE action = 'WAITLIST_JOINED' AND shipment_id = :s", s=b)["actor_type"] == "OPS"


def test_accept_decline_leave_by_another_driver_are_refused_and_change_nothing(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    ctx.c.set(h.expires_at)
    ctx.sweep(WL)
    thief = DRIVER_OF(c)
    before = ctx.entry(eb.entry_id)
    assert accept_offer(ctx.e, ctx.c, ctx.s, actor=thief, entry_id=eb.entry_id, idempotency_key=key()).outcome == "NOT_YOUR_BOOKING"
    assert decline_offer(ctx.e, ctx.c, actor=thief, entry_id=eb.entry_id).outcome == "NOT_YOUR_BOOKING"
    assert leave_waitlist(ctx.e, ctx.c, actor=thief, entry_id=eb.entry_id).outcome == "NOT_YOUR_BOOKING"
    assert ctx.entry(eb.entry_id) == before and ctx.entry(eb.entry_id)["status"] == "OFFERED"
    assert ctx.w.count("capacity_claims", "shipment_id = :s", s=b) == 0
    assert ctx.w.count("audit_log", "entity_type = 'waitlist_entry' AND entity_id = :e AND action <> 'WAITLIST_OFFERED' "
                       "AND action <> 'WAITLIST_JOINED'", e=str(eb.entry_id)) == 0


def test_ops_may_accept_for_a_driver_and_the_actor_is_required(ctx):
    holder, h, (b, c), (eb, ec) = full_window(ctx)
    ctx.c.set(h.expires_at)
    ctx.sweep(WL)
    r = accept_offer(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, entry_id=eb.entry_id, idempotency_key=key())
    assert r.outcome == "HELD" and ctx.w.claim(r.claim_id)["status"] == "HELD"
    assert ctx.w.one("SELECT actor_type FROM audit_log WHERE action = 'WAITLIST_ACCEPTED' AND entity_id = :e",
                     e=str(eb.entry_id))["actor_type"] == "OPS"
    with pytest.raises(TypeError):  # no default actor any more
        accept_offer(ctx.e, ctx.c, ctx.s, entry_id=ec.entry_id, idempotency_key=key())
    with pytest.raises(ValueError):
        leave_waitlist(ctx.e, ctx.c, actor=cap.Actor("OPS", ""), entry_id=ec.entry_id)
