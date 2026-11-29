"""B13 customer tracking portal (tracking id, read-only): golden journeys, scope, never-shown (HTML and JSON, canary
strings), rate limit, expiry, one id per shipment, confirmed-only windows, usage metering, ops panel, message hook.
Real PostgreSQL (the ops scratch database), FakeClock."""
from __future__ import annotations

import html
import json
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.api import create_app
from setuhaul.capacity import DRIVER, Actor
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.escalations import raise_escalation
from setuhaul.ledger import write_audit
from setuhaul.notify import tracking as hook
from setuhaul.portal import tracking
from setuhaul.portal.journey import build_journey
from tests.capacity_fixtures import DRIVER_OF, OPS_ACTOR
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import NOW, PASSWORD, Api, ist, key
from tests.test_capacity_bookings import Ctx

CANARIES = ("CANARYDRIVERNAME", "CANARYPHONE", "CANARYTRUCK77", "CANARYCHAT", "CANARYESC", "CANARYAUDIT",
            "CANARYNOTE", "CANARYREASON", "CANARYSTAFF", "CANARYCUSTOMER")
FORBIDDEN_KEYS = ("driver", "phone", "truck", "vehicle", "registration", "priority", "escalation", "chat", "staff",
                  "audit", "shipment_id", "customer", "thread", "claim", "slot", "dock", "confidence", "reason")


@pytest.fixture(autouse=True)
def fresh_limits(ops_engine):
    with ops_engine.begin() as c:
        c.execute(text("DELETE FROM tracking_lookup_attempts"))
    yield


@pytest.fixture
def settings() -> Settings:
    return Settings(password_scrypt_n=2**10, tracking_lookup_rate_per_min=1000)


@pytest.fixture
def client(app):
    return TestClient(app)


@pytest.fixture
def ctx(world, ops_engine, clock, settings):
    return Ctx(world, ops_engine, clock, settings)


def issue(engine, clock, sid, settings=None):
    with engine.begin() as c:
        return tracking.issue(c, sid, "ops-test", clock, settings)


def plant_canaries(w, sid):
    """Everything the portal must never show, planted on the order's driver, truck, chat, escalation and audit rows."""
    with w.engine.begin() as c:
        row = c.execute(text("SELECT driver_id, vehicle_id FROM shipments WHERE shipment_id = :s"), {"s": sid}).one()
        c.execute(text("UPDATE drivers SET driver_name = 'CANARYDRIVERNAME', phone = :ph WHERE driver_id = :d"),
                  {"d": row[0], "ph": f"CANARYPHONE-{sid}"})
        c.execute(text("UPDATE vehicles SET registration_number = :r WHERE vehicle_id = :v"),
                  {"v": row[1], "r": f"CANARYTRUCK77-{sid}"})
        c.execute(text("UPDATE shipments SET priority_code = 'HIGH', customer_name = 'CANARYCUSTOMER' WHERE shipment_id = :s"),
                  {"s": sid})
        c.execute(text("""INSERT INTO eta_updates (eta_update_id, shipment_id, source_type, reported_by_driver_id,
                          declared_eta_ts, confidence_code, delay_reason_code, note, created_at)
                          VALUES (:i, :s, 'DRIVER_DECLARED', :d, :eta, 'LOW', 'BREAKDOWN', 'CANARYNOTE', :now)"""),
                  {"i": f"ETA-{key()}", "s": sid, "d": row[0], "eta": ist(6, 30), "now": NOW})
        raise_escalation(c, FakeClock(NOW), trigger_code="E3", trigger_detail="CANARYESC", shipment_id=sid,
                         handoff={"summary_code": "CANARYESC", "facts": {"note": "CANARYESC"}},
                         dedupe_key=f"CANARY:{key()}")
        write_audit(c, FakeClock(NOW), action="CANARY", entity_type="shipment", entity_id=sid, shipment_id=sid,
                    actor_type="OPS", actor_ref="CANARYSTAFF", reason="CANARYAUDIT")


def walk(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v)


def assert_never_shown(page_html: str, journey_json: dict, extra=()):
    blob = page_html + json.dumps(journey_json)
    for canary in (*CANARIES, *extra):
        assert canary.lower() not in blob.lower(), canary
    for k in walk(journey_json):
        assert not any(bad in k.lower() for bad in FORBIDDEN_KEYS), k


