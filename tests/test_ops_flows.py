"""B7a flows: the routing test (E1-E11 land in the escalation queue with their hand-off record, booking requests land
in the approval queue and never in escalations), the ops-only MVP end to end over HTTP, and request tracing.
Real PostgreSQL, FakeClock."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import DRIVER, Actor
from setuhaul.escalations import raise_escalation
from setuhaul.orders.checks import run_checks
from setuhaul.sweeper import run_once
from setuhaul.tracing import configure_tracing
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import NOW, ist, key

OPS_ACTOR = Actor("OPS", "ops-fixture")


def at(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def driver_actor(world, sid):
    return Actor(DRIVER, world.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"])


def requested(world, clock, settings, sid, hour=9):
    a = driver_actor(world, sid)
    h = cap.hold_window(world.engine, clock, settings, actor=a, idempotency_key=key("h"), shipment_id=sid,
                        **world.window_kwargs(hour))
    assert h.outcome == "HELD", h
    r = cap.request_booking(world.engine, clock, settings, actor=a, idempotency_key=key("r"), claim_id=h.claim_id)
    assert r.outcome == "REQUESTED", r
    return r.claim_id


def booked(world, clock, settings, sid, hour=9, dock=0):
    r = cap.book_initial(world.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("b"), shipment_id=sid,
                         start_slot_id=world.slot(dock, hour))
    assert r.outcome == "CONFIRMED", r
    return r.claim_id


# ------------------------------------------------------------------------------------------------ routing test

def test_every_trigger_lands_in_the_escalation_queue_and_requests_in_the_approval_queue(
        make_world, make_api, clock, settings, ops_engine):
    w, other = make_world(docks=2, hours=range(7, 19)), make_world(docks=1)
    ops, staff = make_api("OPS"), make_api("STAFF", w.facility_id)
    n = w.n
    s = iter(w.shipments(10))
    produced: dict[str, str | None] = {}  # trigger -> shipment id (None = no shipment)

    # E1 - invalid order, through the real producer (planning import with no load details)
    order = {"shipment_id": f"RT-{n}-E1", "order_reference": f"RT-REF-{n}", "origin_name": "O", "origin_city": "Delhi",
             "destination_facility_id": w.facility_id, "customer_name": "Cust", "product_category": "GENERAL",
             "planned_departure_ts": "2026-08-10T01:00:00+05:30", "original_eta_ts": "2026-08-10T05:00:00+05:30"}
    assert ops.post("/api/ops/imports/planning", {"orders": [order]}).json()["created"] == 1
    produced["E1"] = order["shipment_id"]

    # E2 - the truck of a BOOKED load turns out unfit (order check re-run)
    e2 = next(s)
    booked(w, clock, settings, e2, hour=8)
    with w.engine.begin() as c:
        c.execute(text("UPDATE vehicles SET active_flag = false WHERE vehicle_id = (SELECT vehicle_id FROM shipments "
                       "WHERE shipment_id = :s)"), {"s": e2})
        run_checks(c, clock, e2)
    produced["E2"] = e2

    # E3 - pickup: driver / carrier reports an order id that is not the assigned one
    e3 = next(s)
    with w.engine.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'ASSIGNED', actual_departure_ts = NULL "
                       "WHERE shipment_id = :s"), {"s": e3})
    r = ops.post("/api/ops/pickups", {"shipment_id": e3, "departure_ts": (NOW - timedelta(hours=1)).isoformat(),
                                      "reported_order_reference": "SOME-OTHER-ORDER"})
    assert r.json()["detail"]["pickup_outcome"] == "ORDER_MISMATCH"
    produced["E3"] = e3

    # E4 / E5 / E6 / E10 - producers are the chatbot (B8): raised directly through the shared helper
    for code in ("E4", "E5", "E6", "E10"):
        sid = next(s)
        with w.engine.begin() as c:
            raise_escalation(c, clock, trigger_code=code, trigger_detail="FROM_CHATBOT", shipment_id=sid,
                             dedupe_key=f"RT:{code}:{sid}",
                             handoff={"summary_code": f"{code}_CASE", "facts": {"note_code": "X"},
                                      "options_tried": []})
        produced[code] = sid

    # E7 - planning moved the destination under a pending request: confirming is refused and escalated
    e7 = next(s)
    claim7 = requested(w, clock, settings, e7, hour=9)
    with w.engine.begin() as c:
        c.execute(text("UPDATE shipments SET destination_facility_id = :f WHERE shipment_id = :s"),
                  {"f": other.facility_id, "s": e7})
    r = ops.post(f"/api/ops/bookings/{claim7}/confirm", {})
    assert r.status_code == 409 and r.json()["outcome"] == "FACILITY_MISMATCH"
    produced["E7"] = e7

    # E8 - request pending over 30 minutes (the sweeper)
    e8 = next(s)
    claim8 = requested(w, clock, settings, e8, hour=10)
    clock.advance(minutes=settings.request_overdue_min + 1)
    run_once(w.engine, clock, settings, jobs=("overdue_request",))
    produced["E8"] = e8
    assert w.claim(claim8)["status"] == "REQUESTED"  # the sweeper never cancels

    # E9 - driver cancels a booking that has already started (cancel leaves no slot)
    e9 = next(s)
    claim9 = booked(w, clock, settings, e9, hour=11)
    clock.set(ist(11, 10))
    res = cap.prepare_cancel(w.engine, clock, settings, actor=driver_actor(w, e9), idempotency_key=key("pc"),
                             claim_id=claim9)
    assert res.outcome == "ESCALATE", res
    produced["E9"] = e9

    # E11 - unexpected truck at the gate (facility staff)
    e11 = next(s)
    r = staff.post("/api/ops/facility/steps", {"shipment_id": e11, "step": "GATE_IN"})
    assert r.json()["outcome"] == "UNEXPECTED_TRUCK"
    produced["E11"] = e11

    # a booking request and a valid-but-unbooked order are approval-queue items
    assert len(produced) == 11 and set(produced) == {f"E{i}" for i in range(1, 12)}
    queue = ops.get("/api/ops/escalations").json()
    for code, sid in produced.items():
        found = [e for e in queue if e["trigger_code"] == code and e["shipment_id"] == sid]
        assert found, f"{code} for {sid} is not in the escalation queue"
        e = found[0]
        assert e["status"] == "OPEN" and e["handoff"]["trigger_code"] == code
        assert e["handoff"]["summary_code"] and "facts" in e["handoff"] and e["handoff"]["created_at"]
        assert e["age_min"] is not None
    # each trigger code also filters on its own
    assert {e["trigger_code"] for e in ops.get("/api/ops/escalations", trigger_code="E11").json()} == {"E11"}

    approval = ops.get("/api/ops/approval-queue").json()
    pending_requests = {r["shipment_id"] for r in approval["requests"]}
    assert {e8, e7} <= pending_requests  # booking requests (E7 and E8 cases are still requests)
    # ... and a driver booking request by itself raises no escalation
    plain = next(iter(w.shipments(1)))
    plain_claim = requested(w, clock, settings, plain, hour=12)
    approval = ops.get("/api/ops/approval-queue").json()
    assert plain in {r["shipment_id"] for r in approval["requests"]}
    assert plain not in {e["shipment_id"] for e in ops.get("/api/ops/escalations").json()}
    assert w.count("escalations", "shipment_id = :s", s=plain) == 0 and w.claim(plain_claim)["status"] == "REQUESTED"
    # a valid order with no booking is a book-first item, not an escalation
    unbooked = next(iter(w.shipments(1)))
    approval = ops.get("/api/ops/approval-queue").json()
    assert unbooked in {b["shipment_id"] for b in approval["book_first"]}
    assert unbooked not in {e["shipment_id"] for e in ops.get("/api/ops/escalations").json()}


# ------------------------------------------------------------------------------------------------ MVP end to end

def test_ops_only_mvp_end_to_end_over_http(make_world, make_api, clock, settings, ops_engine):
    """A whole day without the chatbot, all through the HTTP API: import orders -> book first slot -> confirm ->
    pickup -> gate-in -> dock-in -> unload end -> priority reschedule."""
    w = make_world(docks=1, hours=range(8, 12))
    ops, staff = make_api("OPS"), make_api("STAFF", w.facility_id)
    n = w.n
    ids = {name: f"MVP-{n}-{name}" for name in ("A", "B", "P")}

    def order(name, priority):
        return {"shipment_id": ids[name], "order_reference": f"MVP-REF-{n}-{name}", "origin_name": "Origin",
                "origin_city": "Delhi", "destination_facility_id": w.facility_id, "customer_name": "Cust",
                "product_category": "GENERAL", "load_weight_kg": 10000, "required_dock_type": "STANDARD",
                "temperature_control_required": False, "priority_code": priority,
                "planned_departure_ts": "2026-08-10T04:00:00+05:30", "original_eta_ts": "2026-08-10T07:00:00+05:30",
                "expected_unload_min": 45}

    # 1. import orders (planning feed) and carrier assignments
    r = ops.post("/api/ops/imports/planning", {"orders": [order("A", "NORMAL"), order("B", "NORMAL"),
                                                           order("P", "CRITICAL")]})
    assert r.status_code == 200 and r.json()["created"] == 3 and r.json()["rejected"] == 0
    drivers = [{"driver_id": f"DRV-MVP-{n}-{k}", "carrier_id": w.carrier_id, "driver_name": f"Driver {k}",
                "phone": f"+91-MVP-{n}-{k}", "licence_number": f"LIC-MVP-{n}-{k}"} for k in "ABP"]
    vehicles = [{"vehicle_id": f"VEH-MVP-{n}-{k}", "carrier_id": w.carrier_id, "vehicle_type_code": w.vehicle_type,
                 "registration_number": f"REG-MVP-{n}-{k}", "capacity_kg": 30000} for k in "ABP"]
    r = ops.post("/api/ops/imports/carrier", {"drivers": drivers, "vehicles": vehicles, "assignments": [
        {"shipment_id": ids[k], "carrier_id": w.carrier_id, "driver_id": f"DRV-MVP-{n}-{k}",
         "vehicle_id": f"VEH-MVP-{n}-{k}"} for k in "ABP"]})
    assert r.status_code == 200 and r.json()["rejected"] == 0
    board = {b["shipment_id"]: b for b in ops.get("/api/ops/board", facility_id=w.facility_id).json()}
    assert all(board[i]["check"]["result"] == "VALID" and "VALID_NOT_BOOKED" in board[i]["alerts"]
               for i in ids.values()) and board[ids["P"]]["priority_code"] == "CRITICAL"

    # 2. pickup (manual mark by ops)
    for k in "ABP":
        r = ops.post("/api/ops/pickups", {"shipment_id": ids[k], "departure_ts": ist(4, 0).isoformat()})
        assert r.json()["detail"]["pickup_outcome"] == "ACCEPTED", r.json()
    board = {b["shipment_id"]: b for b in ops.get("/api/ops/board", facility_id=w.facility_id).json()}
    assert board[ids["A"]]["stage"] == "IN_TRANSIT" and board[ids["A"]]["pickup"]["source"] == "OPS_MANUAL"
    assert board[ids["A"]]["eta"]["source"] == "DEPARTURE_ADJUSTED"

    # 3. book the first slot for A from the approval queue
    queue = ops.get("/api/ops/approval-queue", facility_id=w.facility_id).json()
    a_item = next(x for x in queue["book_first"] if x["shipment_id"] == ids["A"])
    assert a_item["options"] == []  # lazy: fetched per order
    first = ops.get(f"/api/ops/approval-queue/orders/{ids['A']}/options").json()["options"][0]
    assert first["dock_code"] == "D1" and at(first["window_start"]) == ist(8, 0)
    r = ops.post("/api/ops/bookings/book-initial", {"shipment_id": ids["A"], "start_slot_id": first["start_slot_id"]})
    assert r.status_code == 200 and r.json()["outcome"] == "CONFIRMED"
    claim_a = r.json()["claim_id"]

    # 4. confirm: B arrives as a booking REQUEST (what the driver chat will produce in B8); ops confirms it
    claim_b = requested_for(w, clock, settings, ids["B"], hour=11)
    queue = ops.get("/api/ops/approval-queue", facility_id=w.facility_id).json()
    assert [x["claim_id"] for x in queue["requests"]] == [claim_b]
    clock.advance(minutes=5)
    r = ops.post(f"/api/ops/bookings/{claim_b}/confirm", {})
    assert r.status_code == 200 and r.json()["outcome"] == "CONFIRMED"

    # 5. the truck arrives (gate staff): gate-in -> send to dock -> dock-in -> unload start -> unload end -> gate-out
    clock.set(ist(8, 0))
    S = lambda who, sid, step, **kw: who.post("/api/ops/facility/steps", {"shipment_id": sid, "step": step, **kw})  # noqa: E731
    r = S(staff, ids["A"], "GATE_IN")
    assert r.status_code == 200 and r.json()["shipment_status"] == "AT_GATE"
    assert S(staff, ids["A"], "SEND_TO_DOCK").json()["dock_code"] == "D1"
    clock.advance(minutes=2)
    r = S(staff, ids["A"], "DOCK_IN")
    assert r.json()["shipment_status"] == "IN_DOCK" and r.json()["claim_status"] == "IN_PROGRESS"
    g = ops.get(f"/api/ops/facility/{w.facility_id}/gate").json()
    assert [c["shipment_id"] for c in g["at_dock"]] == [ids["A"]]
    assert S(staff, ids["A"], "UNLOAD_START").status_code == 200
    clock.advance(minutes=45)
    r = S(staff, ids["A"], "UNLOAD_END")
    assert r.json()["shipment_status"] == "COMPLETED" and r.json()["claim_status"] == "COMPLETED"
    assert S(staff, ids["A"], "GATE_OUT").json()["next_step"] is None
    assert w.claim(claim_a)["status"] == "COMPLETED"
    assert ops.get(f"/api/ops/facility/{w.facility_id}/gate").json()["closed_today"] == 1

    # 6. priority reschedule: the CRITICAL load P needs B's 11:00 slot (B's truck is not at the gate)
    clock.set(ist(8, 55))
    prop = ops.get(f"/api/ops/priority/{ids['P']}/proposals").json()
    cand = next(c for c in prop["candidates"] if c["shipment_id"] == ids["B"])
    assert cand["alternative"]["start_slot_id"] and cand["needs_reason"] is False
    r = ops.post("/api/ops/priority/reschedule", {
        "priority_shipment_id": ids["P"], "moved_claim_id": claim_b,
        "alternative_slot_id": cand["alternative"]["start_slot_id"]})
    assert r.status_code == 200 and r.json()["outcome"] == "RESCHEDULED" and r.json()["shipment_id"] == ids["P"]
    p_row = w.one("SELECT status, window_start FROM capacity_claims WHERE shipment_id = :s AND run_index = 0",
                  s=ids["P"])
    assert p_row["status"] == "CONFIRMED" and p_row["window_start"] == ist(11, 0)
    b_row = w.one("SELECT status, window_start FROM capacity_claims WHERE shipment_id = :s AND status = 'CONFIRMED' "
                  "AND run_index = 0", s=ids["B"])
    assert b_row["window_start"] != ist(11, 0)  # the moved driver has a confirmed alternative
    assert w.count("audit_log", "action = 'PRIORITY_RESCHEDULE' AND shipment_id = ANY(:s)", s=[ids["B"], ids["P"]]) >= 1

    # the console view matches
    board = {b["shipment_id"]: b for b in ops.get("/api/ops/board", facility_id=w.facility_id).json()}
    assert board[ids["A"]]["stage"] == "COMPLETED" and board[ids["P"]]["booking_status"] == "CONFIRMED"
    assert board[ids["B"]]["booking_status"] == "CONFIRMED"
    # ops minutes were metered for the queue items ops closed (book-first for A, confirm for B)
    assert w.count("usage_events", "unit = 'OPS_MINUTES' AND shipment_id = ANY(:s)", s=[ids["A"], ids["B"]]) == 2
    # no message text / personal data in usage events
    assert w.count("usage_events", "shipment_id = ANY(:s) AND attributes::text ILIKE '%Driver%'", s=list(ids.values())) == 0


def requested_for(world, clock, settings, sid, hour):
    return requested(world, clock, settings, sid, hour=hour)


# ------------------------------------------------------------------------------------------------ request tracing

@pytest.fixture
def exporter():
    exp = InMemorySpanExporter()
    configure_tracing(exp)
    yield exp
    configure_tracing(None)


def roots(exp, name="http.request"):
    return [s for s in exp.get_finished_spans() if s.name == name]


def test_request_root_span_attributes_and_children(exporter, make_api, make_world, clock, settings):
    w = make_world(docks=1)
    ops = make_api("OPS")
    (sid,) = w.shipments(1)
    claim = requested(w, clock, settings, sid, hour=9)
    exporter.clear()
    r = ops.post(f"/api/ops/bookings/{claim}/confirm", {}, headers={"X-Request-ID": "req-abc-12345"})
    assert r.status_code == 200 and r.headers["X-Request-ID"] == "req-abc-12345"
    (root,) = roots(exporter)
    a = root.attributes
    assert a["request_id"] == "req-abc-12345"
    assert a["http.route"] == "/api/ops/bookings/{claim_id}/confirm" and claim not in a["http.route"]
    assert a["http.method"] == "POST" and a["http.status_code"] == 200
    assert a["actor_role"] == "OPS" and a["shipment_id"] == sid and a["latency_ms"] >= 0
    assert root.parent is None
    children = [s for s in exporter.get_finished_spans() if s is not root]
    names = {s.name for s in children}
    assert "capacity.confirm_booking" in names
    cap_span = next(s for s in children if s.name == "capacity.confirm_booking")
    assert cap_span.context.trace_id == root.context.trace_id
    # every other span of the request belongs to the same trace and chains up to the root
    by_id = {s.context.span_id: s for s in exporter.get_finished_spans()}
    for s in children:
        assert s.context.trace_id == root.context.trace_id
        p = s
        while p.parent is not None:
            p = by_id[p.parent.span_id]
        assert p is root
    assert cap_span.attributes["shipment_id"] == sid
    # nothing sensitive on the root span
    assert not any(k in a for k in ("password", "cookie", "authorization", "username"))


def test_request_id_generated_replaced_and_always_returned(exporter, app, make_api):
    client = TestClient(app)
    r = client.get("/api/auth/me")
    assert r.status_code == 401
    generated = r.headers["X-Request-ID"]
    assert len(generated) >= 8
    bad = client.get("/api/auth/me", headers={"X-Request-ID": "bad id with spaces!"})
    assert bad.headers["X-Request-ID"] != "bad id with spaces!" and len(bad.headers["X-Request-ID"]) >= 8
    r401, rbad = roots(exporter)[-2:]
    assert r401.attributes["actor_role"] == "anonymous" and r401.attributes["http.status_code"] == 401
    assert r401.attributes["shipment_id"] == "none" and r401.attributes["request_id"] == generated
    assert rbad.attributes["request_id"] == bad.headers["X-Request-ID"]
    nf = client.get("/no/such/route")
    assert nf.status_code == 404 and roots(exporter)[-1].attributes["http.route"] == "unmatched"
    ops = make_api("OPS")
    ok = ops.get("/api/ops/board")
    last = roots(exporter)[-1]
    assert last.attributes["http.route"] == "/api/ops/board" and last.attributes["actor_role"] == "OPS"
    assert ok.headers["X-Request-ID"] == last.attributes["request_id"]


def test_health_endpoints_are_not_traced(exporter, app):
    client = TestClient(app)
    assert client.get("/healthz").json() == {"status": "ok"} and client.get("/readyz").json() == {"status": "ready"}
    assert roots(exporter) == []


def test_path_shipment_id_is_the_trace_id(exporter, make_api, make_world):
    w = make_world(docks=1)
    ops = make_api("OPS")
    (sid,) = w.shipments(1)
    exporter.clear()
    assert ops.get(f"/api/ops/priority/{sid}/proposals").status_code == 200
    (root,) = roots(exporter)
    assert root.attributes["shipment_id"] == sid and root.attributes["http.route"] == "/api/ops/priority/{shipment_id}/proposals"
    span = next(s for s in exporter.get_finished_spans() if s.name == "scheduling.propose_priority_moves")
    assert span.attributes["shipment_id"] == sid


def test_facility_step_spans_carry_shipment_id(exporter, make_api, make_world, clock, settings):
    w = make_world(docks=1)
    ops = make_api("OPS")
    (sid,) = w.shipments(1)
    booked(w, clock, settings, sid, hour=9)
    clock.set(ist(9, 0))
    exporter.clear()
    assert ops.post("/api/ops/facility/steps", {"shipment_id": sid, "step": "GATE_IN"}).status_code == 200
    spans = exporter.get_finished_spans()
    assert {s.attributes["shipment_id"] for s in spans} == {sid}
    assert {"http.request", "facility.record_step", "facility.gate_in"} <= {s.name for s in spans}
