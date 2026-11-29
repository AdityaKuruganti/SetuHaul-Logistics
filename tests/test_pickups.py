"""B2: pickup tracking (real PostgreSQL, FakeClock)."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text

from setuhaul.cli import reset_db
from setuhaul.clock import FakeClock
from setuhaul.orders.importer import CarrierAssignment, import_carrier
from setuhaul.pickups.service import record_pickup

IST = timezone(timedelta(hours=5, minutes=30))
T0 = datetime(2026, 8, 4, 9, 0, tzinfo=IST)
SID = "SHP1018"  # seeded, ASSIGNED, no pickup yet, order ORD-260804-018
REF = "ORD-260804-018"


@pytest.fixture
def clock():
    return FakeClock(datetime(2026, 8, 4, 9, 30, tzinfo=IST))


def pickup(conn, clock, source="DRIVER_CHAT", at=T0, ref=REF, key=None, sid=SID):
    return record_pickup(conn, clock, shipment_id=sid, source=source, departure_ts=at,
                         reported_order_reference=ref, recorded_by=f"test:{source}",
                         idempotency_key=key or f"{source}:{at.isoformat()}")


def shipment(conn, sid=SID):
    return conn.execute(text("SELECT current_status, actual_departure_ts FROM shipments WHERE shipment_id = :s"),
                        {"s": sid}).one()


def n(conn, table, where="true"):
    return conn.execute(text(f"SELECT count(*) FROM {table} WHERE {where}")).scalar_one()


def test_single_source_accepted(conn, clock):
    r = pickup(conn, clock)
    assert r.outcome == "ACCEPTED" and r.escalation_id is None and not r.replayed
    assert tuple(shipment(conn)) == ("IN_TRANSIT", T0)
    assert conn.execute(text("SELECT source, recorded_by, outcome FROM pickup_events WHERE id = :i"), {"i": r.event_id}).one() \
        == ("DRIVER_CHAT", "test:DRIVER_CHAT", "ACCEPTED")
    assert n(conn, "audit_log", f"action = 'PICKUP_RECORDED' AND shipment_id = '{SID}'") == 1
    assert n(conn, "outbox", f"event_type = 'PICKUP_RECORDED' AND shipment_id = '{SID}'") == 0  # Q12: internal event, not enqueued (see audit_log)


def test_missing_reference_is_accepted_without_comparison(conn, clock):
    assert pickup(conn, clock, ref=None, source="OPS_MANUAL").outcome == "ACCEPTED"


def test_reference_comparison_ignores_case_and_spaces(conn, clock):
    assert pickup(conn, clock, ref=" ord-260804-018 ").outcome == "ACCEPTED"


def test_two_sources_agree_in_transit_once(conn, clock):
    a = pickup(conn, clock, "CARRIER_FEED", T0)
    b = pickup(conn, clock, "DRIVER_CHAT", T0 + timedelta(minutes=12))
    c = pickup(conn, clock, "OPS_MANUAL", T0 - timedelta(minutes=30))  # boundary: exactly the window -> still agrees
    assert [a.outcome, b.outcome, c.outcome] == ["ACCEPTED", "CORROBORATED", "CORROBORATED"]
    assert tuple(shipment(conn)) == ("IN_TRANSIT", T0)  # not overwritten
    assert n(conn, "pickup_events", f"shipment_id = '{SID}' AND outcome = 'ACCEPTED'") == 1
    assert n(conn, "outbox", f"event_type = 'PICKUP_RECORDED' AND shipment_id = '{SID}'") == 0  # Q12: internal event, not enqueued (see audit_log)
    assert n(conn, "escalations", f"shipment_id = '{SID}'") == 0


def test_sources_disagree_escalates_and_overwrites_nothing(conn, clock):
    pickup(conn, clock, "CARRIER_FEED", T0)
    r = pickup(conn, clock, "DRIVER_CHAT", T0 + timedelta(minutes=31))
    assert r.outcome == "CONFLICT" and r.escalation_id
    assert tuple(shipment(conn)) == ("IN_TRANSIT", T0)
    esc = conn.execute(text("SELECT trigger_code, status, handoff FROM escalations WHERE escalation_id = :i"),
                       {"i": r.escalation_id}).mappings().one()
    assert esc["trigger_code"] == "E3" and esc["status"] == "OPEN"
    assert esc["handoff"]["summary_code"] == "PICKUP_SOURCES_DISAGREE" and esc["handoff"]["facts"]["gap_min"] == 31.0
    assert conn.execute(text("SELECT conflict_escalation_id FROM pickup_events WHERE id = :i"), {"i": r.event_id}).scalar_one() == r.escalation_id
    # a second conflicting report from the same source reuses the open escalation
    again = pickup(conn, clock, "DRIVER_CHAT", T0 + timedelta(minutes=50))
    assert again.outcome == "CONFLICT" and again.escalation_id == r.escalation_id


def test_same_source_different_time_is_a_conflict(conn, clock):
    pickup(conn, clock, "DRIVER_CHAT", T0)
    r = pickup(conn, clock, "DRIVER_CHAT", T0 + timedelta(minutes=5))  # inside the window, but same source
    assert r.outcome == "CONFLICT" and r.escalation_id
    assert shipment(conn).actual_departure_ts == T0
    same = pickup(conn, clock, "DRIVER_CHAT", T0, key="another-key")
    assert same.outcome == "CORROBORATED"  # identical report, new key: agrees


def test_order_mismatch(conn, clock):
    r = pickup(conn, clock, ref="ORD-OTHER-999")
    assert r.outcome == "ORDER_MISMATCH" and r.escalation_id
    assert tuple(shipment(conn)) == ("ASSIGNED", None)  # nothing else changes
    esc = conn.execute(text("SELECT trigger_code, handoff FROM escalations WHERE escalation_id = :i"), {"i": r.escalation_id}).mappings().one()
    assert esc["trigger_code"] == "E3" and esc["handoff"]["facts"]["reported_order_reference"] == "ORD-OTHER-999"
    # the correct report afterwards is still accepted
    assert pickup(conn, clock, "OPS_MANUAL").outcome == "ACCEPTED"


def test_idempotency_key_replay(conn, clock):
    first = pickup(conn, clock, key="k1")
    before = (n(conn, "pickup_events"), n(conn, "audit_log"), n(conn, "outbox"))
    replay = pickup(conn, clock, key="k1")
    assert replay.replayed and (replay.event_id, replay.outcome) == (first.event_id, "ACCEPTED")
    assert (n(conn, "pickup_events"), n(conn, "audit_log"), n(conn, "outbox")) == before
    with pytest.raises(ValueError):
        pickup(conn, clock, key="k1", sid="SHP1020")


def test_seeded_in_transit_departure_is_the_reference(conn, clock):
    ts = conn.execute(text("SELECT actual_departure_ts FROM shipments WHERE shipment_id = 'SHP1006'")).scalar_one()
    ok = pickup(conn, clock, "CARRIER_FEED", ts + timedelta(minutes=10), ref=None, sid="SHP1006")
    bad = pickup(conn, clock, "OPS_MANUAL", ts + timedelta(hours=3), ref=None, sid="SHP1006")
    assert (ok.outcome, bad.outcome) == ("CORROBORATED", "CONFLICT")
    assert conn.execute(text("SELECT actual_departure_ts FROM shipments WHERE shipment_id = 'SHP1006'")).scalar_one() == ts


def test_cancelled_shipment_pickup_is_a_conflict(conn, clock):
    r = pickup(conn, clock, sid="SHP1008", ref=None)
    assert r.outcome == "CONFLICT" and r.escalation_id
    assert shipment(conn, "SHP1008").current_status == "CANCELLED"


def test_pickup_recorded_even_when_order_is_invalid_and_raises_e1(conn, clock):
    conn.execute(text("UPDATE vehicles SET active_flag = false WHERE vehicle_id = 'VEH003'"))
    from setuhaul.orders.checks import run_checks
    assert run_checks(conn, clock, SID).result == "INVALID"
    e1_before = n(conn, "escalations", f"shipment_id = '{SID}'")
    r = pickup(conn, clock)
    assert r.outcome == "ACCEPTED" and shipment(conn).current_status == "IN_TRANSIT"
    assert n(conn, "escalations", f"shipment_id = '{SID}'") == e1_before == 1  # E1 already open: reused, not duplicated


def test_carrier_feed_departure_creates_pickup_event_once(conn, clock):
    asg = CarrierAssignment(shipment_id=SID, carrier_id="CAR002", driver_id="DRV003", vehicle_id="VEH003",
                            departed_at=T0, reported_order_reference=REF)
    s = import_carrier(conn, clock, [asg])
    assert s.pickups == 1 and tuple(shipment(conn)) == ("IN_TRANSIT", T0)
    ev = conn.execute(text("SELECT source, outcome FROM pickup_events WHERE shipment_id = :s"), {"s": SID}).all()
    assert ev == [("CARRIER_FEED", "ACCEPTED")]
    before = (n(conn, "pickup_events"), n(conn, "audit_log"), n(conn, "outbox"))
    s2 = import_carrier(conn, clock, [asg])
    assert s2.pickups == 0 and (n(conn, "pickup_events"), n(conn, "audit_log"), n(conn, "outbox")) == before
    # the driver then reports a different time: conflict, carrier value stays
    r = pickup(conn, clock, "DRIVER_CHAT", T0 + timedelta(hours=2))
    assert r.outcome == "CONFLICT" and shipment(conn).actual_departure_ts == T0


def test_unknown_source_and_shipment(conn, clock):
    with pytest.raises(ValueError):
        pickup(conn, clock, source="CARRIER_PIGEON")
    with pytest.raises(LookupError):
        pickup(conn, clock, sid="NOPE")


def test_pickup_rolls_back_with_its_transaction(engine, clock):
    c = engine.connect()
    trans = c.begin()
    try:
        pickup(c, clock, key="rb-1")
    finally:
        trans.rollback()
        c.close()
    with engine.connect() as c2:
        assert tuple(shipment(c2)) == ("ASSIGNED", None)
        assert n(c2, "pickup_events", "idempotency_key = 'rb-1'") == 0
        c2.rollback()


def test_pickup_span_carries_shipment_id(conn, clock):
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from setuhaul.tracing import configure_tracing

    exporter = InMemorySpanExporter()
    configure_tracing(exporter)
    try:
        pickup(conn, clock, ref="WRONG")
        spans = exporter.get_finished_spans()
    finally:
        configure_tracing(None)
    by_name = {s.name: s.attributes["shipment_id"] for s in spans}
    assert by_name["pickups.record"] == SID and by_name["escalation.raise"] == SID


def test_parallel_pickups_exactly_one_accepted(scratch_db):
    url = scratch_db("setuhaul_pickup_race_test")
    clock = FakeClock(datetime(2026, 8, 4, 9, 30, tzinfo=IST))
    reset_db(url, clock=clock)
    engine = create_engine(url, pool_size=10)
    barrier = threading.Barrier(8)
    results, errors = [], []

    def worker(i: int):
        try:
            barrier.wait(timeout=10)
            with engine.begin() as c:
                results.append(record_pickup(
                    c, clock, shipment_id=SID, source=("CARRIER_FEED", "DRIVER_CHAT", "OPS_MANUAL")[i % 3],
                    departure_ts=T0, reported_order_reference=REF, recorded_by=f"w{i}", idempotency_key=f"race-{i}"))
        except Exception as exc:  # pragma: no cover - reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    try:
        assert not errors, errors
        outcomes = sorted(r.outcome for r in results)
        assert outcomes.count("ACCEPTED") == 1 and len(outcomes) == 8
        assert set(outcomes) <= {"ACCEPTED", "CORROBORATED", "CONFLICT"}
        with engine.connect() as c:
            assert n(c, "pickup_events", f"shipment_id = '{SID}' AND outcome = 'ACCEPTED'") == 1
            assert n(c, "outbox", f"event_type = 'PICKUP_RECORDED' AND shipment_id = '{SID}'") == 0  # Q12: internal event, not enqueued (see audit_log)
            assert tuple(shipment(c)) == ("IN_TRANSIT", T0)
    finally:
        engine.dispose()