def lookup(client, code):
    return client.post("/track", data={"tracking_id": code})


def jlookup(client, code):
    return client.post("/api/portal/track", json={"tracking_id": code})


def both(client, code):
    """Same journey through the HTML screen and the JSON twin; the never-shown scan runs on both."""
    h, j = lookup(client, code), jlookup(client, code)
    assert h.status_code == 200 and j.status_code == 200, (h.status_code, j.status_code)
    return h.text, j.json()


def shipped(w, sid):
    """A truck that left yesterday evening (the World default) with its tracking id."""
    return sid


# ------------------------------------------------------------------------------------------------ golden journeys

def test_golden_normal(ctx, ops_engine, clock, client):
    w = ctx.w
    (sid,) = w.shipments()
    ctx.booked(sid, hour=10)
    plant_canaries(w, sid)
    page, j = both(client, issue(ops_engine, clock, sid))
    assert j["state"] == "ON_TRACK" and not j["delayed"]
    assert j["window"]["label"].endswith("10:00-11:00") and j["window"]["facility"] == f"World {w.n}"
    titles = {m["key"]: m for m in j["milestones"]}
    assert [m["key"] for m in j["milestones"]] == ["created", "confirmed", "window", "picked_up", "on_the_way",
                                                   "arrived", "unloading", "delivered"]
    assert titles["window"]["state"] == "DONE" and titles["picked_up"]["state"] == "DONE"
    assert titles["on_the_way"]["state"] == "CURRENT" and titles["arrived"]["state"] == "PENDING"
    assert j["window_changes"] == [] and f"ORD-W{w.n}-001" == j["order_reference"]
    assert "Delivery window booked" in page and "Updated 06:00" in page  # facility local time
    assert_never_shown(page, j)


def test_golden_delayed(ctx, ops_engine, clock, client):
    w = ctx.w
    (sid,) = w.shipments()
    ctx.booked(sid, hour=10)
    plant_canaries(w, sid)
    with ops_engine.begin() as c:  # a later driver ETA after the window start
        c.execute(text("""INSERT INTO eta_updates (eta_update_id, shipment_id, source_type, declared_eta_ts,
                          confidence_code, delay_reason_code, note, created_at)
                          VALUES (:i, :s, 'OPERATIONS_OVERRIDE', :eta, 'MEDIUM', 'TRAFFIC', 'CANARYNOTE', :now)"""),
                  {"i": f"ETA-{key()}", "s": sid, "eta": ist(11, 30), "now": NOW + timedelta(minutes=1)})
    clock.advance(minutes=2)
    page, j = both(client, issue(ops_engine, clock, sid))
    assert j["delayed"] and j["state"] == "DELAYED" and j["expected"] == "Expected 11:30"
    assert "running late" in j["headline"] and "delayed" in page
    assert_never_shown(page, j, extra=("TRAFFIC", "BREAKDOWN"))


def test_golden_rebooked_held_not_shown_then_shown_after_confirm(ctx, ops_engine, clock, client):
    w = ctx.w
    (sid,) = w.shipments()
    old = ctx.booked(sid, hour=9)
    plant_canaries(w, sid)
    code = issue(ops_engine, clock, sid)
    new = ctx.requested(sid, hour=11)  # HELD -> REQUESTED: ops has not confirmed
    page, j = both(client, code)
    assert j["window"]["label"].endswith("09:00-10:00") and j["window_changes"] == []
    assert "11:00" not in json.dumps(j) and "11:00" not in page.replace("Expected", "")
    assert ctx.confirm(new).outcome == "CONFIRMED"
    page, j = both(client, code)
    assert j["window"]["label"].endswith("11:00-12:00")
    assert [c["text"] for c in j["window_changes"]] == ["Delivery window changed: running late"]
    assert_never_shown(page, j)


def test_a_held_only_rebook_is_never_shown(ctx, ops_engine, clock, client):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, hour=9)
    assert ctx.hold(sid, hour=12).outcome == "HELD"
    _, j = both(client, issue(ops_engine, clock, sid))
    assert j["window"]["label"].endswith("09:00-10:00") and j["window_changes"] == []


