"""B7a review fixes: seeded in-flight trucks, never moving a truck backwards, non-ASCII CSRF, server-side sessions,
request-id / shipment-id validation, bounded board queries, queue-position locking, input vs internal errors, sign-in
lockout, unexpected-truck cap and reasons, LIKE escaping. Real PostgreSQL, FakeClock."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import create_engine, event, text

from setuhaul import capacity as cap
from setuhaul.api import create_app
from setuhaul.api.middleware import REQUEST_ID_RE, RequestTracingMiddleware, context, note_shipment
from setuhaul.capacity import Actor
from setuhaul.cli import database_name, drop_database, migrate, recreate_database
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.facility import FacilityActor, find_truck, record_step, record_unexpected_truck
from setuhaul.facility import service as F
from setuhaul.ops_views import approval_queue, orders_board
from setuhaul.orders.checks import run_all_checks
from setuhaul.seed.loader import seed
from setuhaul.tracing import configure_tracing
from tests.capacity_fixtures import IST
from tests.conftest import SEED_CLOCK_START, scratch_url
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import FAST_SETTINGS, NOW, PASSWORD, Api, ist, key

OPS_ACTOR = Actor("OPS", "ops-fixture")
OPS_USER = FacilityActor("1", "OPS")


def booked(world, clock, settings, sid, hour=9, dock=0):
    r = cap.book_initial(world.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("b"), shipment_id=sid,
                         start_slot_id=world.slot(dock, hour))
    assert r.outcome == "CONFIRMED", r
    return r.claim_id


# ------------------------------------------------------------------------------------------------ seeded in-flight trucks

SEED_NOW = datetime(2026, 8, 4, 9, 12, tzinfo=IST)


@pytest.fixture(scope="module")
def seeded_engine(test_url):
    url = scratch_url(test_url, f"{database_name(test_url)}_seeded_test")
    recreate_database(url)
    migrate(url)
    eng = create_engine(url, pool_size=5, max_overflow=5)
    seed(eng, clock=FakeClock(SEED_CLOCK_START))
    run_all_checks(eng, FakeClock(SEED_CLOCK_START))
    yield eng
    eng.dispose()
    drop_database(url)


@pytest.fixture
def seeded(seeded_engine):
    clock = FakeClock(SEED_NOW)
    app = create_app(engine=seeded_engine, clock=clock, settings=Settings(**FAST_SETTINGS))
    api = Api(app, seeded_engine, f"seed-staff-{key()}", "STAFF", "FAC-JAI-01")
    assert api.login().status_code == 200
    return api, seeded_engine, clock


def checkin(engine, sid):
    with engine.connect() as c:
        return dict(c.execute(text("SELECT * FROM facility_checkins WHERE shipment_id = :s"), {"s": sid}).mappings().one())


def test_seed_backfills_facility_events_for_in_flight_trucks(seeded):
    api, engine, _ = seeded
    with engine.connect() as c:
        by_ship = {}
        for r in c.execute(text("SELECT shipment_id, event_type, recorded_by, is_unbooked, source FROM facility_events "
                                "ORDER BY id")).mappings():
            by_ship.setdefault(r["shipment_id"], []).append(r)
    assert [e["event_type"] for e in by_ship["SHP1002"]] == ["GATE_IN", "YARD_QUEUE", "SEND_TO_DOCK", "DOCK_IN", "UNLOAD_START"]
    assert [e["event_type"] for e in by_ship["SHP1003"]] == ["GATE_IN", "YARD_QUEUE"]
    assert [e["event_type"] for e in by_ship["SHP1001"]][-1] == "GATE_OUT"
    assert all(not e["is_unbooked"] and e["recorded_by"] == "seed" for evs in by_ship.values() for e in evs)


def test_seed_is_still_idempotent(seeded):
    _, engine, _ = seeded
    counts = seed(engine, clock=FakeClock(SEED_NOW))
    assert all(v == 0 for v in counts.values()), counts


def test_gate_shows_seeded_trucks_in_the_right_columns(seeded):
    api, *_ = seeded
    g = api.get("/api/ops/facility/FAC-JAI-01/gate").json()
    ids = {col: {c["shipment_id"] for c in g[col]} for col in ("expected", "in_yard", "at_dock", "leaving")}
    assert "SHP1002" in ids["at_dock"]
    assert {"SHP1003", "SHP1004", "SHP1005"} <= ids["in_yard"]
    assert not ({"SHP1002", "SHP1003", "SHP1004", "SHP1005"} & ids["expected"])
    card = next(c for c in g["at_dock"] if c["shipment_id"] == "SHP1002")
    assert card["next_step"] == "UNLOAD_END" and card["actual_dock_id"] == "DOCK-JAI-D2"
    assert next(c for c in g["in_yard"] if c["shipment_id"] == "SHP1003")["next_step"] == "SEND_TO_DOCK"


def test_seeded_unload_end_and_gate_out_work_and_gate_in_is_refused(seeded):
    api, engine, clock = seeded
    before = checkin(engine, "SHP1002")
    r = api.post("/api/ops/facility/steps", {"shipment_id": "SHP1002", "step": "GATE_IN"})
    assert r.status_code == 409 and r.json()["outcome"] == "OUT_OF_ORDER"
    assert checkin(engine, "SHP1002") == before  # nothing moved, nothing wiped
    with engine.connect() as c:
        assert c.execute(text("SELECT current_status FROM shipments WHERE shipment_id = 'SHP1002'")).scalar_one() == "IN_DOCK"
    r = api.post("/api/ops/facility/steps", {"shipment_id": "SHP1002", "step": "UNLOAD_END"})
    assert r.status_code == 200 and r.json()["claim_status"] == "COMPLETED" and r.json()["shipment_status"] == "COMPLETED"
    after = checkin(engine, "SHP1002")
    assert after["dock_in_ts"] == before["dock_in_ts"] and after["unload_start_ts"] == before["unload_start_ts"]
    assert after["actual_dock_id"] == "DOCK-JAI-D2" and after["unload_end_ts"] == clock.now()
    clock.advance(minutes=3)
    r = api.post("/api/ops/facility/steps", {"shipment_id": "SHP1002", "step": "GATE_OUT"})
    assert r.status_code == 200 and r.json()["next_step"] is None


def test_a_step_never_moves_a_truck_backwards_and_rebuild_keeps_foreign_times(world, clock, settings):
    (sid,) = world.shipments(1)
    booked(world, clock, settings, sid)
    clock.set(ist(9, 0))
    # a current-state row written by someone else: already at dock, no events
    with world.engine.begin() as c:
        c.execute(text("""INSERT INTO facility_checkins (checkin_id, shipment_id, facility_id, gate_in_ts, dock_in_ts,
                          actual_dock_id, queue_state, updated_at) VALUES ('CHK-X', :s, :f, :t, :t, :d, 'IN_DOCK', :t)"""),
                  {"s": sid, "f": world.facility_id, "t": ist(8, 50), "d": world.dock_ids[0]})
    out = record_step(world.engine, clock, settings, actor=OPS_USER, shipment_id=sid, step="GATE_IN",
                      idempotency_key=key("x"))
    assert out.outcome == "OUT_OF_ORDER" and "CHECKIN_AHEAD" in out.reasons and out.next_step == "UNLOAD_START"
    assert checkin(world.engine, sid)["dock_in_ts"] == ist(8, 50)
    # a rebuild only rewrites the steps it has events for
    with world.engine.begin() as c:
        c.execute(text("DELETE FROM facility_checkins WHERE shipment_id = :s"), {"s": sid})
        c.execute(text("""INSERT INTO facility_checkins (checkin_id, shipment_id, facility_id, unload_end_ts, notes,
                          updated_at) VALUES ('CHK-Y', :s, :f, :t, 'keep me', :t)"""),
                  {"s": sid, "f": world.facility_id, "t": ist(8, 55)})
        F._rebuild_checkin(c, sid, world.facility_id, clock.now())
    row = checkin(world.engine, sid)
    assert row["unload_end_ts"] == ist(8, 55) and row["notes"] == "keep me"


# ------------------------------------------------------------------------------------------------ CSRF / sessions / ids

def test_non_ascii_csrf_header_is_403_not_500(ops, world):
    for bad in ("é".encode("latin-1"), "☃".encode("utf-8")):
        r = ops.client.post("/api/ops/bookings/book-initial", json={}, headers={"X-CSRF-Token": bad,
                                                                                  "Idempotency-Key": "k-nonascii-1"})
        assert r.status_code == 403 and r.json()["detail"]["outcome"] == "CSRF_FAILED"
    page = ops.client.get("/api/auth/me")
    assert page.status_code == 200


def test_html_non_ascii_csrf_is_403(app, ops_engine):
    api = Api(app, ops_engine, f"ui-csrf-{key()}", "OPS")
    api.client.follow_redirects = False
    assert api.client.post("/login", data={"username": api.username, "password": PASSWORD}).status_code == 303
    r = api.client.post("/escalations/x/take", data={"idem": "k1"}, headers={"X-CSRF-Token": "é".encode("latin-1")})
    assert r.status_code == 403


def test_logout_revokes_the_session_server_side(app, ops_engine, make_api, clock):
    api = make_api("OPS")
    old_cookies = dict(api.client.cookies)
    assert api.get("/api/auth/me").status_code == 200
    assert api.post("/api/auth/logout").status_code == 200
    assert api.get("/api/auth/me").status_code == 401
    replay = TestClient(app)
    for k, v in old_cookies.items():  # the stolen / old cookie is useless after logout
        replay.cookies.set(k, v)
    assert replay.get("/api/auth/me").status_code == 401
    with ops_engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM ops_sessions WHERE user_id = :u AND revoked_at IS NOT NULL"),
                         {"u": api.user.user_id}).scalar_one() == 1


def test_html_logout_revokes_and_sessions_expire(app, ops_engine, clock, settings):
    api = Api(app, ops_engine, f"ui-sess-{key()}", "OPS")
    api.client.follow_redirects = False
    api.client.post("/login", data={"username": api.username, "password": PASSWORD})
    cookies = dict(api.client.cookies)
    assert api.client.get("/board").status_code == 200
    csrf = api.client.get("/board").text.split('name="csrf_token" value="')[1].split('"')[0]
    assert api.client.post("/logout", data={"csrf_token": csrf}).status_code == 303
    old = TestClient(app, follow_redirects=False)
    for k, v in cookies.items():
        old.cookies.set(k, v)
    assert old.get("/board").status_code == 303
    # expiry
    api2 = Api(app, ops_engine, f"ui-exp-{key()}", "OPS")
    assert api2.login().status_code == 200
    clock.advance(minutes=settings.session_max_age_min + 1)
    assert api2.get("/api/auth/me").status_code == 401


def test_request_id_must_match_fully():
    assert REQUEST_ID_RE.fullmatch("abcdefgh") and not REQUEST_ID_RE.fullmatch("abcdefgh\n")

    sent = {}

    async def inner(scope, receive, send):
        sent["rid"] = scope["state"]["request_id"]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def run():
        mw = RequestTracingMiddleware(inner)
        scope = {"type": "http", "method": "GET", "path": "/x", "headers": [(b"x-request-id", b"abcdefgh\n")]}
        messages = []

        async def send(m):
            messages.append(m)

        await mw(scope, None, send)
        return messages

    messages = asyncio.run(run())
    assert sent["rid"] != "abcdefgh\n" and len(sent["rid"]) == 32
    assert dict(messages[0]["headers"])[b"x-request-id"].decode() == sent["rid"]


@pytest.fixture
def exporter():
    exp = InMemorySpanExporter()
    configure_tracing(exp)
    yield exp
    configure_tracing(None)


def test_unvalidated_shipment_ids_never_reach_a_span(exporter, make_api):
    scope = {}
    for bad in ("x" * 33, "bad id", "a'b", "SHP\n1", "../etc", "", None):
        note_shipment(scope, bad)
    assert context(scope)["shipment_id"] is None
    note_shipment(scope, "SHP1001")
    assert context(scope)["shipment_id"] == "SHP1001"
    ops = make_api("OPS")
    exporter.clear()
    ops.get("/api/ops/priority/" + "x" * 40 + "/proposals")
    ops.get("/api/ops/priority/SHP%20bad/proposals")
    roots = [s for s in exporter.get_finished_spans() if s.name == "http.request"]
    assert [s.attributes["shipment_id"] for s in roots] == ["none", "none"]


# ------------------------------------------------------------------------------------------------ errors

def test_input_errors_are_422_with_a_message_and_internal_ones_are_500_without(app, make_api, monkeypatch, ops_engine):
    ops = make_api("OPS")
    r = ops.post("/api/ops/escalations/abc/resolve", {"resolution_code": "bad code!"})
    assert r.status_code == 422 and r.json()["outcome"] == "INVALID_REQUEST" and r.json()["reasons"]
    from setuhaul.api import ops as api_ops

    def boom(*a, **k):
        raise ValueError("secret internal detail: password=hunter2")

    monkeypatch.setattr(api_ops.cmd, "generate_facility_slots", boom)
    quiet = TestClient(app, raise_server_exceptions=False)
    quiet.cookies.update(ops.client.cookies)
    r = quiet.post("/api/ops/slots/generate", json={"facility_id": "F", "from_date": "2026-09-01", "days": 1},
                   headers={"X-CSRF-Token": ops.csrf, "Idempotency-Key": "k-boom-1"})
    assert r.status_code == 500 and r.json()["outcome"] == "INTERNAL_ERROR" and r.json()["request_id"]
    assert "secret" not in r.text and "hunter2" not in r.text


# ------------------------------------------------------------------------------------------------ sign-in lockout

def test_login_lockout_by_username_and_ip_then_recovers(app, ops_engine, clock, settings):
    api = Api(app, ops_engine, f"lock-{key()}", "OPS")
    for _ in range(settings.login_max_failures):
        assert api.login("wrong-password").status_code == 401
    r = api.login()  # even the right password is refused now
    assert r.status_code == 429 and r.json()["detail"]["outcome"] == "TOO_MANY_ATTEMPTS"
    page = TestClient(app).post("/login", data={"username": api.username, "password": PASSWORD})
    assert page.status_code == 429 and "Too many failed attempts" in page.text
    other = Api(app, ops_engine, f"lock2-{key()}", "OPS")  # another username is unaffected
    assert other.login().status_code == 200
    clock.advance(minutes=settings.login_lockout_window_min + 1)
    assert api.login().status_code == 200


def test_success_resets_the_failure_count_and_long_passwords_are_refused(app, ops_engine, settings):
    api = Api(app, ops_engine, f"reset-{key()}", "OPS")
    for _ in range(settings.login_max_failures - 1):
        api.login("wrong-password")
    assert api.login().status_code == 200
    for _ in range(settings.login_max_failures - 1):
        assert api.login("wrong-password").status_code == 401
    assert api.login().status_code == 200
    r = api.client.post("/api/auth/login", json={"username": api.username, "password": "x" * 257})
    assert r.status_code == 400 and r.json()["detail"]["outcome"] == "INVALID_REQUEST"
    assert TestClient(app).post("/login", data={"username": api.username, "password": "x" * 257}).status_code == 400
    with ops_engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM login_attempts WHERE username = :u"), {"u": api.username}).scalar_one() > 0


# ------------------------------------------------------------------------------------------------ board queries

def count_queries(engine, fn):
    n = []

    def on(conn, cursor, statement, params, context, executemany):
        n.append(statement)

    event.listen(engine, "before_cursor_execute", on)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", on)
    return len(n)


def test_board_and_approval_query_counts_do_not_grow_with_rows(world, clock, settings):
    world.shipments(3)
    now = clock.now()

    def board():
        with world.engine.connect() as c:
            return len(orders_board(c, now, settings))

    def approvals():
        with world.engine.connect() as c:
            approval_queue(c, now, settings, facility_id=world.facility_id, with_options=False)

    small_board, small_apr = count_queries(world.engine, board), count_queries(world.engine, approvals)
    rows_small = board()
    world.shipments(12)
    big_board, big_apr = count_queries(world.engine, board), count_queries(world.engine, approvals)
    assert board() == rows_small + 12
    assert big_board == small_board and big_apr == small_apr
    assert small_board <= 12  # it was ~130 queries for 21 rows before the fix


def test_requests_in_the_approval_queue_do_not_add_queries(world, clock, settings):
    sids = world.shipments(6)
    now = clock.now()

    def approvals():
        with world.engine.connect() as c:
            approval_queue(c, now, settings, facility_id=world.facility_id, with_options=False)

    for sid in sids[:1]:
        driver = world.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"]
        a = Actor("DRIVER", driver)
        h = cap.hold_window(world.engine, clock, settings, actor=a, idempotency_key=key("h"), shipment_id=sid,
                            **world.window_kwargs(8))
        assert cap.request_booking(world.engine, clock, settings, actor=a, idempotency_key=key("r"),
                                   claim_id=h.claim_id).outcome == "REQUESTED"
    base = count_queries(world.engine, approvals)
    for i, sid in enumerate(sids[1:], start=1):
        driver = world.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"]
        a = Actor("DRIVER", driver)
        h = cap.hold_window(world.engine, clock, settings, actor=a, idempotency_key=key("h"), shipment_id=sid,
                            **world.window_kwargs(8 + i))
        assert cap.request_booking(world.engine, clock, settings, actor=a, idempotency_key=key("r"),
                                   claim_id=h.claim_id).outcome == "REQUESTED"
    assert count_queries(world.engine, approvals) == base  # five more REQUESTED rows, same number of queries


# ------------------------------------------------------------------------------------------------ concurrency

def test_parallel_taps_in_one_facility_do_not_deadlock_and_queue_positions_are_unique(make_world, clock, settings):
    w = make_world(docks=2)
    sids = w.shipments(6)
    for i, sid in enumerate(sids):
        booked(w, clock, settings, sid, hour=9 + i // 2, dock=i % 2)
    clock.set(ist(9, 0))

    def tap(sid):
        return record_step(w.engine, clock, settings, actor=OPS_USER, shipment_id=sid, step="GATE_IN",
                           idempotency_key=key("par"))

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(tap, sids))
    assert [r.outcome for r in results] == ["RECORDED"] * 6
    positions = sorted(r["queue_position"] for r in w.q("SELECT queue_position FROM facility_checkins WHERE facility_id = :f",
                                                        f=w.facility_id))
    assert positions == [1, 2, 3, 4, 5, 6]


# ------------------------------------------------------------------------------------------------ unexpected trucks

def test_unexpected_trucks_without_details_are_capped_per_day(make_world, clock, settings):
    w = make_world(docks=1)
    clock.set(ist(9, 0))
    small = Settings(unexpected_trucks_per_day_max=3, **FAST_SETTINGS)
    staff = FacilityActor("2", "STAFF", w.facility_id)
    ids = [record_unexpected_truck(w.engine, clock, small, actor=staff, facility_id=w.facility_id,
                                   idempotency_key=key("ut")).escalation_id for _ in range(7)]
    assert len(set(ids[:3])) == 3 and len(set(ids[3:])) == 1 and ids[3] not in ids[:3]
    assert w.count("facility_events", "facility_id = :f AND is_unbooked", f=w.facility_id) == 7  # all still recorded
    assert w.count("escalations", "trigger_code = 'E11' AND dedupe_key LIKE :k", k=f"B7:E11:UNBOOKED:%:{w.facility_id}:%") == 4


def test_unexpected_truck_reports_the_real_reason(make_world, clock, settings):
    w, other = make_world(docks=1), make_world(docks=1)
    a, b, c_, d = w.shipments(4)
    booked(w, clock, settings, a, hour=9)  # booked here, today
    clock.set(ist(9, 0))
    staff = FacilityActor("2", "STAFF", w.facility_id)

    def reason(sid, fac=w.facility_id, actor=staff):
        r = record_unexpected_truck(w.engine, clock, settings, actor=actor, facility_id=fac, shipment_id=sid,
                                    idempotency_key=key("ut"))
        return r.reasons[0]

    assert reason(c_) == "NO_BOOKING"
    assert reason(a) == "HAS_BOOKING_TODAY"
    ops = FacilityActor("1", "OPS")
    assert reason(a, other.facility_id, ops) == "BOOKED_AT_OTHER_FACILITY"
    clock.set(ist(9, 0, day=11))
    assert reason(a) == "BOOKED_FOR_OTHER_DAY"
    assert record_unexpected_truck(w.engine, clock, settings, actor=staff, facility_id=w.facility_id,
                                   idempotency_key=key("ut"), details={"truck_registration": "RJ-1"}).reasons == ("NOT_IDENTIFIED",)


# ------------------------------------------------------------------------------------------------ find_truck escaping

def test_find_truck_treats_input_as_literal_text(world):
    world.shipments(2)
    with world.engine.connect() as c:
        assert find_truck(c, "%%", facility_id=world.facility_id) == []
        assert find_truck(c, "__", facility_id=world.facility_id) == []
        assert find_truck(c, "\\\\", facility_id=world.facility_id) == []
        assert find_truck(c, "REG_W", facility_id=world.facility_id) == []  # '_' is not "any character"
        assert len(find_truck(c, "REG-W", facility_id=world.facility_id)) == 2
        assert len(find_truck(c, f"REG-W{world.n}", facility_id=world.facility_id)) == 2
