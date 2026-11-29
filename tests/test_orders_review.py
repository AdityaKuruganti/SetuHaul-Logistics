"""B2 review fixes: escalation auto-resolve rules, priority after pickup, concurrency, idempotency details."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from setuhaul.cli import reset_db
from setuhaul.clock import FakeClock
from setuhaul.db import is_unique_violation
from setuhaul.orders.checks import run_checks
from setuhaul.orders.importer import CarrierAssignment, CarrierDriver, import_carrier, import_planning
from setuhaul.pickups.service import record_pickup
from tests.test_orders import carrier, codes, current_check, import_all, planning

IST = timezone(timedelta(hours=5, minutes=30))
T0 = datetime(2026, 8, 4, 9, 0, tzinfo=IST)


@pytest.fixture
def clock():
    return FakeClock(datetime(2026, 8, 4, 8, 0, tzinfo=IST))


def order(sid):
    return next(o for o in planning() if o.shipment_id == sid)


def esc(conn, sid):
    return conn.execute(text("SELECT escalation_id, trigger_code, status, assigned_to, dedupe_key, resolution "
                             "FROM escalations WHERE shipment_id = :s ORDER BY opened_at, escalation_id"),
                        {"s": sid}).mappings().all()


# ---------------------------------------------------------------- 1. auto-resolve rules

def test_open_escalation_superseded_by_new_failure_set_is_audited(conn, clock):
    import_planning(conn, clock, planning())
    first = esc(conn, "C-NODRIVER")
    assert [(e["trigger_code"], e["status"]) for e in first] == [("E1", "OPEN")]
    drv = CarrierDriver(driver_id="DRV-T-SUSP", carrier_id="CAR001", driver_name="T", phone="+910000000009",
                        licence_number="LIC-T-9", driver_status="SUSPENDED")
    import_carrier(conn, clock, [CarrierAssignment(shipment_id="C-NODRIVER", carrier_id="CAR001",
                                                   driver_id="DRV-T-SUSP", vehicle_id="VEH001")], drivers=[drv])
    rows = esc(conn, "C-NODRIVER")
    old = next(e for e in rows if e["escalation_id"] == first[0]["escalation_id"])
    new = next(e for e in rows if e["escalation_id"] != old["escalation_id"])
    assert (old["status"], old["resolution"]) == ("RESOLVED", "AUTO_RECHECK") and new["status"] == "OPEN"
    reason = conn.execute(text("SELECT reason FROM audit_log WHERE action = 'ESCALATION_AUTO_RESOLVED' AND entity_id = :i"),
                          {"i": old["escalation_id"]}).scalar_one()
    assert reason == f"SUPERSEDED_BY:{new['escalation_id']}"


@pytest.mark.parametrize("status,assignee", [("IN_PROGRESS", "ops1"), ("IN_PROGRESS", None), ("OPEN", "ops1")])
def test_claimed_escalation_survives_recheck(conn, clock, status, assignee):
    import_planning(conn, clock, planning())
    conn.execute(text("UPDATE escalations SET status = :st, assigned_to = :a WHERE shipment_id = 'C-NODRIVER'"),
                 {"st": status, "a": assignee})
    asg, _, _ = carrier()
    import_carrier(conn, clock, [next(a for a in asg if a.shipment_id == "C-VALID").model_copy(update={"shipment_id": "C-NODRIVER"})])
    assert current_check(conn, "C-NODRIVER")["result"] == "VALID"
    rows = esc(conn, "C-NODRIVER")
    assert [(e["status"], e["assigned_to"]) for e in rows] == [(status, assignee)]
    assert conn.execute(text("SELECT count(*) FROM audit_log WHERE action = 'ESCALATION_AUTO_RESOLVED' "
                             "AND shipment_id = 'C-NODRIVER'")).scalar_one() == 0


def test_non_check_escalations_are_not_touched(conn, clock):
    import_planning(conn, clock, planning())
    from setuhaul.escalations import raise_escalation
    other = raise_escalation(conn, clock, trigger_code="E3", trigger_detail="X", shipment_id="C-NODRIVER",
                             dedupe_key="E3:CHECK:C-NODRIVER:other", handoff={"summary_code": "X"})
    asg, _, _ = carrier()
    import_carrier(conn, clock, [asg[0].model_copy(update={"shipment_id": "C-NODRIVER"})])
    assert next(e for e in esc(conn, "C-NODRIVER") if e["escalation_id"] == other)["status"] == "OPEN"


# ---------------------------------------------------------------- 4. terminal shipments

def test_cancel_resolves_open_check_escalations_and_terminal_raises_none(conn, clock):
    import_planning(conn, clock, planning())
    assert esc(conn, "C-NODRIVER")[0]["status"] == "OPEN"
    s = import_planning(conn, clock, [order("C-NODRIVER").model_copy(update={"cancelled": True})])
    assert s.cancelled == 1
    assert [(e["status"], e["resolution"]) for e in esc(conn, "C-NODRIVER")] == [("RESOLVED", "AUTO_RECHECK")]
    assert conn.execute(text("SELECT count(*) FROM audit_log WHERE action = 'ESCALATION_AUTO_RESOLVED' "
                             "AND shipment_id = 'C-NODRIVER'")).scalar_one() == 1
    # a new order that arrives already cancelled is INVALID (no driver) but raises nothing
    gone = order("C-NODRIVER").model_copy(update={"shipment_id": "C-GONE", "order_reference": "ORD-C-GONE", "cancelled": True})
    import_planning(conn, clock, [gone])
    assert current_check(conn, "C-GONE")["result"] == "INVALID"
    assert esc(conn, "C-GONE") == []


def test_terminal_shipment_failure_raises_no_e1_or_e2(conn, clock):
    conn.execute(text("UPDATE vehicles SET active_flag = false WHERE vehicle_id = 'VEH012'"))
    out = run_checks(conn, clock, "SHP1008")  # CANCELLED seed shipment on VEH012
    assert out.result == "INVALID" and out.changed and out.escalation_id is None
    assert esc(conn, "SHP1008") == []


# ---------------------------------------------------------------- 5. flag-only change, RESOLVED key rename

def test_flag_only_change_does_not_reraise_resolved_escalation(conn, clock):
    o = order("C-NOPRIORITY").model_copy(update={"shipment_id": "C-FLAG", "order_reference": "ORD-C-FLAG"})
    import_planning(conn, clock, [o])
    row = current_check(conn, "C-FLAG")
    assert row["result"] == "INVALID" and row["priority_defaulted"] is True
    conn.execute(text("UPDATE escalations SET status = 'RESOLVED', resolved_at = now(), resolution = 'ops' "
                      "WHERE shipment_id = 'C-FLAG'"))
    before = esc(conn, "C-FLAG")
    import_planning(conn, clock, [o.model_copy(update={"priority_code": "HIGH"})])
    assert current_check(conn, "C-FLAG")["priority_defaulted"] is False
    assert esc(conn, "C-FLAG") == before  # nothing re-raised, nothing reopened


def test_recurring_failure_after_resolution_renames_old_key_and_raises_again(conn, clock):
    import_all(conn, clock)
    asg, _, _ = carrier()
    good, bad = asg[0], asg[0].model_copy(update={"vehicle_id": "VEH003"})  # VEH003: 8500 kg < 10000
    import_carrier(conn, clock, [bad])
    import_carrier(conn, clock, [good])   # VALID: auto-resolves
    import_carrier(conn, clock, [bad])    # same failure set again
    rows = [e for e in esc(conn, "C-VALID") if e["dedupe_key"].startswith("E1:CHECK:C-VALID:TRUCK")
            or "#resolved:" in e["dedupe_key"]]
    assert sorted(e["status"] for e in rows) == ["OPEN", "RESOLVED"]
    assert sum("#resolved:" in e["dedupe_key"] for e in rows) == 1
    assert next(e for e in rows if e["status"] == "OPEN")["dedupe_key"] == "E1:CHECK:C-VALID:TRUCK_MISSING_INACTIVE_OR_UNFIT"


def test_raise_escalation_renames_resolved_key_directly(conn, clock):
    from setuhaul.escalations import raise_escalation
    kw = dict(trigger_code="E1", trigger_detail="X", shipment_id="SHP1001", dedupe_key="E1:DIRECT:1",
              handoff={"summary_code": "X"})
    a = raise_escalation(conn, clock, **kw)
    assert raise_escalation(conn, clock, **kw) == a
    conn.execute(text("UPDATE escalations SET status = 'RESOLVED' WHERE escalation_id = :i"), {"i": a})
    b = raise_escalation(conn, clock, **kw)
    assert b != a
    assert conn.execute(text("SELECT dedupe_key FROM escalations WHERE escalation_id = :i"), {"i": a}).scalar_one() == f"E1:DIRECT:1#resolved:{a}"


# ---------------------------------------------------------------- 2. priority after pickup

def test_priority_from_planning_accepted_after_pickup(conn, clock):
    import_all(conn, clock)
    assert current_check(conn, "C-NOPRIORITY")["priority_defaulted"] is True
    record_pickup(conn, clock, shipment_id="C-NOPRIORITY", source="OPS_MANUAL", departure_ts=T0,
                  reported_order_reference=None, recorded_by="ops", idempotency_key="p1")
    assert conn.execute(text("SELECT current_status FROM shipments WHERE shipment_id = 'C-NOPRIORITY'")).scalar_one() == "IN_TRANSIT"
    rows_before = conn.execute(text("SELECT count(*) FROM order_checks WHERE shipment_id = 'C-NOPRIORITY'")).scalar_one()
    s = import_planning(conn, clock, [order("C-NOPRIORITY").model_copy(update={"priority_code": "CRITICAL"})])
    assert s.rejected == 0 and s.updated == 1
    assert conn.execute(text("SELECT priority_code FROM shipments WHERE shipment_id = 'C-NOPRIORITY'")).scalar_one() == "CRITICAL"
    assert current_check(conn, "C-NOPRIORITY")["priority_defaulted"] is False
    assert conn.execute(text("SELECT count(*) FROM order_checks WHERE shipment_id = 'C-NOPRIORITY'")).scalar_one() == rows_before + 1
    # same row with another locked field changed: priority applies, the locked field is rejected
    s = import_planning(conn, clock, [order("C-NOPRIORITY").model_copy(update={"priority_code": "LOW", "load_weight_kg": 1})])
    assert s.rejected == 1
    assert tuple(conn.execute(text("SELECT priority_code, load_weight_kg FROM shipments WHERE shipment_id = 'C-NOPRIORITY'")).one()) == ("LOW", 5000)
    # cancel after pickup is refused, the priority in the same row still applies
    s = import_planning(conn, clock, [order("C-NOPRIORITY").model_copy(update={"priority_code": "HIGH", "cancelled": True})])
    assert s.rejected == 1 and s.cancelled == 0
    assert tuple(conn.execute(text("SELECT priority_code, current_status FROM shipments WHERE shipment_id = 'C-NOPRIORITY'")).one()) == ("HIGH", "IN_TRANSIT")
    # terminal shipments accept nothing
    conn.execute(text("UPDATE shipments SET current_status = 'COMPLETED' WHERE shipment_id = 'C-NOPRIORITY'"))
    s = import_planning(conn, clock, [order("C-NOPRIORITY").model_copy(update={"priority_code": "LOW"})])
    assert s.rejected == 1
    assert conn.execute(text("SELECT priority_code FROM shipments WHERE shipment_id = 'C-NOPRIORITY'")).scalar_one() == "HIGH"


# ---------------------------------------------------------------- 9. case-only order id, 8. UTC key, 11. nits

def test_case_only_order_reference_difference_is_not_an_update(conn, clock):
    import_all(conn, clock)
    before = conn.execute(text("SELECT order_reference, updated_at FROM shipments WHERE shipment_id = 'C-VALID'")).one()
    s = import_planning(conn, clock, [order("C-VALID").model_copy(update={"order_reference": " ord-c-001 "})])
    assert s.unchanged == 1 and s.rejected == 0
    assert tuple(conn.execute(text("SELECT order_reference, updated_at FROM shipments WHERE shipment_id = 'C-VALID'")).one()) == tuple(before)


def test_carrier_departure_key_is_utc_normalised(conn, clock):
    import_planning(conn, clock, planning())
    base = dict(shipment_id="C-VALID", carrier_id="CAR001", driver_id="DRV001", vehicle_id="VEH001")
    a = import_carrier(conn, clock, [CarrierAssignment(**base, departed_at=T0)])
    b = import_carrier(conn, clock, [CarrierAssignment(**base, departed_at=T0.astimezone(timezone.utc))])
    assert (a.pickups, b.pickups) == (1, 0)
    assert conn.execute(text("SELECT count(*) FROM pickup_events WHERE shipment_id = 'C-VALID'")).scalar_one() == 1


def test_carrier_driver_and_vehicle_rejections_have_distinct_escalations(conn, clock):
    bad = lambda i: CarrierDriver(driver_id=f"DRV-BAD{i}", carrier_id="CAR001", driver_name="x", phone=f"+9100000010{i}",
                                  licence_number=f"LB{i}", driver_status="WEIRD")
    s = import_carrier(conn, clock, [], drivers=[bad(1), bad(2)])
    assert s.rejected == 2
    keys = [r[0] for r in conn.execute(text("SELECT dedupe_key FROM escalations WHERE dedupe_key LIKE 'E1:IMPORT:CARRIER:%'"))]
    assert len(set(keys)) == 2 and all("DRV-BAD" in k for k in keys)


def test_over_long_reported_reference_is_mismatch_and_truncated(conn, clock):
    r = record_pickup(conn, clock, shipment_id="SHP1018", source="DRIVER_CHAT", departure_ts=T0,
                      reported_order_reference="X" * 500, recorded_by="d", idempotency_key="long")
    assert r.outcome == "ORDER_MISMATCH"
    assert conn.execute(text("SELECT length(reported_order_reference) FROM pickup_events WHERE id = :i"), {"i": r.event_id}).scalar_one() == 64


# ---------------------------------------------------------------- 10. pickup E1 + boundary

def test_pickup_of_invalid_order_with_no_open_e1_raises_e1(conn, clock):
    fails = '[{"code": "TRUCK_MISSING_INACTIVE_OR_UNFIT", "detail": ["INACTIVE"]}]'
    conn.execute(text("UPDATE order_checks SET is_current = false WHERE shipment_id = 'SHP1018'"))
    conn.execute(text("INSERT INTO order_checks (shipment_id, checked_at, result, failures, is_current) "
                      "VALUES ('SHP1018', now(), 'INVALID', CAST(:f AS jsonb), true)"), {"f": fails})
    assert esc(conn, "SHP1018") == []
    r = record_pickup(conn, clock, shipment_id="SHP1018", source="OPS_MANUAL", departure_ts=T0,
                      reported_order_reference=None, recorded_by="ops", idempotency_key="inv")
    assert r.outcome == "ACCEPTED"
    rows = esc(conn, "SHP1018")
    assert [(e["trigger_code"], e["status"], e["dedupe_key"]) for e in rows] == [
        ("E1", "OPEN", "E1:CHECK:SHP1018:TRUCK_MISSING_INACTIVE_OR_UNFIT")]


def test_pickup_window_boundary_is_inclusive(conn, clock):
    kw = dict(shipment_id="SHP1018", reported_order_reference=None)
    a = record_pickup(conn, clock, source="CARRIER_FEED", departure_ts=T0, recorded_by="c", idempotency_key="b1", **kw)
    b = record_pickup(conn, clock, source="DRIVER_CHAT", departure_ts=T0 + timedelta(minutes=30), recorded_by="d", idempotency_key="b2", **kw)
    c = record_pickup(conn, clock, source="OPS_MANUAL", departure_ts=T0 + timedelta(minutes=30, seconds=1), recorded_by="o", idempotency_key="b3", **kw)
    assert [a.outcome, b.outcome, c.outcome] == ["ACCEPTED", "CORROBORATED", "CONFLICT"]


# ---------------------------------------------------------------- 7. unique index

def test_normalised_order_reference_unique_index(conn, clock):
    import_planning(conn, clock, [order("C-VALID")])
    with pytest.raises(IntegrityError) as exc:
        with conn.begin_nested():
            conn.execute(text("UPDATE shipments SET order_reference = 'ORD-C-001 ' WHERE shipment_id = 'SHP1001'"))
    assert is_unique_violation(exc.value)


# ---------------------------------------------------------------- 3 + 7. concurrency (committed data: scratch DB)

def test_parallel_imports_same_order_and_case_variant_duplicates(scratch_db):
    url = scratch_db("setuhaul_import_race_test")
    clock = FakeClock(datetime(2026, 8, 4, 9, 30, tzinfo=IST))
    reset_db(url, clock=clock)
    engine = create_engine(url, pool_size=10)
    same = order("C-VALID")
    a = order("C-LOADMISSING").model_copy(update={"shipment_id": "D-A", "order_reference": "ORD-DUP-1"})
    b = a.model_copy(update={"shipment_id": "D-B", "order_reference": "ord-dup-1"})
    errors, results = [], []

    def run(orders, barrier):
        try:
            barrier.wait(timeout=10)
            with engine.begin() as c:
                results.append(import_planning(c, clock, orders))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    try:
        barrier = threading.Barrier(5)
        threads = [threading.Thread(target=run, args=([same], barrier)) for _ in range(3)]
        threads += [threading.Thread(target=run, args=([a], barrier)), threading.Thread(target=run, args=([b], barrier))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not errors, errors
        with engine.connect() as c:
            count = lambda sql: c.execute(text(sql)).scalar_one()
            assert count("SELECT count(*) FROM shipments WHERE shipment_id = 'C-VALID'") == 1
            assert count("SELECT count(*) FROM order_import_rejections WHERE shipment_id = 'C-VALID'") == 0
            assert count("SELECT count(*) FROM escalations WHERE dedupe_key LIKE 'E1:IMPORT:%C-VALID%'") == 0
            assert count("SELECT count(*) FROM audit_log WHERE action = 'ORDER_CREATED' AND shipment_id = 'C-VALID'") == 1
            assert count("SELECT count(*) FROM shipments WHERE shipment_id IN ('D-A','D-B')") == 1
            rej = c.execute(text("SELECT shipment_id, reason FROM order_import_rejections")).all()
            assert len(rej) == 1 and rej[0][1] == "ORDER_ID_DUPLICATE" and rej[0][0] in ("D-A", "D-B")
        assert sum(r.created for r in results) == 2
    finally:
        engine.dispose()