def test_golden_moved_for_a_priority_load_says_only_rescheduled_by_facility(make_world, ops_engine, clock, settings, client):
    w = make_world(docks=1, hours=range(8, 14))
    ctx = Ctx(w, ops_engine, clock, settings)
    n, p = w.shipments(2)
    with w.engine.begin() as c:
        c.execute(text("UPDATE shipments SET priority_code = 'CRITICAL' WHERE shipment_id = :s"), {"s": p})
    claim = ctx.booked(n, hour=9)
    plant_canaries(w, n)
    r = cap.priority_reschedule(ops_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("pr"),
                                priority_shipment_id=p, moved_claim_id=claim, alternative_slot_id=w.slot(0, 11),
                                reason="CANARYREASON")
    assert r.outcome == "RESCHEDULED", r
    page, j = both(client, issue(ops_engine, clock, n))
    assert j["window"]["label"].endswith("11:00-12:00")
    assert [c["text"] for c in j["window_changes"]] == ["Delivery window changed: rescheduled by facility"]
    assert_never_shown(page, j, extra=(p, f"ORD-W{w.n}-002", "CRITICAL", "priority"))


def test_golden_rerouted_names_the_new_facility(ctx, make_world, ops_engine, clock, client):
    w, other = ctx.w, make_world()
    (sid,) = w.shipments()
    ctx.booked(sid, hour=9)
    cid = ctx.requested(sid, hour=11)
    assert ctx.confirm(cid, target=other.slot(0, 12)).outcome == "CONFIRMED"
    page, j = both(client, issue(ops_engine, clock, sid))
    assert j["facility"] == f"World {other.n}" and j["window"]["facility"] == f"World {other.n}"
    assert j["window_changes"][0]["text"] == f"Delivery facility changed to World {other.n}"


def test_golden_cancelled(ctx, ops_engine, clock, settings, client):
    w = ctx.w
    (sid,) = w.shipments()
    ctx.booked(sid, hour=9)
    plant_canaries(w, sid)
    code = issue(ops_engine, clock, sid)
    assert cap.cancel_for_shipment(ops_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(),
                                   shipment_id=sid).outcome in ("CANCELLED", "OK")
    with ops_engine.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'CANCELLED', updated_at = :n WHERE shipment_id = :s"),
                  {"n": NOW, "s": sid})
    page, j = both(client, code)
    assert j["state"] == "CANCELLED" and j["headline"] == "Cancelled" and j["window"] is None
    assert j["milestones"][-1]["title"] == "Cancelled" and all(m["state"] == "DONE" for m in j["milestones"])
    assert_never_shown(page, j)


def test_golden_on_hold_shows_no_internal_reason(ctx, ops_engine, clock, client):
    w = ctx.w
    (sid,) = w.shipments()
    w.invalidate(sid)
    page, j = both(client, issue(ops_engine, clock, sid))
    assert j["on_hold"] and j["headline"] == "On hold: order details being updated"
    assert "DRIVER_MISSING" not in page and "DRIVER_MISSING" not in json.dumps(j)
    assert j["milestones"][1]["state"] == "HOLD"


def test_golden_no_show_then_rebooked(ctx, ops_engine, clock, client):
    w = ctx.w
    (sid,) = w.shipments()
    old = ctx.booked(sid, hour=9)
    code = issue(ops_engine, clock, sid)
    assert ctx.op(cap.mark_no_show, old).outcome == "NO_SHOW"
    page, j = both(client, code)
    assert j["state"] == "MISSED" and j["missed_note"] == "Missed delivery window: SetuHaul is rebooking"
    assert "Missed delivery window: SetuHaul is rebooking" in page
    new = ctx.requested(sid, hour=12)
    assert ctx.confirm(new).outcome == "CONFIRMED"
    _, j = both(client, code)
    assert j["state"] != "MISSED" and j["window"]["label"].endswith("12:00-13:00")
    assert j["window_changes"][0]["text"].startswith("Delivery window changed: missed window")


