"""B4: search, hold, release, expire, request (real PostgreSQL, FakeClock)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, SYS_ACTOR, ist, key


def hold(world, engine, clock, settings, sid, hour=9, k=None, actor=None):
    return cap.hold_window(engine, clock, settings, actor=actor or DRIVER_OF(sid), idempotency_key=k or key("hold"),
                           shipment_id=sid, **world.window_kwargs(hour))


# ---- search ------------------------------------------------------------------------------------------------

def test_search_lists_free_feasible_windows_without_reserving(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    world.leave_free(9, 1)
    before = world.count("capacity_claims")
    res = cap.search_windows(cap_engine, clock, sid, after=ist(8), before=ist(11), settings=settings)
    assert res.outcome == R.OK
    assert [o.window_start for o in res.options] == [ist(8), ist(9), ist(10)]
    assert {o.window_start: o.free_slots for o in res.options} == {ist(8): 3, ist(9): 1, ist(10): 3}
    assert world.count("capacity_claims") == before  # reading is not reserving


def test_search_ignores_held_slots_unlike_the_supplied_view(world, cap_engine, clock, settings):
    a, b = world.shipments(2)
    world.leave_free(9, 1)
    assert hold(world, cap_engine, clock, settings, a).outcome == R.HELD
    # v_slot_availability would still call the slot free (it only reads appointments); search must not
    res = cap.search_windows(cap_engine, clock, b, after=ist(9), before=ist(10), settings=settings)
    assert res.options == ()


def test_search_refuses_invalid_order(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    world.invalidate(sid)
    res = cap.search_windows(cap_engine, clock, sid, after=ist(8), settings=settings)
    assert res.outcome == R.ORDER_NOT_BOOKABLE and "ORDER_INVALID" in res.reasons


# ---- hold --------------------------------------------------------------------------------------------------

def test_hold_creates_held_claim_with_ttl_audit_outbox(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    r = hold(world, cap_engine, clock, settings, sid)
    assert r.outcome == R.HELD and r.status == "HELD" and not r.replayed
    assert r.expires_at == NOW + timedelta(minutes=settings.hold_ttl_min)
    c = world.claim(r.claim_id)
    assert (c["status"], c["appointment_id"], c["created_by_type"]) == ("HELD", None, "DRIVER")
    assert r.dock_code == "D1"  # lowest dock code first
    assert world.count("audit_log", "action = 'HOLD_CREATED' AND entity_id = :e", e=r.claim_id) == 1
    assert world.count("outbox", "event_type = 'HOLD_CREATED' AND aggregate_id = :e", e=r.claim_id) == 0  # Q12: internal event, not enqueued (see audit_log)
    assert world.count("appointments", "shipment_id = :s", s=sid) == 0  # nothing promised


def test_hold_pins_one_slot_and_second_shipment_gets_next_dock(world, cap_engine, clock, settings):
    a, b = world.shipments(2)
    ra = hold(world, cap_engine, clock, settings, a)
    rb = hold(world, cap_engine, clock, settings, b)
    assert {ra.dock_code, rb.dock_code} == {"D1", "D2"}


def test_window_taken_returns_alternatives_and_changes_nothing(world, cap_engine, clock, settings):
    a, b = world.shipments(2)
    world.leave_free(9, 1)
    assert hold(world, cap_engine, clock, settings, a).outcome == R.HELD
    n_claims, n_audit = world.count("capacity_claims"), world.count("audit_log", "shipment_id = :s", s=b)
    r = hold(world, cap_engine, clock, settings, b)
    assert r.outcome == R.WINDOW_TAKEN
    assert ist(9) not in [o.window_start for o in r.alternatives]
    assert [o.window_start for o in r.alternatives][:2] == [ist(7), ist(8)]
    assert len(r.alternatives) <= settings.max_options_shown
    assert world.count("capacity_claims") == n_claims
    assert world.count("audit_log", "shipment_id = :s", s=b) == n_audit  # rolled back with the transaction


def test_hold_refuses_window_without_feasible_slot(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    r = hold(world, cap_engine, clock, settings, sid, hour=6)  # no slots at 06:00 in this world
    assert r.outcome == R.NOT_FEASIBLE and r.reasons == ("WINDOW_NOT_FOUND",)
    world.set_slot_status(0, 9, "CLOSED")
    world.leave_free(9, 1)  # D1 closed, D2 and D3 blocked -> nothing feasible
    world.set_slot_status(1, 9, "BLOCKED")
    r = hold(world, cap_engine, clock, settings, sid, hour=9)
    assert r.outcome == R.NOT_FEASIBLE and "SLOT_NOT_OPEN" in r.reasons


def test_hold_wrong_facility_is_refused(world, make_world, cap_engine, clock, settings):
    other = make_world()
    (sid,) = world.shipments()
    r = cap.hold_window(cap_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key(), shipment_id=sid,
                        **other.window_kwargs(9))
    assert r.outcome == R.NOT_FEASIBLE and r.reasons == ("WRONG_FACILITY",)


def test_hold_refuses_eta_too_late(world, cap_engine, clock, settings):
    (sid,) = world.shipments(eta_hour=8.5)  # IN_TRANSIT, latest ETA about 08:30 -> 07:00 and 08:00 are too early
    r = hold(world, cap_engine, clock, settings, sid, hour=8)
    assert r.outcome == R.NOT_FEASIBLE and "ETA_TOO_LATE" in r.reasons


def test_second_hold_releases_the_first_in_same_transaction(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    first = hold(world, cap_engine, clock, settings, sid, hour=9)
    second = hold(world, cap_engine, clock, settings, sid, hour=10)
    assert second.outcome == R.HELD and second.detail["released_claim_id"] == first.claim_id
    old = world.claim(first.claim_id)
    assert (old["status"], old["end_reason"]) == ("RELEASED", "PICKED_ANOTHER_WINDOW")
    assert world.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=first.slot_id) == 0  # Q12: internal event, not enqueued (see audit_log)


def test_failed_second_pick_keeps_the_first_hold(world, cap_engine, clock, settings):
    a, b = world.shipments(2)
    world.leave_free(10, 1)
    first = hold(world, cap_engine, clock, settings, a, hour=9)
    assert hold(world, cap_engine, clock, settings, b, hour=10).outcome == R.HELD
    r = hold(world, cap_engine, clock, settings, a, hour=10)  # taken by b
    assert r.outcome == R.WINDOW_TAKEN
    assert world.claim(first.claim_id)["status"] == "HELD"  # rolled back: still holding 09:00


def test_repicking_the_same_window_is_not_a_window_taken(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    world.leave_free(9, 1)
    first = hold(world, cap_engine, clock, settings, sid, hour=9)
    again = hold(world, cap_engine, clock, settings, sid, hour=9)
    assert again.outcome == R.HELD and again.claim_id != first.claim_id
    assert world.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=first.slot_id) == 0


def test_hold_refused_while_a_request_is_pending(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    h = hold(world, cap_engine, clock, settings, sid)
    req = cap.request_booking(cap_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=h.claim_id)
    assert req.outcome == R.REQUESTED
    r = hold(world, cap_engine, clock, settings, sid, hour=11)
    assert r.outcome == R.REQUEST_PENDING and r.claim_id == h.claim_id


def test_hold_refuses_cancelled_and_completed_shipments(world, cap_engine, clock, settings):
    a, b = world.shipments(2)
    with cap_engine.begin() as c:
        from sqlalchemy import text
        c.execute(text("UPDATE shipments SET current_status = 'CANCELLED' WHERE shipment_id = :s"), {"s": a})
        c.execute(text("UPDATE shipments SET current_status = 'COMPLETED' WHERE shipment_id = :s"), {"s": b})
    for sid, reason in ((a, "SHIPMENT_CANCELLED"), (b, "SHIPMENT_COMPLETED")):
        r = hold(world, cap_engine, clock, settings, sid)
        assert r.outcome == R.ORDER_NOT_BOOKABLE and reason in r.reasons


def test_hold_refuses_invalid_order_and_missing_check(world, cap_engine, clock, settings):
    a, b = world.shipments(2)
    world.invalidate(a)
    r = hold(world, cap_engine, clock, settings, a)
    assert r.outcome == R.ORDER_NOT_BOOKABLE and r.reasons[:2] == ("ORDER_INVALID", "DRIVER_MISSING_OR_INACTIVE")
    with cap_engine.begin() as c:
        from sqlalchemy import text
        c.execute(text("UPDATE order_checks SET is_current = false WHERE shipment_id = :s"), {"s": b})
    assert hold(world, cap_engine, clock, settings, b).reasons == ("ORDER_CHECK_MISSING",)


def test_priority_defaulted_order_is_still_bookable(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    with cap_engine.begin() as c:
        from sqlalchemy import text
        c.execute(text("UPDATE order_checks SET priority_defaulted = true WHERE shipment_id = :s"), {"s": sid})
    assert hold(world, cap_engine, clock, settings, sid).outcome == R.HELD


def test_hold_ttl_comes_from_settings(world, cap_engine, clock):
    from setuhaul.config import Settings
    (sid,) = world.shipments()
    r = hold(world, cap_engine, clock, Settings(hold_ttl_min=3), sid)
    assert r.expires_at == NOW + timedelta(minutes=3)


def test_hold_fresh_recheck_skips_slot_blocked_after_the_search(world, cap_engine, clock, settings):
    """A dock breakdown recorded after the pre-read: the locked slot's fresh re-check rejects it, the next dock is used."""
    (sid,) = world.shipments()
    from sqlalchemy import text
    with cap_engine.begin() as c:
        c.execute(text("""INSERT INTO dock_status_events (dock_event_id, dock_id, event_type, event_start_ts,
                          event_end_ts, reason, created_at) VALUES (:e, :d, 'BREAKDOWN', :a, :b, 'test', :now)"""),
                  {"e": f"DE-{world.n}", "d": world.dock_ids[0], "a": ist(8), "b": ist(12), "now": NOW})
    r = hold(world, cap_engine, clock, settings, sid, hour=9)
    assert r.outcome == R.HELD and r.dock_code == "D2"


