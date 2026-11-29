"""B2: order import + order checks (real PostgreSQL, FakeClock)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text

from setuhaul.clock import FakeClock
from setuhaul.orders.checks import OrderFacts, evaluate_order, run_checks
from setuhaul.orders.importer import (
    PlanningOrder, import_carrier, import_planning, load_feed_file, parse_carrier, parse_planning,
)

IST = timezone(timedelta(hours=5, minutes=30))
FEEDS = Path(__file__).parent / "fixtures" / "feeds"
GOOD = dict(
    order_reference="ORD-X", destination_exists=True, destination_active=True, load_weight_kg=10000,
    required_dock_type="STANDARD", temperature_control_required=False, expected_unload_min=60,
    driver_id="D", driver_exists=True, driver_status="ACTIVE", vehicle_id="V", vehicle_exists=True,
    vehicle_active=True, vehicle_capacity_kg=12000, vehicle_refrigeration_capable=False,
)


@pytest.fixture
def clock():
    return FakeClock(datetime(2026, 8, 4, 8, 0, tzinfo=IST))


def facts(**over) -> OrderFacts:
    return OrderFacts(**{**GOOD, **over})


# ------------------------------------------------------------------ pure checks (pass + fail each)

@pytest.mark.parametrize("over,code,detail", [
    ({"order_reference": None}, "ORDER_ID_MISSING", []),
    ({"order_reference": "  "}, "ORDER_ID_MISSING", []),
    ({"duplicate_order_reference": True}, "ORDER_ID_DUPLICATE", []),
    ({"destination_exists": False}, "DESTINATION_UNKNOWN_OR_INACTIVE", ["UNKNOWN"]),
    ({"destination_active": False}, "DESTINATION_UNKNOWN_OR_INACTIVE", ["INACTIVE"]),
    ({"load_weight_kg": None}, "LOAD_DETAILS_MISSING", ["load_weight_kg"]),
    ({"required_dock_type": None, "expected_unload_min": None}, "LOAD_DETAILS_MISSING",
     ["required_dock_type", "expected_unload_min"]),
    ({"temperature_control_required": None}, "LOAD_DETAILS_MISSING", ["temperature_control_required"]),
    ({"driver_id": None, "driver_exists": False, "driver_status": None}, "DRIVER_MISSING_OR_INACTIVE", ["NOT_ASSIGNED"]),
    ({"driver_status": "OFF_DUTY"}, "DRIVER_MISSING_OR_INACTIVE", ["STATUS_OFF_DUTY"]),
    ({"driver_exists": False}, "DRIVER_MISSING_OR_INACTIVE", ["UNKNOWN"]),
    ({"vehicle_id": None, "vehicle_exists": False}, "TRUCK_MISSING_INACTIVE_OR_UNFIT", ["NOT_ASSIGNED"]),
    ({"vehicle_active": False}, "TRUCK_MISSING_INACTIVE_OR_UNFIT", ["INACTIVE"]),
    ({"vehicle_capacity_kg": 9999}, "TRUCK_MISSING_INACTIVE_OR_UNFIT", ["CAPACITY_BELOW_LOAD"]),
    ({"temperature_control_required": True}, "TRUCK_MISSING_INACTIVE_OR_UNFIT", ["NOT_REFRIGERATED"]),
])
def test_each_hard_check_fails(over, code, detail):
    assert evaluate_order(facts()).result == "VALID"
    result = evaluate_order(facts(**over))
    assert result.result == "INVALID"
    assert {"code": code, "detail": detail} in result.failures


def test_truck_fit_edges_pass():
    assert evaluate_order(facts(vehicle_capacity_kg=10000)).result == "VALID"  # capacity == load
    assert evaluate_order(facts(temperature_control_required=True, vehicle_refrigeration_capable=True)).result == "VALID"


# ------------------------------------------------------------------ helpers

def planning(name="planning_checks.json"):
    return parse_planning(load_feed_file(FEEDS / name))


def carrier(name="carrier_checks.json"):
    return parse_carrier(load_feed_file(FEEDS / name))


def import_all(conn, clock):
    p = import_planning(conn, clock, planning())
    asg, drv, veh = carrier()
    c = import_carrier(conn, clock, asg, drivers=drv, vehicles=veh)
    return p, c


def current_check(conn, sid):
    return conn.execute(
        text("SELECT result, failures, priority_defaulted FROM order_checks WHERE shipment_id = :s AND is_current"),
        {"s": sid}).mappings().one()


def codes(row):
    return sorted(f["code"] for f in row["failures"])


def counts(conn):
    tables = ["shipments", "order_checks", "audit_log", "outbox", "escalations", "order_import_rejections",
              "pickup_events", "customer_accounts", "drivers", "vehicles"]
    return {t: conn.execute(text(f"SELECT count(*) FROM {t}")).scalar_one() for t in tables}


# ------------------------------------------------------------------ fixture feed -> order_checks

EXPECTED = {
    "C-VALID": ("VALID", []),
    "C-LOADMISSING": ("INVALID", ["LOAD_DETAILS_MISSING"]),
    "C-REEFER": ("INVALID", ["TRUCK_MISSING_INACTIVE_OR_UNFIT"]),
    "C-TOOHEAVY": ("INVALID", ["TRUCK_MISSING_INACTIVE_OR_UNFIT"]),
    "C-NODRIVER": ("INVALID", ["DRIVER_MISSING_OR_INACTIVE", "TRUCK_MISSING_INACTIVE_OR_UNFIT"]),
    "C-BADDRIVER": ("INVALID", ["DRIVER_MISSING_OR_INACTIVE"]),
    "C-BADTRUCK": ("INVALID", ["TRUCK_MISSING_INACTIVE_OR_UNFIT"]),
    "C-NOPRIORITY": ("VALID", []),
    "C-INACTIVEDEST": ("INVALID", ["DESTINATION_UNKNOWN_OR_INACTIVE"]),
}


def test_fixture_feeds_produce_expected_checks(conn, clock):
    conn.execute(text("UPDATE facilities SET active_flag = false WHERE facility_id = 'FAC-GGN-01'"))
    p, c = import_all(conn, clock)
    assert p.created == 9 and p.rejected == 0 and c.rejected == 0
    for sid, (result, expected_codes) in EXPECTED.items():
        row = current_check(conn, sid)
        assert (row["result"], codes(row)) == (result, expected_codes), sid
    # which fields are missing / which reason
    assert current_check(conn, "C-LOADMISSING")["failures"][0]["detail"] == ["load_weight_kg"]
    assert current_check(conn, "C-REEFER")["failures"][0]["detail"] == ["NOT_REFRIGERATED"]
    assert current_check(conn, "C-TOOHEAVY")["failures"][0]["detail"] == ["CAPACITY_BELOW_LOAD"]
    assert current_check(conn, "C-BADTRUCK")["failures"][0]["detail"] == ["INACTIVE"]
    assert current_check(conn, "C-BADDRIVER")["failures"][0]["detail"] == ["STATUS_SUSPENDED"]
    # statuses
    status = dict(conn.execute(text("SELECT shipment_id, current_status FROM shipments WHERE shipment_id LIKE 'C-%'")).all())
    assert status["C-VALID"] == "ASSIGNED" and status["C-NODRIVER"] == "PLANNED"
    # every INVALID order has an open E1; orders that became VALID had theirs auto-resolved by the re-check
    open_e1 = {r[0] for r in conn.execute(text(
        "SELECT shipment_id FROM escalations WHERE trigger_code = 'E1' AND status = 'OPEN' AND shipment_id LIKE 'C-%'"))}
    assert open_e1 == {s for s, (r, _) in EXPECTED.items() if r == "INVALID"}
    resolved = {r[0] for r in conn.execute(text(
        "SELECT shipment_id FROM escalations WHERE status = 'RESOLVED' AND resolution = 'AUTO_RECHECK'"))}
    assert {"C-VALID", "C-NOPRIORITY"} <= resolved  # others too: their failure set changed after assignment
    # each shipment has exactly one current check row
    assert conn.execute(text("SELECT count(*) FROM (SELECT shipment_id FROM order_checks WHERE is_current "
                             "GROUP BY 1 HAVING count(*) > 1) x")).scalar_one() == 0


def test_priority_defaulted_set_cleared_and_kept(conn, clock):
    import_all(conn, clock)
    row = current_check(conn, "C-NOPRIORITY")
    assert row["result"] == "VALID" and row["priority_defaulted"] is True
    assert conn.execute(text("SELECT priority_code FROM shipments WHERE shipment_id = 'C-NOPRIORITY'")).scalar_one() == "NORMAL"
    alerts = conn.execute(text("SELECT count(*) FROM outbox WHERE event_type = 'PRIORITY_DEFAULTED' AND shipment_id = 'C-NOPRIORITY'")).scalar_one()
    assert alerts == 0  # Q12: PRIORITY_DEFAULTED is not a sent notification; the order check row holds the flag
    assert current_check(conn, "C-VALID")["priority_defaulted"] is False

    # planning re-sends with a real value: flag cleared (new check row, old row kept as history)
    order = next(o for o in planning() if o.shipment_id == "C-NOPRIORITY").model_copy(update={"priority_code": "CRITICAL"})
    clock.advance(minutes=5)
    s = import_planning(conn, clock, [order])
    assert s.updated == 1
    assert current_check(conn, "C-NOPRIORITY")["priority_defaulted"] is False
    assert conn.execute(text("SELECT priority_code FROM shipments WHERE shipment_id = 'C-NOPRIORITY'")).scalar_one() == "CRITICAL"
    assert conn.execute(text("SELECT count(*) FROM order_checks WHERE shipment_id = 'C-NOPRIORITY'")).scalar_one() == 3

    # a later feed that omits priority keeps the last real value and leaves the flag off
    s = import_planning(conn, clock, [order.model_copy(update={"priority_code": None})])
    assert s.unchanged == 1
    assert conn.execute(text("SELECT priority_code FROM shipments WHERE shipment_id = 'C-NOPRIORITY'")).scalar_one() == "CRITICAL"
    assert current_check(conn, "C-NOPRIORITY")["priority_defaulted"] is False

    # a still-defaulted order stays defaulted on re-import without a value (no new row)
    before = conn.execute(text("SELECT count(*) FROM order_checks")).scalar_one()
    import_planning(conn, clock, [next(o for o in planning() if o.shipment_id == "C-VALID").model_copy(update={"priority_code": None})])
    assert conn.execute(text("SELECT count(*) FROM order_checks")).scalar_one() == before


# ------------------------------------------------------------------ idempotency

def test_reimport_is_idempotent(conn, clock):
    conn.execute(text("UPDATE facilities SET active_flag = false WHERE facility_id = 'FAC-GGN-01'"))
    import_all(conn, clock)
    import_planning(conn, clock, planning("planning_rejects.json"))
    before = counts(conn)
    stamps = conn.execute(text("SELECT shipment_id, updated_at FROM shipments ORDER BY 1")).all()
    clock.advance(hours=2)
    p, c = import_all(conn, clock)
    r = import_planning(conn, clock, planning("planning_rejects.json"))
    assert counts(conn) == before
    assert conn.execute(text("SELECT shipment_id, updated_at FROM shipments ORDER BY 1")).all() == stamps
    assert p.created == p.updated == c.updated == r.created == r.updated == 0
    assert p.unchanged == 9 and c.unchanged == 8


# ------------------------------------------------------------------ rejections

def test_missing_duplicate_unknown_destination_and_bad_value_are_rejected(conn, clock):
    before = counts(conn)
    s = import_planning(conn, clock, planning("planning_rejects.json"))
    assert s.created == 2 and s.rejected == 4  # R-OK, R-OK2 written; the rest not, and they do not block R-OK2
    rows = {r["shipment_id"]: r for r in conn.execute(text(
        "SELECT shipment_id, reason, payload FROM order_import_rejections")).mappings()}
    assert {k: v["reason"] for k, v in rows.items()} == {
        "R-NOREF": "ORDER_ID_MISSING", "R-DUP": "ORDER_ID_DUPLICATE", "R-NODEST": "DESTINATION_UNKNOWN",
        "R-BADPRIORITY": "FIELD_VALUE_REJECTED"}
    assert rows["R-DUP"]["payload"]["owned_by"] == "R-OK"
    assert rows["R-BADPRIORITY"]["payload"]["constraint"]
    assert conn.execute(text("SELECT count(*) FROM shipments WHERE shipment_id IN ('R-NOREF','R-DUP','R-NODEST','R-BADPRIORITY')")).scalar_one() == 0
    esc = conn.execute(text("SELECT dedupe_key, shipment_id, trigger_code, handoff FROM escalations "
                            "WHERE dedupe_key LIKE 'E1:IMPORT:%' ORDER BY dedupe_key")).mappings().all()
    assert len(esc) == 4 and all(e["trigger_code"] == "E1" for e in esc)
    assert all(e["shipment_id"] is None for e in esc)  # nothing to point the FK at
    assert esc[0]["handoff"]["facts"]["feed"] == "PLANNING"
    assert counts(conn)["shipments"] == before["shipments"] + 2


def test_order_reference_of_existing_shipment_cannot_be_stolen(conn, clock):
    import_all(conn, clock)
    stolen = next(o for o in planning() if o.shipment_id == "C-REEFER").model_copy(update={"order_reference": "ORD-C-001"})
    s = import_planning(conn, clock, [stolen])
    assert s.rejected == 1
    assert conn.execute(text("SELECT order_reference FROM shipments WHERE shipment_id = 'C-REEFER'")).scalar_one() == "ORD-C-003"


def test_carrier_rejections(conn, clock):
    import_planning(conn, clock, planning())
    asg, _, _ = carrier()
    bad = [
        asg[0].model_copy(update={"shipment_id": "NO-SUCH"}),
        asg[0].model_copy(update={"driver_id": "NO-DRIVER"}),
    ]
    s = import_carrier(conn, clock, bad)
    assert s.rejected == 2
    reasons = sorted(r[0] for r in conn.execute(text("SELECT reason FROM order_import_rejections WHERE feed = 'CARRIER'")))
    assert reasons == ["ASSIGNMENT_REFERENCE_UNKNOWN", "SHIPMENT_UNKNOWN"]


# ------------------------------------------------------------------ re-check on driver / truck change

def test_truck_change_makes_order_invalid_and_raises_e1(conn, clock):
    import_all(conn, clock)
    assert current_check(conn, "C-VALID")["result"] == "VALID"
    asg, _, _ = carrier()
    small = asg[0].model_copy(update={"vehicle_id": "VEH003"})  # 8500 kg < 10000 kg
    clock.advance(minutes=10)
    s = import_carrier(conn, clock, [small])
    assert s.updated == 1
    row = current_check(conn, "C-VALID")
    assert row["result"] == "INVALID" and codes(row) == ["TRUCK_MISSING_INACTIVE_OR_UNFIT"]
    esc = conn.execute(text("SELECT trigger_code, status FROM escalations WHERE shipment_id = 'C-VALID' "
                            "ORDER BY opened_at, escalation_id")).all()
    assert sorted(esc) == [("E1", "OPEN"), ("E1", "RESOLVED")]  # first E1 (no driver yet) auto-resolved earlier
    # changing back to a fit truck makes it VALID again with a new current row
    import_carrier(conn, clock, [asg[0]])
    assert current_check(conn, "C-VALID")["result"] == "VALID"
    assert conn.execute(text("SELECT count(*) FROM order_checks WHERE shipment_id = 'C-VALID'")).scalar_one() == 4


def test_truck_change_on_booked_shipment_raises_e2_and_leaves_booking(conn, clock):
    # SHP1020: ASSIGNED, CONFIRMED appointment, DRV004 + VEH004 (15000 kg), load 12500 kg
    assert current_check(conn, "SHP1020")["result"] == "VALID"
    appt_before = conn.execute(text("SELECT appointment_id, appointment_status, updated_at FROM appointments WHERE shipment_id = 'SHP1020'")).all()
    claim_before = conn.execute(text("SELECT claim_id, status FROM capacity_claims WHERE shipment_id = 'SHP1020'")).all()
    from setuhaul.orders.importer import CarrierAssignment
    s = import_carrier(conn, clock, [CarrierAssignment(shipment_id="SHP1020", carrier_id="CAR002", driver_id="DRV004", vehicle_id="VEH003")])
    assert s.updated == 1
    row = current_check(conn, "SHP1020")
    assert row["result"] == "INVALID"
    esc = conn.execute(text("SELECT trigger_code, handoff FROM escalations WHERE shipment_id = 'SHP1020'")).mappings().all()
    assert [e["trigger_code"] for e in esc] == ["E2"]
    assert esc[0]["handoff"]["facts"]["appointment_id"] == appt_before[0][0]
    assert conn.execute(text("SELECT appointment_id, appointment_status, updated_at FROM appointments WHERE shipment_id = 'SHP1020'")).all() == appt_before
    assert conn.execute(text("SELECT claim_id, status FROM capacity_claims WHERE shipment_id = 'SHP1020'")).all() == claim_before


def test_driver_status_change_rechecks_open_orders(conn, clock):
    import_all(conn, clock)
    asg, drv, _ = carrier()
    suspended = drv[0].model_copy(update={"driver_status": "ACTIVE"})
    s = import_carrier(conn, clock, [], drivers=[suspended])
    assert s.rechecked >= 1
    assert current_check(conn, "C-BADDRIVER")["result"] == "VALID"
    # driver goes OFF_DUTY: the order using him turns INVALID
    import_carrier(conn, clock, [], drivers=[suspended.model_copy(update={"driver_status": "OFF_DUTY"})])
    row = current_check(conn, "C-BADDRIVER")
    assert row["result"] == "INVALID" and row["failures"][0]["detail"] == ["STATUS_OFF_DUTY"]


# ------------------------------------------------------------------ status rules, cancel, audit/outbox

def test_cancel_and_status_never_goes_backwards(conn, clock):
    import_all(conn, clock)
    order = next(o for o in planning() if o.shipment_id == "C-VALID")
    s = import_planning(conn, clock, [order.model_copy(update={"cancelled": True})])
    assert s.cancelled == 1
    assert conn.execute(text("SELECT current_status FROM shipments WHERE shipment_id = 'C-VALID'")).scalar_one() == "CANCELLED"
    assert conn.execute(text("SELECT count(*) FROM outbox WHERE event_type = 'ORDER_CANCELLED' AND shipment_id = 'C-VALID'")).scalar_one() == 1
    assert conn.execute(text("SELECT count(*) FROM audit_log WHERE action = 'ORDER_CANCELLED' AND shipment_id = 'C-VALID'")).scalar_one() == 1
    # the same data re-sent (not cancelled) does not resurrect it
    s = import_planning(conn, clock, [order])
    assert s.unchanged == 1 and s.rejected == 0
    assert conn.execute(text("SELECT current_status FROM shipments WHERE shipment_id = 'C-VALID'")).scalar_one() == "CANCELLED"


def test_in_transit_shipments_are_not_touched_by_import(conn, clock):
    row = conn.execute(text("SELECT * FROM shipments WHERE shipment_id = 'SHP1006'")).mappings().one()
    base = PlanningOrder(
        shipment_id="SHP1006", order_reference=row["order_reference"], origin_name=row["origin_name"],
        origin_city=row["origin_city"], destination_facility_id=row["destination_facility_id"],
        customer_name=row["customer_name"], product_category=row["product_category"],
        load_weight_kg=row["load_weight_kg"], pallet_count=row["pallet_count"],
        required_dock_type=row["required_dock_type"], temperature_control_required=row["temperature_control_required"],
        priority_code=row["priority_code"], planned_departure_ts=row["planned_departure_ts"],
        original_eta_ts=row["original_eta_ts"], expected_unload_min=row["expected_unload_min"])
    before = counts(conn)
    assert import_planning(conn, clock, [base]).unchanged == 1  # identical -> no-op
    assert counts(conn) == before
    s = import_planning(conn, clock, [base.model_copy(update={"load_weight_kg": 1}), base.model_copy(update={"cancelled": True})])
    assert s.rejected == 2
    after = conn.execute(text("SELECT current_status, load_weight_kg FROM shipments WHERE shipment_id = 'SHP1006'")).one()
    assert tuple(after) == ("IN_TRANSIT", row["load_weight_kg"])
    reasons = {r[0] for r in conn.execute(text("SELECT reason FROM order_import_rejections WHERE shipment_id = 'SHP1006'"))}
    assert reasons == {"SHIPMENT_NOT_EDITABLE"}


def test_audit_outbox_and_customer_account(conn, clock):
    import_planning(conn, clock, planning())
    actions = {r[0] for r in conn.execute(text("SELECT DISTINCT action FROM audit_log WHERE shipment_id = 'C-VALID'"))}
    assert {"ORDER_CREATED", "ORDER_CHECKED"} <= actions
    events = {r[0] for r in conn.execute(text("SELECT DISTINCT event_type FROM outbox WHERE shipment_id = 'C-VALID'"))}
    assert events == set()  # Q12: none of these is a sent notification, so nothing is enqueued
    names = {r[0] for r in conn.execute(text("SELECT customer_name FROM customer_accounts"))}
    assert {"Test Customer A", "Test Customer B"} <= names
    order = next(o for o in planning() if o.shipment_id == "C-VALID").model_copy(update={"pallet_count": 25})
    import_planning(conn, clock, [order])
    assert conn.execute(text("SELECT count(*) FROM audit_log WHERE action = 'ORDER_UPDATED' AND shipment_id = 'C-VALID'")).scalar_one() == 1
    assert conn.execute(text("SELECT count(*) FROM outbox WHERE event_type = 'ORDER_UPDATED' AND shipment_id = 'C-VALID'")).scalar_one() == 0  # Q12: internal event, not enqueued (see audit_log)


def test_audit_and_outbox_roll_back_with_the_transaction(engine, clock):
    def totals(c):
        return tuple(c.execute(text(f"SELECT count(*) FROM {t}")).scalar_one()
                     for t in ("shipments", "audit_log", "outbox", "order_checks", "escalations"))

    with engine.connect() as c:
        before = totals(c)
        c.rollback()
    c = engine.connect()
    trans = c.begin()
    try:
        import_planning(c, clock, planning())
        assert totals(c) != before
    finally:
        trans.rollback()
        c.close()
    with engine.connect() as c:
        assert totals(c) == before


def test_spans_carry_shipment_id(conn, clock):
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from setuhaul.tracing import configure_tracing

    exporter = InMemorySpanExporter()
    configure_tracing(exporter)
    try:
        import_planning(conn, clock, planning()[:1])
        spans = exporter.get_finished_spans()
    finally:
        configure_tracing(None)
    by_name = {s.name: s.attributes["shipment_id"] for s in spans}
    assert by_name["orders.import_planning"] == "C-VALID"
    assert by_name["orders.run_checks"] == "C-VALID"  # inherited from the parent span


# ------------------------------------------------------------------ seed + schema

def test_every_seeded_shipment_has_a_current_valid_check(conn):
    total = conn.execute(text("SELECT count(*) FROM shipments")).scalar_one()
    rows = conn.execute(text("SELECT result, priority_defaulted, count(*) FROM order_checks WHERE is_current "
                             "AND shipment_id LIKE 'SHP%' GROUP BY 1, 2")).all()
    assert rows == [("VALID", False, 21)] and total >= 21
    assert conn.execute(text("SELECT count(*) FROM shipments s WHERE shipment_id LIKE 'SHP%' AND NOT EXISTS "
                             "(SELECT 1 FROM order_checks c WHERE c.shipment_id = s.shipment_id AND c.is_current)")).scalar_one() == 0


def test_run_checks_is_stable_on_seed(conn, clock):
    before = counts(conn)
    assert run_checks(conn, clock, "SHP1001").changed is False
    assert counts(conn) == before


def test_migration_0003_made_columns_nullable(conn):
    rows = dict(conn.execute(text(
        "SELECT column_name, is_nullable FROM information_schema.columns WHERE table_name = 'shipments' "
        "AND column_name IN ('carrier_id','driver_id','vehicle_id','load_weight_kg','required_dock_type',"
        "'temperature_control_required','expected_unload_min','priority_code')")).all())
    assert all(v == "YES" for k, v in rows.items() if k != "priority_code") and rows["priority_code"] == "NO"
    assert conn.execute(text("SELECT column_default FROM information_schema.columns WHERE table_name = 'shipments' "
                             "AND column_name = 'required_dock_type'")).scalar_one() is None