def test_golden_delivered_uses_official_events_and_skips_unbooked(ctx, ops_engine, clock, client):
    w = ctx.w
    (sid,) = w.shipments()
    ctx.booked(sid, hour=9)
    plant_canaries(w, sid)
    code = issue(ops_engine, clock, sid)

    def ev(kind, at, unbooked=False):
        with ops_engine.begin() as c:
            c.execute(text("""INSERT INTO facility_events (shipment_id, facility_id, event_type, dock_id, event_ts,
                              recorded_at, source, recorded_by, is_unbooked)
                              VALUES (:s, :f, :t, :d, :at, :at, 'FACILITY_STAFF', 'CANARYSTAFF', :u)"""),
                      {"s": sid, "f": w.facility_id, "t": kind, "d": w.dock_ids[0], "at": at, "u": unbooked})

    ev("GATE_IN", ist(7, 0), unbooked=True)  # an unexpected-truck record is not the official gate-in
    page, j = both(client, code)
    assert {m["key"]: m["state"] for m in j["milestones"]}["arrived"] != "DONE"
    ev("GATE_IN", ist(9, 5))
    ev("DOCK_IN", ist(9, 20))
    ev("UNLOAD_START", ist(9, 25))
    ev("UNLOAD_END", ist(10, 5))
    page, j = both(client, code)
    ms = {m["key"]: m for m in j["milestones"]}
    assert j["state"] == "DELIVERED" and j["complete"] and all(m["state"] == "DONE" for m in j["milestones"])
    assert ms["arrived"]["time"].endswith("09:05") and ms["unloading"]["time"].endswith("09:20")
    assert ms["delivered"]["time"].endswith("10:05")
    assert_never_shown(page, j)


# ------------------------------------------------------------------------------------------------ scope, enumeration

def test_a_valid_id_shows_only_its_own_order(ctx, ops_engine, clock, client):
    a, b = ctx.w.shipments(2)
    ctx.booked(a, hour=9)
    ctx.booked(b, hour=10)
    ca, cb = issue(ops_engine, clock, a), issue(ops_engine, clock, b)
    page_a, ja = both(client, ca)
    page_b, jb = both(client, cb)
    assert ja["order_reference"] != jb["order_reference"]
    assert jb["order_reference"] not in page_a and ja["order_reference"] not in page_b
    assert a not in page_a + page_b and b not in page_a + page_b  # no shipment id anywhere


def test_wrong_unknown_sequential_revoked_and_malformed_ids_all_look_the_same(ctx, ops_engine, clock, client):
    (sid,) = ctx.w.shipments()
    good = issue(ops_engine, clock, sid)
    near = good[:-1] + ("A" if good[-1] != "A" else "B")  # the neighbouring id
    revoked = good
    with ops_engine.begin() as c:  # legacy revoked row: `revoked` is now dead
        c.execute(text("UPDATE order_tracking_ids SET revoked_at = now() WHERE shipment_id = :s"), {"s": sid})
    bad = [near, "TRK-AAAA-AAAA", "TRK-0000-0000", "trk-zzzz-zzzz", revoked, "", "x" * 500, "SHP1002", sid,
           "TRK-AAAA-AAA", "'; DROP TABLE shipments;--"]
    bodies = {lookup(client, b).text for b in bad}
    statuses = {lookup(client, b).status_code for b in bad}
    assert statuses == {404} and len(bodies) == 1
    jbodies = {(jlookup(client, b).status_code, jlookup(client, b).text) for b in bad}
    assert jbodies == {(404, '{"detail":"NOT_FOUND"}')}


def test_no_route_takes_a_shipment_id(ctx, ops_engine, clock, client):
    (sid,) = ctx.w.shipments()
    code = issue(ops_engine, clock, sid)
    for path in (f"/track/{sid}", f"/track/{code}", f"/api/portal/{sid}", f"/api/portal/track/{sid}", f"/portal/{sid}"):
        assert client.get(path).status_code == 404 and client.post(path, data={"tracking_id": code}).status_code in (404, 405)
    # a shipment id in the query string or the body is ignored: the id in the form decides
    other, = ctx.w.shipments()
    r = client.post(f"/track?shipment_id={other}", data={"tracking_id": code, "shipment_id": other})
    assert r.status_code == 200 and f"ORD-W{ctx.w.n}-001" in r.text and f"ORD-W{ctx.w.n}-002" not in r.text


