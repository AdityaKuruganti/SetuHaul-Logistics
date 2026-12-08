"""Bug 5: the hold TTL restarts when the driver is told about the hold (after the reply), bounded by a total cap."""
from __future__ import annotations

from datetime import timedelta

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, SYS_ACTOR, key


def _hold(world, engine, clock, settings, sid, hour=9):
    return cap.hold_window(engine, clock, settings, actor=DRIVER_OF(sid), idempotency_key=key("hold"),
                           shipment_id=sid, **world.window_kwargs(hour))


def _extend(engine, clock, settings, claim_id):
    return cap.extend_hold_after_reply(engine, clock, settings, claim_id=claim_id)


def test_slow_turn_restarts_ttl_from_reply_time(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    r = _hold(world, cap_engine, clock, settings, sid)
    clock.advance(minutes=4)  # the LLM is slow
    new = _extend(cap_engine, clock, settings, r.claim_id)
    assert new == clock.now() + timedelta(minutes=settings.hold_ttl_min)
    assert world.claim(r.claim_id)["expires_at"] == new
    assert world.count("audit_log", "action = 'HOLD_EXTENDED' AND entity_id = :e", e=r.claim_id) == 1


def test_total_life_is_capped(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    r = _hold(world, cap_engine, clock, settings, sid)
    clock.advance(minutes=9)
    new = _extend(cap_engine, clock, settings, r.claim_id)
    cap_total = timedelta(seconds=cap.hold_max_total_seconds(settings))
    assert cap_total == timedelta(minutes=settings.hold_ttl_min + 5)
    assert new == NOW + cap_total  # now + TTL would be 19 min, the cap is 15
    assert _extend(cap_engine, clock, settings, r.claim_id) is None  # never shortened or pushed further


def test_cap_is_configurable(world, cap_engine, clock, settings):
    settings = settings.model_copy(update={"hold_max_total_seconds": 12 * 60})
    (sid,) = world.shipments()
    r = _hold(world, cap_engine, clock, settings, sid)
    clock.advance(minutes=5)
    assert _extend(cap_engine, clock, settings, r.claim_id) == NOW + timedelta(minutes=12)


def test_never_shortens(world, cap_engine, clock, settings):
    (sid,) = world.shipments()
    r = _hold(world, cap_engine, clock, settings, sid)
    before = world.claim(r.claim_id)["expires_at"]
    assert _extend(cap_engine, clock, settings, r.claim_id) is None  # immediate reply: now + TTL == expires_at
    assert world.claim(r.claim_id)["expires_at"] == before


def test_other_holds_are_unchanged(world, cap_engine, clock, settings):
    a, b = world.shipments(2)
    ra = _hold(world, cap_engine, clock, settings, a, hour=9)
    rb = _hold(world, cap_engine, clock, settings, b, hour=10)
    clock.advance(minutes=4)
    _extend(cap_engine, clock, settings, ra.claim_id)
    assert world.claim(rb.claim_id)["expires_at"] == rb.expires_at


def test_expired_or_released_hold_is_not_revived(world, cap_engine, clock, settings):
    a, b = world.shipments(2)
    ra = _hold(world, cap_engine, clock, settings, a, hour=9)
    rb = _hold(world, cap_engine, clock, settings, b, hour=10)
    cap.release_hold(cap_engine, clock, settings, actor=DRIVER_OF(b), idempotency_key=key("rel"), claim_id=rb.claim_id)
    clock.advance(minutes=11)  # past the TTL, sweeper has not run yet
    assert _extend(cap_engine, clock, settings, ra.claim_id) is None
    assert _extend(cap_engine, clock, settings, rb.claim_id) is None
    assert world.claim(ra.claim_id)["expires_at"] == ra.expires_at
    res = cap.expire_hold(cap_engine, clock, settings, actor=SYS_ACTOR, idempotency_key=key("exp"),
                          claim_id=ra.claim_id)
    assert res.outcome == R.EXPIRED
    assert _extend(cap_engine, clock, settings, ra.claim_id) is None
    assert world.claim(ra.claim_id)["status"] == "EXPIRED"


def test_swap_clock_time_keeps_window_times():
    from setuhaul.agent.nodes import swap_clock_time
    r = "Option: 10:30-11:30 held until 10:30. Hold 10:30 to 11:30 ok."
    assert swap_clock_time(r, "10:30", "10:40") == "Option: 10:30-11:30 held until 10:40. Hold 10:30 to 11:30 ok."
    assert swap_clock_time("held until 14:05", "14:05", "14:15") == "held until 14:15"