def test_actor_not_allowed(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    with pytest.raises(cap.ActorNotAllowed):
        hold(world, cap_engine, clock, settings, sid, actor=OPS_ACTOR)


# ---- release / expire --------------------------------------------------------------------------------------

def test_release_hold_frees_the_slot(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    h = hold(world, cap_engine, clock, settings, sid)
    r = cap.release_hold(cap_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=h.claim_id)
    assert r.outcome == R.RELEASED
    c = world.claim(h.claim_id)
    assert c["status"] == "RELEASED" and c["ended_at"] == NOW
    assert world.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=h.slot_id) == 0  # Q12: internal event, not enqueued (see audit_log)
    assert world.count("audit_log", "action = 'CLAIM_RELEASED' AND entity_id = :e", e=h.claim_id) == 1


def test_expiry_boundary(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    h = hold(world, cap_engine, clock, settings, sid)
    clock.set(h.expires_at - timedelta(seconds=1))
    early = cap.expire_hold(cap_engine, clock, settings, actor=SYS_ACTOR, idempotency_key=key(), claim_id=h.claim_id)
    assert early.outcome == R.NOT_EXPIRED and world.claim(h.claim_id)["status"] == "HELD"
    clock.set(h.expires_at)  # now == expires_at counts as expired
    r = cap.expire_hold(cap_engine, clock, settings, actor=SYS_ACTOR, idempotency_key=key(), claim_id=h.claim_id)
    assert r.outcome == R.EXPIRED and world.claim(h.claim_id)["status"] == "EXPIRED"
    assert world.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=h.slot_id) == 0  # Q12: internal event, not enqueued (see audit_log)
    # the slot can be held again
    (other,) = world.shipments()
    world.leave_free(9, 1)
    assert hold(world, cap_engine, clock, settings, other).slot_id == h.slot_id


def test_request_on_expired_hold_marks_it_expired(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    h = hold(world, cap_engine, clock, settings, sid)
    clock.set(h.expires_at)  # boundary
    r = cap.request_booking(cap_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=h.claim_id)
    assert r.outcome == R.HOLD_EXPIRED
    assert world.claim(h.claim_id)["status"] == "EXPIRED"  # committed, not rolled back
    assert world.count("appointments", "shipment_id = :s", s=sid) == 0


# ---- request ----------------------------------------------------------------------------------------------

def test_request_booking_creates_pending_appointment(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    h = hold(world, cap_engine, clock, settings, sid)
    r = cap.request_booking(cap_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=h.claim_id)
    assert r.outcome == R.REQUESTED and r.detail["rebook"] is False
    c = world.claim(h.claim_id)
    a = world.appt(c["appointment_id"])
    assert (c["status"], c["expires_at"]) == ("REQUESTED", None)
    assert (a["appointment_status"], a["booking_source"], a["is_current"]) == ("PENDING_CONFIRMATION", "DRIVER_CHAT", True)
    assert world.count("outbox", "event_type = 'BOOKING_REQUESTED' AND aggregate_id = :e", e=h.claim_id) == 1
    assert world.count("audit_log", "action = 'BOOKING_REQUESTED' AND entity_id = :e", e=h.claim_id) == 1


def test_request_rechecks_feasibility_and_releases_on_failure(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    h = hold(world, cap_engine, clock, settings, sid, hour=9)
    from sqlalchemy import text
    with cap_engine.begin() as c:  # the truck's ETA slips to 09:20 -> 09:00 can no longer be met
        c.execute(text("""INSERT INTO eta_updates (eta_update_id, shipment_id, source_type, declared_eta_ts,
                          confidence_code, created_at) VALUES (:e, :s, 'DRIVER_DECLARED', :eta, 'HIGH', :now)"""),
                  {"e": f"ETA-{world.n}", "s": sid, "eta": ist(9, 20), "now": NOW + timedelta(minutes=1)})
    clock.advance(minutes=2)
    r = cap.request_booking(cap_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=h.claim_id)
    assert r.outcome == R.NOT_FEASIBLE and "ETA_TOO_LATE" in r.reasons
    c = world.claim(h.claim_id)
    assert (c["status"], c["end_reason"]) == ("RELEASED", "NOT_FEASIBLE")
    assert world.count("appointments", "shipment_id = :s", s=sid) == 0
    assert world.count("outbox", "event_type = 'SLOT_FREED' AND aggregate_id = :s", s=h.slot_id) == 0  # Q12: internal event, not enqueued (see audit_log)


def test_request_refuses_invalid_order_and_keeps_hold(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    h = hold(world, cap_engine, clock, settings, sid)
    world.invalidate(sid)
    r = cap.request_booking(cap_engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key(), claim_id=h.claim_id)
    assert r.outcome == R.ORDER_NOT_BOOKABLE
    assert world.claim(h.claim_id)["status"] == "HELD"


def test_unknown_claim(world, cap_engine, clock, settings):
    r = cap.release_hold(cap_engine, clock, settings, actor=cap.Actor(cap.DRIVER, "x"), idempotency_key=key(),
                         claim_id="00000000-0000-0000-0000-000000000000")
    assert r.outcome == R.CLAIM_NOT_FOUND
    r = cap.release_hold(cap_engine, clock, settings, actor=cap.Actor(cap.DRIVER, "x"), idempotency_key=key(),
                         claim_id="not-a-uuid")
    assert r.outcome == R.CLAIM_NOT_FOUND