def test_the_screens_are_read_only_no_store_and_no_redirect(ctx, ops_engine, clock, client):
    (sid,) = ctx.w.shipments()
    code = issue(ops_engine, clock, sid)
    r = lookup(client, code)
    assert r.status_code == 200 and "location" not in r.headers and r.headers["cache-control"] == "no-store"
    assert "<form" not in r.text and "<input" not in r.text.replace('hx-vals', '')  # nothing to submit but the refresh poll
    page = client.get("/track")
    assert page.status_code == 200 and "Track your order" in page.text and page.headers["cache-control"] == "no-store"
    assert client.put("/track").status_code == 405 and client.delete("/track").status_code == 405
    assert 'hx-trigger="every 60s"' in r.text


def test_htmx_refresh_returns_the_partial(ctx, ops_engine, clock, client):
    (sid,) = ctx.w.shipments()
    code = issue(ops_engine, clock, sid)
    r = client.post("/track", data={"tracking_id": code}, headers={"HX-Request": "true"})
    assert r.status_code == 200 and "<html" not in r.text and 'id="journey"' in r.text


# ------------------------------------------------------------------------------------------------ rate limit

def test_the_n_plus_1_lookup_gets_429_valid_or_not(ctx, ops_engine, clock, settings):
    s = settings.model_copy(update={"tracking_lookup_rate_per_min": 3})
    app = create_app(engine=ops_engine, clock=clock, settings=s)
    c = TestClient(app)
    (sid,) = ctx.w.shipments()
    good = issue(ops_engine, clock, sid, s)
    assert [lookup(c, "TRK-AAAA-AAAA").status_code for _ in range(3)] == [404, 404, 404]
    assert lookup(c, good).status_code == 429  # counted before the hash lookup: a valid id is blocked too
    assert jlookup(c, good).status_code == 429
    clock.advance(seconds=61)
    assert lookup(c, good).status_code == 200


def test_the_limit_is_per_client(ctx, ops_engine, clock, settings):
    s = settings.model_copy(update={"tracking_lookup_rate_per_min": 2})
    app = create_app(engine=ops_engine, clock=clock, settings=s)
    one, two = TestClient(app, client=("10.0.0.1", 5000)), TestClient(app, client=("10.0.0.2", 5000))
    assert [lookup(one, "TRK-AAAA-AAAA").status_code for _ in range(3)] == [404, 404, 429]
    assert lookup(two, "TRK-AAAA-AAAA").status_code == 404


# ------------------------------------------------------------------------------------------------ expiry, one id

def test_expiry_after_delivery(ctx, ops_engine, clock, settings, client):
    (sid,) = ctx.w.shipments()
    code = issue(ops_engine, clock, sid)
    assert lookup(client, code).status_code == 200  # valid before delivery, however long it takes
    clock.advance(days=30)
    assert lookup(client, code).status_code == 200
    delivered = ist(10, 0)
    with ops_engine.begin() as c:
        c.execute(text("""INSERT INTO facility_events (shipment_id, facility_id, event_type, dock_id, event_ts, recorded_at,
                          source, recorded_by) VALUES (:s, :f, 'GATE_OUT', :d, :at, :at, 'FACILITY_STAFF', 'x')"""),
                  {"s": sid, "f": ctx.w.facility_id, "d": ctx.w.dock_ids[0], "at": delivered})
    days = timedelta(days=settings.tracking_link_expiry_days)
    clock.set(delivered + days - timedelta(seconds=1))
    assert lookup(client, code).status_code == 200
    clock.set(delivered + days)
    r = lookup(client, code)
    assert r.status_code == 404 and r.text == lookup(client, "TRK-AAAA-AAAA").text
    assert jlookup(client, code).status_code == 404


def test_a_second_issue_is_refused_even_after_a_legacy_revoke_and_the_db_forbids_two_rows(ctx, ops_engine, clock, client):
    import sqlalchemy.exc
    (sid,) = ctx.w.shipments()
    first = issue(ops_engine, clock, sid)
    with pytest.raises(ValueError, match="ALREADY_ISSUED"):
        issue(ops_engine, clock, sid)
    with ops_engine.begin() as c:
        c.execute(text("UPDATE order_tracking_ids SET revoked_at = now() WHERE shipment_id = :s"), {"s": sid})
    with pytest.raises(ValueError, match="ALREADY_ISSUED"):  # a revoked legacy row still counts
        issue(ops_engine, clock, sid)
    assert lookup(client, first).status_code == 404
    with ops_engine.begin() as c:
        cur = tracking.current(c, sid)
    assert cur is not None and cur["tracking_id"] == first  # the single id stays viewable
    with pytest.raises(sqlalchemy.exc.IntegrityError), ops_engine.begin() as c:  # DB-level guarantee
        c.execute(text("INSERT INTO order_tracking_ids (shipment_id, id_hash, created_at) VALUES (:s, 'x', now())"), {"s": sid})


