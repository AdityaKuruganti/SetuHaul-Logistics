"""B7a facility events service: step matrix, late entry, undo, unexpected truck, wrong dock, rollback,
driver reports never move a stage. Uses B4's synthetic worlds (tests/capacity_fixtures.py)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul.capacity import book_initial
from setuhaul.facility import FacilityActor, find_truck, record_step, record_unexpected_truck, undo_step, STEPS
from setuhaul.facility import service as F
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import NOW, OPS_ACTOR, ist, key

OPS_USER = FacilityActor("1", "OPS")
LEAD_USER = FacilityActor("9", "OPS_LEAD")


def staff(world, uid="2"):
    return FacilityActor(uid, "STAFF", world.facility_id)


def book(world, clock, settings, sid, hour=8, dock=0):
    r = book_initial(world.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("bk"), shipment_id=sid,
                     start_slot_id=world.slot(dock, hour))
    assert r.outcome == "CONFIRMED", r
    return r


def step(world, clock, settings, sid, name, actor=None, **kw):
    return record_step(world.engine, clock, settings, actor=actor or OPS_USER, shipment_id=sid, step=name,
                       idempotency_key=key("st"), **kw)


def ship_status(world, sid):
    return world.one("SELECT current_status FROM shipments WHERE shipment_id = :s", s=sid)["current_status"]


def claim_status(world, sid):
    return world.one("SELECT status FROM capacity_claims WHERE shipment_id = :s AND run_index = 0 "
                     "ORDER BY created_at DESC LIMIT 1", s=sid)["status"]


def checkin(world, sid):
    return world.one("SELECT * FROM facility_checkins WHERE shipment_id = :s", s=sid)


def test_full_chain_moves_stage_and_claim_together(world, clock, settings):
    sid = world.shipments(1)[0]
    r = book(world, clock, settings, sid)
    clock.set(ist(8, 0))
    out = step(world, clock, settings, sid, "GATE_IN")
    assert out.outcome == "RECORDED" and out.shipment_status == "AT_GATE" and out.next_step == "SEND_TO_DOCK"
    assert out.detail["arrival_state"] == "ON_TIME"
    assert ship_status(world, sid) == "AT_GATE" and claim_status(world, sid) == "CONFIRMED"
    assert checkin(world, sid)["queue_position"] == 1
    clock.advance(minutes=2)
    out = step(world, clock, settings, sid, "SEND_TO_DOCK")
    assert out.dock_code == "D1" and checkin(world, sid)["queue_state"] == "CALLED_TO_DOCK"
    assert world.count("outbox", "event_type = 'DRIVER_SEND_TO_DOCK' AND shipment_id = :s", s=sid) == 1
    clock.advance(minutes=3)
    out = step(world, clock, settings, sid, "DOCK_IN")
    assert out.shipment_status == "IN_DOCK" and out.claim_status == "IN_PROGRESS"
    assert world.appt(r.appointment_id)["appointment_status"] == "IN_PROGRESS"
    assert checkin(world, sid)["queue_position"] is None
    clock.advance(minutes=1)
    assert step(world, clock, settings, sid, "UNLOAD_START").shipment_status == "IN_DOCK"
    clock.advance(minutes=40)
    out = step(world, clock, settings, sid, "UNLOAD_END")
    assert out.shipment_status == "COMPLETED" and out.claim_status == "COMPLETED"
    assert world.count("outbox", "event_type = 'DRIVER_UNLOAD_DONE' AND shipment_id = :s", s=sid) == 1
    clock.advance(minutes=5)
    out = step(world, clock, settings, sid, "GATE_OUT")
    assert out.next_step is None
    c = checkin(world, sid)
    assert c["gate_in_ts"] == ist(8, 0) and c["dock_in_ts"] == ist(8, 5) and c["unload_end_ts"] == ist(8, 46)
    assert c["gate_out_ts"] == ist(8, 51) and c["actual_dock_id"] == world.dock_ids[0]
    assert world.count("facility_events", "shipment_id = :s AND event_type = 'YARD_QUEUE'", s=sid) == 1
    assert world.count("audit_log", "shipment_id = :s AND action LIKE 'FACILITY_%'", s=sid) == 6


@pytest.mark.parametrize("done", range(len(STEPS) + 1))
def test_only_the_next_valid_step_is_accepted(world, clock, settings, done):
    sid = world.shipments(1)[0]
    book(world, clock, settings, sid)
    clock.set(ist(8, 0))
    for name in STEPS[:done]:
        assert step(world, clock, settings, sid, name).outcome == "RECORDED"
        clock.advance(minutes=1)
    expected = STEPS[done] if done < len(STEPS) else None
    events_before = world.count("facility_events", "shipment_id = :s", s=sid)
    for name in STEPS:
        if name == expected:
            continue
        out = step(world, clock, settings, sid, name)
        assert out.outcome == "OUT_OF_ORDER" and out.next_step == expected, (done, name, out)
    assert world.count("facility_events", "shipment_id = :s", s=sid) == events_before  # nothing written


def test_late_entry_needs_reason_and_valid_time(world, clock, settings):
    sid = world.shipments(1)[0]
    book(world, clock, settings, sid)
    clock.set(ist(8, 20))
    assert step(world, clock, settings, sid, "GATE_IN", event_ts=ist(8, 10)).outcome == "LATE_REASON_REQUIRED"
    assert step(world, clock, settings, sid, "GATE_IN", event_ts=ist(8, 10), late_reason="  ").outcome == \
        "LATE_REASON_REQUIRED"
    assert step(world, clock, settings, sid, "GATE_IN", event_ts=ist(8, 30)).outcome == "LATE_TIME_INVALID"
    assert world.count("facility_events", "shipment_id = :s", s=sid) == 0
    out = step(world, clock, settings, sid, "GATE_IN", event_ts=ist(8, 10), late_reason="tablet offline")
    assert out.outcome == "RECORDED" and out.is_late_entry and "LATE_ENTRY" in out.reasons
    ev = world.one("SELECT * FROM facility_events WHERE id = :i", i=out.event_id)
    assert ev["is_late_entry"] and ev["late_reason"] == "tablet offline" and ev["event_ts"] == ist(8, 10)
    assert ev["recorded_at"] == ist(8, 20)  # server time is kept beside the claimed time
    # the next step cannot be earlier than the previous one
    assert step(world, clock, settings, sid, "SEND_TO_DOCK", event_ts=ist(8, 5),
                late_reason="x").outcome == "LATE_TIME_INVALID"
    # an explicit time equal to now is not a late entry and needs no reason
    assert step(world, clock, settings, sid, "SEND_TO_DOCK", event_ts=clock.now()).is_late_entry is False


def test_undo_inside_window_restores_everything(world, clock, settings):
    sid = world.shipments(1)[0]
    book(world, clock, settings, sid)
    clock.set(ist(8, 0))
    for name in ("GATE_IN", "SEND_TO_DOCK", "DOCK_IN"):
        step(world, clock, settings, sid, name)
        clock.advance(seconds=30)
    assert claim_status(world, sid) == "IN_PROGRESS"
    out = undo_step(world.engine, clock, settings, actor=OPS_USER, shipment_id=sid, idempotency_key=key("u"))
    assert out.outcome == "UNDONE" and out.step == "DOCK_IN" and out.next_step == "DOCK_IN"
    assert claim_status(world, sid) == "CONFIRMED" and ship_status(world, sid) == "AT_GATE"
    c = checkin(world, sid)
    assert c["dock_in_ts"] is None and c["queue_state"] == "CALLED_TO_DOCK" and c["gate_in_ts"] == ist(8, 0)
    # redo works, and undo of undo-ed steps one by one back to the start restores the pre-visit status
    clock.advance(seconds=20)
    for expect in ("SEND_TO_DOCK", "GATE_IN"):
        assert undo_step(world.engine, clock, settings, actor=OPS_USER, shipment_id=sid,
                         idempotency_key=key("u")).step == expect
    assert ship_status(world, sid) == "IN_TRANSIT"
    assert checkin(world, sid)["gate_in_ts"] is None
    assert undo_step(world.engine, clock, settings, actor=OPS_USER, shipment_id=sid,
                     idempotency_key=key("u")).outcome == "NOTHING_TO_UNDO"


def test_undo_unload_end_reverses_completion(world, clock, settings):
    sid = world.shipments(1)[0]
    book(world, clock, settings, sid)
    clock.set(ist(8, 0))
    for name in ("GATE_IN", "SEND_TO_DOCK", "DOCK_IN", "UNLOAD_START", "UNLOAD_END"):
        step(world, clock, settings, sid, name)
        clock.advance(seconds=10)
    assert claim_status(world, sid) == "COMPLETED"
    out = undo_step(world.engine, clock, settings, actor=OPS_USER, shipment_id=sid, idempotency_key=key("u"))
    assert out.outcome == "UNDONE" and out.claim_status == "IN_PROGRESS" and ship_status(world, sid) == "IN_DOCK"


def test_undo_after_window_refused_and_nothing_changes(world, clock, settings):
    sid = world.shipments(1)[0]
    book(world, clock, settings, sid)
    clock.set(ist(8, 0))
    for name in ("GATE_IN", "SEND_TO_DOCK", "DOCK_IN"):
        step(world, clock, settings, sid, name)
    clock.advance(minutes=settings.undo_window_min, seconds=1)
    out = undo_step(world.engine, clock, settings, actor=OPS_USER, shipment_id=sid, idempotency_key=key("u"))
    assert out.outcome == "UNDO_WINDOW_PASSED"
    assert claim_status(world, sid) == "IN_PROGRESS" and ship_status(world, sid) == "IN_DOCK"
    assert world.count("facility_events", "shipment_id = :s AND undone_at IS NOT NULL", s=sid) == 0


def test_undo_only_by_same_staff_or_ops(world, clock, settings):
    sid = world.shipments(1)[0]
    book(world, clock, settings, sid)
    clock.set(ist(8, 0))
    step(world, clock, settings, sid, "GATE_IN", actor=staff(world, "2"))
    other = undo_step(world.engine, clock, settings, actor=staff(world, "3"), shipment_id=sid,
                      idempotency_key=key("u"))
    assert other.outcome == "UNDO_NOT_ALLOWED"
    assert undo_step(world.engine, clock, settings, actor=staff(world, "2"), shipment_id=sid,
                     idempotency_key=key("u")).outcome == "UNDONE"
    step(world, clock, settings, sid, "GATE_IN", actor=staff(world, "2"))
    assert undo_step(world.engine, clock, settings, actor=LEAD_USER, shipment_id=sid,
                     idempotency_key=key("u")).outcome == "UNDONE"
    ev = world.q("SELECT source, recorded_by FROM facility_events WHERE shipment_id = :s ORDER BY id", s=sid)
    assert ev[0]["source"] == "FACILITY_STAFF" and ev[0]["recorded_by"] == "2"


def test_staff_cannot_act_on_another_facility(world, make_world, clock, settings):
    sid = world.shipments(1)[0]
    other = make_world(docks=1)
    book(world, clock, settings, sid)
    clock.set(ist(8, 0))
    step(world, clock, settings, sid, "GATE_IN")  # ops
    foreign = FacilityActor("5", "STAFF", other.facility_id)
    assert step(world, clock, settings, sid, "SEND_TO_DOCK", actor=foreign).outcome == "NOT_YOUR_FACILITY"
    assert undo_step(world.engine, clock, settings, actor=foreign, shipment_id=sid,
                     idempotency_key=key("u")).outcome == "NOT_YOUR_FACILITY"
    # a foreign staff member tapping gate-in for a truck booked elsewhere records an UNEXPECTED truck at their gate
    sid2 = world.shipments(1)[0]
    book(world, clock, settings, sid2, hour=9, dock=1)
    assert step(world, clock, settings, sid2, "GATE_IN", actor=foreign).outcome == "UNEXPECTED_TRUCK"
    assert world.one("SELECT facility_id FROM facility_events WHERE shipment_id = :s", s=sid2)[
        "facility_id"] == other.facility_id


@pytest.mark.parametrize("case", ["no_booking", "other_day", "other_facility"])
def test_unexpected_truck_records_gate_in_and_raises_e11_without_booking(world, make_world, clock, settings, case):
    sid = world.shipments(1)[0]
    gate_facility = None
    if case == "other_day":
        r = book(world, clock, settings, sid)
        clock.set(ist(8, 0, day=11))
    elif case == "other_facility":
        other = make_world(docks=1)
        book(world, clock, settings, sid)
        clock.set(ist(8, 0))
        gate_facility = other.facility_id
    else:
        clock.set(ist(8, 0))
    out = step(world, clock, settings, sid, "GATE_IN", facility_id=gate_facility)
    assert out.outcome == "UNEXPECTED_TRUCK" and out.escalation_id
    esc = world.one("SELECT * FROM escalations WHERE escalation_id = :e", e=out.escalation_id)
    assert esc["trigger_code"] == "E11" and esc["status"] == "OPEN" and esc["handoff"]["facts"]["gate_event_id"]
    ev = world.one("SELECT * FROM facility_events WHERE id = :i", i=out.event_id)
    assert ev["is_unbooked"] and ev["shipment_id"] == sid
    assert world.count("facility_checkins", "shipment_id = :s", s=sid) == 0
    assert ship_status(world, sid) == "IN_TRANSIT"  # nothing moved
    bookings = world.count("capacity_claims", "shipment_id = :s AND status = 'CONFIRMED'", s=sid)
    assert bookings == (0 if case == "no_booking" else 1)  # the gate never creates a booking
    # an unbooked gate-in does not count as a step: the next step is still GATE_IN
    assert step(world, clock, settings, sid, "SEND_TO_DOCK").outcome in ("OUT_OF_ORDER",)


def test_unidentified_truck_button(world, clock, settings):
    clock.set(ist(8, 0))
    out = record_unexpected_truck(world.engine, clock, settings, actor=staff(world), facility_id=world.facility_id,
                                  idempotency_key=key("ut"),
                                  details={"truck_registration": "RJ14-XX-0001", "carrier_name": "Acme", "junk": "x"})
    assert out.outcome == "UNEXPECTED_TRUCK"
    ev = world.one("SELECT * FROM facility_events WHERE id = :i", i=out.event_id)
    assert ev["shipment_id"] is None and ev["details"]["identity"] == {
        "truck_registration": "RJ14-XX-0001", "carrier_name": "Acme"}
    esc = world.one("SELECT * FROM escalations WHERE escalation_id = :e", e=out.escalation_id)
    assert esc["trigger_code"] == "E11" and esc["shipment_id"] is None
    # same truck again today: the open escalation is reused (dedupe), not a second one
    again = record_unexpected_truck(world.engine, clock, settings, actor=staff(world), facility_id=world.facility_id,
                                    idempotency_key=key("ut"), details={"truck_registration": "rj14-xx-0001",
                                                                        "carrier_name": "Acme"})
    assert again.escalation_id == out.escalation_id


def test_wrong_dock_needs_reason_and_clash_raises_e11(world, clock, settings):
    a, b = world.shipments(2)
    book(world, clock, settings, a, hour=8, dock=0)
    book(world, clock, settings, b, hour=8, dock=1)  # D2 is busy 08:00-09:00
    clock.set(ist(8, 0))
    step(world, clock, settings, a, "GATE_IN")
    # sending A to a dock that is not its own needs a reason
    assert step(world, clock, settings, a, "SEND_TO_DOCK", dock_id=world.dock_ids[2]).outcome == \
        "WRONG_DOCK_REASON_REQUIRED"
    assert step(world, clock, settings, a, "SEND_TO_DOCK", dock_id="NOPE").outcome == "INVALID_DOCK"
    assert step(world, clock, settings, a, "SEND_TO_DOCK").outcome == "RECORDED"
    # dock-in at D2 instead of the sent D1: reason needed, and D2 is occupied by B's booking -> E11
    assert step(world, clock, settings, a, "DOCK_IN", dock_id=world.dock_ids[1]).outcome == \
        "WRONG_DOCK_REASON_REQUIRED"
    out = step(world, clock, settings, a, "DOCK_IN", dock_id=world.dock_ids[1], dock_reason="D1 jammed")
    assert out.outcome == "RECORDED" and out.escalation_id and "WRONG_DOCK_CLASH" in out.reasons
    assert checkin(world, a)["actual_dock_id"] == world.dock_ids[1]
    esc = world.one("SELECT * FROM escalations WHERE escalation_id = :e", e=out.escalation_id)
    assert esc["trigger_code"] == "E11" and esc["handoff"]["facts"]["clashing_shipment_id"] == b
    assert world.count("capacity_claims", "shipment_id = :s AND status IN ('CONFIRMED','IN_PROGRESS')", s=b) == 1


def test_wrong_dock_without_clash_is_recorded_without_escalation(world, clock, settings):
    a = world.shipments(1)[0]
    book(world, clock, settings, a, hour=8, dock=0)
    clock.set(ist(8, 0))
    step(world, clock, settings, a, "GATE_IN")
    step(world, clock, settings, a, "SEND_TO_DOCK")
    out = step(world, clock, settings, a, "DOCK_IN", dock_id=world.dock_ids[2], dock_reason="closer to door")
    assert out.outcome == "RECORDED" and out.escalation_id is None and out.dock_id == world.dock_ids[2]


def test_stage_and_claim_roll_back_together(world, clock, settings, monkeypatch):
    sid = world.shipments(1)[0]
    book(world, clock, settings, sid)
    clock.set(ist(8, 0))
    for name in ("GATE_IN", "SEND_TO_DOCK"):
        step(world, clock, settings, sid, name)
    before_events = world.count("facility_events", "shipment_id = :s", s=sid)

    def boom(*a, **k):
        raise RuntimeError("late failure after the claim moved")

    monkeypatch.setattr(F, "write_outbox", boom)  # runs after the claim transition and the stage update
    with pytest.raises(RuntimeError):
        step(world, clock, settings, sid, "DOCK_IN")
    assert claim_status(world, sid) == "CONFIRMED" and ship_status(world, sid) == "AT_GATE"
    assert world.count("facility_events", "shipment_id = :s", s=sid) == before_events
    assert checkin(world, sid)["dock_in_ts"] is None


def test_driver_reports_never_move_a_stage(world, clock, settings):
    sid = world.shipments(1)[0]
    book(world, clock, settings, sid)
    clock.set(ist(8, 0))
    driver = world.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"]
    snapshot = lambda: (ship_status(world, sid), claim_status(world, sid),  # noqa: E731
                        world.count("facility_checkins", "shipment_id = :s", s=sid),
                        world.count("facility_events", "shipment_id = :s", s=sid))
    before = snapshot()
    with world.engine.begin() as c:
        for kind in ("GATE_IN", "DOCK_IN", "DELIVERED"):
            c.execute(text("""INSERT INTO driver_facility_reports (shipment_id, driver_id, facility_id, report_type,
                              reported_ts, received_at, reported_dock_code, idempotency_key)
                              VALUES (:s, :d, :f, :t, :now, :now, 'D1', :k)"""),
                      {"s": sid, "d": driver, "f": world.facility_id, "t": kind, "now": clock.now(), "k": key("rep")})
    assert snapshot() == before
    # and the staff step is still the first one: a report did not advance the chain
    assert step(world, clock, settings, sid, "DOCK_IN").outcome == "OUT_OF_ORDER"
    assert step(world, clock, settings, sid, "GATE_IN").outcome == "RECORDED"


def test_idempotent_replay_and_key_reuse(world, clock, settings):
    sid = world.shipments(1)[0]
    book(world, clock, settings, sid)
    clock.set(ist(8, 0))
    k = key("same")
    a = record_step(world.engine, clock, settings, actor=OPS_USER, shipment_id=sid, step="GATE_IN", idempotency_key=k)
    b = record_step(world.engine, clock, settings, actor=OPS_USER, shipment_id=sid, step="GATE_IN", idempotency_key=k)
    assert b.replayed and b.event_id == a.event_id
    assert world.count("facility_events", "shipment_id = :s AND event_type = 'GATE_IN'", s=sid) == 1
    c = record_step(world.engine, clock, settings, actor=OPS_USER, shipment_id=sid, step="SEND_TO_DOCK",
                    idempotency_key=k)
    assert c.outcome == "IDEMPOTENCY_KEY_REUSED"


def test_arrival_state_and_queue_state(world, clock, settings):
    early, late = world.shipments(2)
    book(world, clock, settings, early, hour=10, dock=0)
    book(world, clock, settings, late, hour=9, dock=1)
    clock.set(ist(9, 5))
    assert step(world, clock, settings, early, "GATE_IN").detail["arrival_state"] == "EARLY"  # 10:00 slot, 55 min early
    assert checkin(world, early)["queue_state"] == "WAITING_EARLY"
    clock.set(ist(9, 45))
    assert step(world, clock, settings, late, "GATE_IN").detail["arrival_state"] == "LATE"  # 9:00 slot, 45 min late
    assert checkin(world, late)["queue_state"] == "WAITING_LATE"
    assert [checkin(world, s)["queue_position"] for s in (early, late)] == [1, 2]


def test_find_truck(world, clock, settings):
    a, b = world.shipments(2)
    book(world, clock, settings, a)
    with world.engine.connect() as c:
        hit = find_truck(c, "REG-W", facility_id=world.facility_id)
        assert {h["shipment_id"] for h in hit} == {a, b}
        assert [h["shipment_id"] for h in find_truck(c, "Driver W" + str(world.n), facility_id=world.facility_id)]
        assert find_truck(c, a, facility_id="FAC-ELSEWHERE") == []
        assert find_truck(c, "x") == []
