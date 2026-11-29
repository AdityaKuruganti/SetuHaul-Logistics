"""B4 seed sanity: the supplied data behaves under the capacity service (dedicated seeded test database)."""
from __future__ import annotations

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from setuhaul.clock import FakeClock
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import OPS_ACTOR, key
from tests.conftest import SEED_CLOCK_START


@pytest.fixture
def sclock():
    return FakeClock(SEED_CLOCK_START)


def seeded_claim(engine, shipment_id):
    with engine.connect() as c:
        return c.execute(text("SELECT claim_id::text AS claim_id, status, appointment_id, slot_id FROM capacity_claims "
                              "WHERE shipment_id = :s AND run_index = 0 AND status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')"),
                         {"s": shipment_id}).mappings().one()


def state(engine, claim_id):
    with engine.connect() as c:
        return c.execute(text("SELECT c.status, a.appointment_status, a.is_current FROM capacity_claims c "
                              "JOIN appointments a USING (appointment_id) WHERE c.claim_id = CAST(:c AS uuid)"),
                         {"c": claim_id}).one()


@pytest.mark.parametrize("sid,appt,expected_reason", [("SHP1013", "APT1013A", ["ETA_TOO_LATE", "UNLOAD_EXCEEDS_SLOT"]),
                                                      ("SHP1014", "APT1014A", ["OVERWEIGHT_FOR_DOCK", "ETA_TOO_LATE", "UNLOAD_EXCEEDS_SLOT"])])
def test_confirm_of_the_seeded_requests_is_refused_on_their_real_reasons(cap_engine, sclock, settings, sid, appt,
                                                                          expected_reason):
    """The seed has two driver-chat requests waiting for ops. Their slots do not pass the feasibility re-check
    (open questions Q5 / Q7; since B4.1 also because a 60-minute slot cannot hold unload + buffer), so a plain confirm is refused with the real reasons and the claim stays REQUESTED."""
    c = seeded_claim(cap_engine, sid)
    assert (c["status"], c["appointment_id"]) == ("REQUESTED", appt)
    r = cap.confirm_booking(cap_engine, sclock, settings, actor=OPS_ACTOR, idempotency_key=key("seed"), claim_id=c["claim_id"])
    assert r.outcome == R.NOT_FEASIBLE and sorted(r.reasons) == sorted(expected_reason), r
    assert tuple(state(cap_engine, c["claim_id"])) == ("REQUESTED", "PENDING_CONFIRMATION", True)
    with cap_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM outbox WHERE event_type = 'BOOKING_CONFIRMED' AND aggregate_id = :c"),
                            {"c": c["claim_id"]}).scalar_one() == 0


def test_ops_confirms_a_seeded_request_on_a_feasible_target_dock(cap_engine, sclock, settings):
    """Ops moves SHP1014's request to a free, feasible dock slot (found through search) and confirms it there."""
    sid = "SHP1014"
    c = seeded_claim(cap_engine, sid)
    assert c["status"] == "REQUESTED"
    found = cap.search_windows(cap_engine, sclock, sid, after=sclock.now(), settings=settings)
    assert found.outcome == R.OK and found.options, "the seed should offer SHP1014 at least one window"
    confirmed = None
    for option in found.options:
        with cap_engine.connect() as conn:
            candidates = conn.execute(text("""SELECT s.slot_id FROM appointment_slots s JOIN docks d USING (dock_id)
                WHERE s.facility_id = :f AND s.slot_start_ts = :a AND s.slot_status = 'OPEN'
                  AND NOT EXISTS (SELECT 1 FROM capacity_claims k WHERE k.slot_id = s.slot_id AND k.status IN
                                  ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')) ORDER BY d.dock_code"""),
                                      {"f": option.facility_id, "a": option.window_start}).scalars().all()
        for slot_id in candidates:
            r = cap.confirm_booking(cap_engine, sclock, settings, actor=OPS_ACTOR, idempotency_key=key("seed"),
                                    claim_id=c["claim_id"], target_start_slot_id=slot_id)
            if r.outcome == R.CONFIRMED:
                confirmed = (slot_id, r)
                break
            assert r.outcome in (R.NOT_FEASIBLE, R.SLOT_NOT_FREE), r  # a refusal leaves the request untouched
            assert tuple(state(cap_engine, c["claim_id"]))[0] == "REQUESTED"
        if confirmed:
            break
    assert confirmed, "no feasible target dock accepted"
    assert tuple(state(cap_engine, c["claim_id"])) == ("CONFIRMED", "CONFIRMED", True)
    assert seeded_claim(cap_engine, sid)["slot_id"] == confirmed[0] != c["slot_id"]