def test_ids_are_random_well_formed_and_stored_only_hashed(ctx, ops_engine, clock, settings):
    (sid,) = ctx.w.shipments()
    codes = {tracking.generate_tracking_id() for _ in range(300)}
    assert len(codes) == 300 and all(re.fullmatch(r"TRK-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}", c) for c in codes)
    code = issue(ops_engine, clock, sid)
    with ops_engine.connect() as c:
        rows = [str(dict(r)) for r in c.execute(text("SELECT * FROM order_tracking_ids WHERE shipment_id = :s"),
                                                {"s": sid}).mappings()]
    assert code not in str(rows) and code.replace("TRK-", "") not in str(rows).replace("-", "")
    assert tracking.hash_tracking_id(code, settings) in str(rows)
    assert tracking.normalize(code.lower().replace("-", " ")) == code
    assert sid not in code and w_ref_not_in(code)


def w_ref_not_in(code):
    return "ORD" not in code and "SHP" not in code


def test_two_parallel_issues_leave_exactly_one_row(ctx, ops_engine, clock):
    from concurrent.futures import ThreadPoolExecutor
    (sid,) = ctx.w.shipments()

    def attempt(_):
        try:
            issue(ops_engine, clock, sid)
            return "ok"
        except ValueError:
            return "refused"

    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(attempt, range(8)))
    assert results.count("ok") == 1 and results.count("refused") == 7
    with ops_engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM order_tracking_ids WHERE shipment_id = :s"),
                         {"s": sid}).scalar_one() == 1


# ------------------------------------------------------------------------------------------------ metering, spans

def test_a_view_writes_one_usage_row_without_the_id_or_personal_data(ctx, ops_engine, clock, client):
    (sid,) = ctx.w.shipments()
    code = issue(ops_engine, clock, sid)
    with ops_engine.connect() as c:
        before = c.execute(text("SELECT count(*) FROM usage_events WHERE unit = 'portal_view'")).scalar_one()
    assert lookup(client, code).status_code == 200 and lookup(client, "TRK-AAAA-AAAA").status_code == 404
    with ops_engine.connect() as c:
        rows = [dict(r) for r in c.execute(text("SELECT * FROM usage_events WHERE unit = 'portal_view' ORDER BY id DESC")).mappings()]
    assert len(rows) == before + 1
    row = rows[0]
    assert row["shipment_id"] == sid and row["component"] == "portal" and float(row["quantity"]) == 1
    assert code not in str(row) and not row["attributes"]


def test_portal_views_carry_the_shipment_id_on_the_span(ctx, ops_engine, clock, settings):
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from setuhaul.tracing import configure_tracing
    exporter = InMemorySpanExporter()
    configure_tracing(exporter)
    try:
        app = create_app(engine=ops_engine, clock=clock, settings=settings)
        (sid,) = ctx.w.shipments()
        code = issue(ops_engine, clock, sid)
        assert lookup(TestClient(app), code).status_code == 200
    finally:
        configure_tracing(None)
    spans = [s for s in exporter.get_finished_spans() if s.name == "portal.view"]
    assert spans and spans[-1].attributes["shipment_id"] == sid
    assert code not in str([dict(s.attributes) for s in exporter.get_finished_spans()])


# ------------------------------------------------------------------------------------------------ the portal never reads the internal tables

def test_the_portal_code_never_names_internal_tables():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1] / "src" / "setuhaul"
    code = "".join((root / "portal" / f).read_text(encoding="utf-8") for f in ("journey.py", "read.py", "tracking.py"))
    code += (root / "web" / "portal_routes.py").read_text(encoding="utf-8")
    for table in ("audit_log", "chat_messages", "chat_threads", "escalations", "driver_facility_reports", "drivers",
                  "vehicles"):
        assert not re.search(rf"\b(FROM|JOIN)\s+{table.strip()}\b", code), table
    assert "priority_code" not in code and "driver_id" not in code and "vehicle_id" not in code


# ------------------------------------------------------------------------------------------------ ops panel, message hook

def ops_browser(app, engine):
    api = Api(app, engine, f"trk-ops-{key()}", "OPS")
    api.client.follow_redirects = False
    r = api.client.post("/login", data={"username": api.username, "password": PASSWORD})
    assert r.status_code == 303
    page = api.client.get("/board").text
    m = re.search(r'"X-CSRF-Token": "([^"]+)"', page) or re.search(r'name="csrf_token" value="([^"]+)"', page)
    return api, html.unescape(m.group(1))


def test_ops_sees_a_masked_id_and_cannot_issue_a_second_one(ctx, app, ops_engine, clock, client):
    (sid,) = ctx.w.shipments()
    api, csrf = ops_browser(app, ops_engine)
    assert "No tracking id yet" in api.client.get(f"/shipments/{sid}").text
    assert api.client.post(f"/shipments/{sid}/tracking-id", data={}).status_code == 403  # no CSRF token
    r1 = api.client.post(f"/shipments/{sid}/tracking-id", data={"csrf_token": csrf})
    first = re.search(r'id="tracking-id"[^>]*>(TRK-[A-Z0-9-]+)<', r1.text).group(1)
    assert r1.status_code == 200 and r1.headers["cache-control"] == "no-store"
    assert lookup(client, first).status_code == 200
    page = api.client.get(f"/shipments/{sid}").text
    assert first not in page and "TRK-••••-••••" in page  # shown once, then masked
    assert "Regenerate" not in page
    r2 = api.client.post(f"/shipments/{sid}/tracking-id", data={"csrf_token": csrf})
    assert r2.status_code == 409 and lookup(client, first).status_code == 200
    with ops_engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM audit_log WHERE action = 'TRACKING_ID_GENERATED' AND shipment_id = :s"),
                         {"s": sid}).scalar_one() == 1


def test_staff_and_anonymous_cannot_regenerate(ctx, app, ops_engine):
    (sid,) = ctx.w.shipments()
    anon = TestClient(app, follow_redirects=False)
    assert anon.post(f"/shipments/{sid}/tracking-id", data={}).status_code in (303, 401, 403)
    staff = Api(app, ops_engine, f"trk-staff-{key()}", "STAFF", ctx.w.facility_id)
    staff.client.follow_redirects = False
    assert staff.client.post("/login", data={"username": staff.username, "password": PASSWORD}).status_code == 303
    assert staff.client.post(f"/shipments/{sid}/tracking-id", data={}).status_code == 403


def test_the_consignee_message_hook_creates_the_first_id_only(ctx, ops_engine, clock, client):
    (sid,) = ctx.w.shipments()
    assert hook.link_for(ops_engine.connect(), sid) is None  # no provider registered: no id (B11's default)
    tracking.register()
    try:
        _hook_flow(ops_engine, sid, client)
    finally:
        hook.set_provider(None)


def _hook_flow(ops_engine, sid, client):
    with ops_engine.begin() as c:
        first = hook.link_for(c, sid)
    assert first and lookup(client, first).status_code == 200
    with ops_engine.begin() as c:
        assert hook.link_for(c, sid) is None  # an active id exists: never revoke what an earlier message gave out
    assert lookup(client, first).status_code == 200
    with ops_engine.begin() as c:
        assert hook.link_for(c, "SHP-DOES-NOT-EXIST") is None


def test_build_journey_of_an_unknown_shipment_is_none(ops_engine, clock):
    with ops_engine.connect() as c:
        assert build_journey(c, "SHP-NOPE", clock.now()) is None


def test_v1_track_echoes_tracking_id_and_order_reference_only(ctx, ops_engine, clock, client):
    """Q13 follow-up: the caller sees the id they entered (normalised) and the order reference, nothing else new."""
    w = ctx.w
    (sid,) = w.shipments()
    ctx.booked(sid, hour=10)
    plant_canaries(w, sid)
    code = issue(ops_engine, clock, sid)
    messy = f"  {code.lower()} "
    r = client.post("/api/v1/portal/track", json={"tracking_id": messy})
    assert r.status_code == 200
    j = r.json()
    assert j["tracking_id"] == code and j["order_reference"]
    assert_never_shown("", {k: v for k, v in j.items() if k != "tracking_id"})
    assert_never_shown("", {"tracking_id": j["tracking_id"]}, extra=())