def test_seeded_in_progress_claim_completes(cap_engine, sclock, settings):
    c = seeded_claim(cap_engine, "SHP1002")
    assert c["status"] == "IN_PROGRESS"
    r = cap.complete(cap_engine, sclock, settings, actor=cap.Actor(cap.SYSTEM, "gate"), idempotency_key=key("seed"),
                     claim_id=c["claim_id"])
    assert r.outcome == R.COMPLETED
    assert tuple(state(cap_engine, c["claim_id"])) == ("COMPLETED", "COMPLETED", True)


def test_seeded_truck_at_gate_cannot_cancel_by_chat(cap_engine, sclock, settings):
    c = seeded_claim(cap_engine, "SHP1003")  # WAITING in the yard
    with cap_engine.connect() as conn:
        drv = conn.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = 'SHP1003'")).scalar_one()
    r = cap.prepare_cancel(cap_engine, sclock, settings, actor=cap.Actor(cap.DRIVER, drv), idempotency_key=key("seed"),
                           claim_id=c["claim_id"])
    assert r.outcome == R.ESCALATE and r.escalation_id
    assert seeded_claim(cap_engine, "SHP1003")["status"] == "CONFIRMED"


def test_seeded_future_booking_can_be_cancelled_with_yes_and_the_slot_reopens(cap_engine, sclock, settings):
    c = seeded_claim(cap_engine, "SHP1020")  # ASSIGNED, confirmed slot at 18:00
    with cap_engine.connect() as conn:
        drv = conn.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = 'SHP1020'")).scalar_one()
    actor = cap.Actor(cap.DRIVER, drv)
    p = cap.prepare_cancel(cap_engine, sclock, settings, actor=actor, idempotency_key=key("seed"), claim_id=c["claim_id"])
    assert p.outcome == R.CANCEL_PREPARED
    r = cap.cancel_booking(cap_engine, sclock, settings, actor=actor, idempotency_key=key("seed"), token=p.token, explicit_yes=True)
    assert r.outcome == R.CANCELLED and r.escalation_id  # load left without a slot -> E9
    with cap_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM capacity_claims WHERE slot_id = :s AND status IN "
                                 "('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')"), {"s": c["slot_id"]}).scalar_one() == 0


def test_search_for_a_seeded_shipment_never_offers_taken_slots(cap_engine, sclock, settings):
    with cap_engine.connect() as conn:
        taken = set(conn.execute(text("SELECT slot_id FROM capacity_claims WHERE status IN "
                                      "('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')")).scalars().all())
        sid = "SHP1019"  # no active booking
    res = cap.search_windows(cap_engine, sclock, sid, after=sclock.now(), settings=settings)
    assert res.outcome in (R.OK, R.ORDER_NOT_BOOKABLE)
    if res.outcome == R.OK and res.options:
        # offered windows have at least one free slot that is not in the taken set
        with cap_engine.connect() as conn:
            for o in res.options:
                free = conn.execute(text("""SELECT count(*) FROM appointment_slots s WHERE s.facility_id = :f
                                            AND s.slot_start_ts = :a AND s.slot_status = 'OPEN'
                                            AND s.slot_id <> ALL(:t)"""),
                                    {"f": o.facility_id, "a": o.window_start, "b": o.window_end, "t": list(taken)}).scalar_one()
                assert free >= o.free_slots >= 1
