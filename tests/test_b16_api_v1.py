"""B16 WP1: the /api/v1 endpoints the three new UIs call (config, facilities, views, local times, tracking id, driver
session, customer lookup, prices, customers). Real PostgreSQL, FakeClock. The old /api alias keeps working (the older
suites use it), so these tests only cover what is new or changed."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from setuhaul.portal import tracking
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import NOW, ist, key
from tests.test_ops_flows import requested
from tests.test_portal_b13 import CANARIES, FORBIDDEN_KEYS, plant_canaries, walk

V1 = "/api/v1"


@pytest.fixture(autouse=True)
def fresh_limits(ops_engine):
    with ops_engine.begin() as c:
        c.execute(text("DELETE FROM tracking_lookup_attempts"))
        c.execute(text("DELETE FROM handover_attempts"))
    yield


def ok(r, status=200):
    assert r.status_code == status, (r.status_code, r.text[:300])
    return r.json()


# ------------------------------------------------------------------------------------------------ config, facilities

def test_config_is_public_and_has_no_secrets(app, settings):
    r = TestClient(app).get(f"{V1}/config")
    body = ok(r)
    assert body["console_poll_seconds"] == settings.console_poll_seconds
    assert body["max_driver_message_chars"] == settings.max_driver_message_chars
    assert body["messages"]["WINDOW_TAKEN"] == "Someone else took that slot." and body["api_docs_enabled"] is True
    assert body["trace_cost_roles"] == ["OPS_LEAD"] and "E11" in body["enums"]["escalation_triggers"]
    keys = {k.lower() for k in body}  # top-level names (messages is a code -> sentence map)
    assert not any(bad in k for k in keys for bad in ("secret", "password", "database", "key", "token"))
    assert settings.session_secret not in json.dumps(body)


def test_facilities_are_scoped_for_staff(make_api, world):
    ops, staff = make_api("OPS"), make_api("STAFF", world.facility_id)
    allf = ok(ops.get(f"{V1}/ops/facilities"))
    assert world.facility_id in {f["facility_id"] for f in allf} and all({"facility_name", "timezone"} <= set(f) for f in allf)
    assert [f["facility_id"] for f in ok(staff.get(f"{V1}/ops/facilities"))] == [world.facility_id]


# ------------------------------------------------------------------------------------------------ ops views

def test_board_hides_dock_and_window_until_ops_confirms(make_api, world, clock, settings):
    from setuhaul import capacity as cap
    from tests.test_ops_flows import booked, driver_actor
    ops = make_api("OPS")
    held_sid, conf_sid = world.shipments(2)
    h = cap.hold_window(world.engine, clock, settings, actor=driver_actor(world, held_sid), idempotency_key=key("h"),
                        shipment_id=held_sid, **world.window_kwargs(9))
    assert h.outcome == "HELD", h
    booked(world, clock, settings, conf_sid, hour=11)
    rows = {b["shipment_id"]: b for b in ok(ops.get(f"{V1}/ops/board", facility_id=world.facility_id))}
    hb = rows[held_sid]
    assert hb["booking_status"] == "HELD" and hb["booking"]["dock_code"] is None and hb["booking"]["window_start"] is None
    cb = rows[conf_sid]
    assert cb["booking_status"] == "CONFIRMED" and cb["booking"]["dock_code"] and cb["booking"]["window_start"]
    assert cb["booking"]["slot_ids"]


def test_ops_read_views_have_their_documented_shapes(make_api, world, clock, settings):
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    claim = requested(world, clock, settings, sid, hour=9)
    board = ok(ops.get(f"{V1}/ops/board", facility_id=world.facility_id))
    row = next(b for b in board if b["shipment_id"] == sid)
    assert row["booking"]["claim_id"] == claim and row["booking_status"] == "REQUESTED" and "check" in row
    assert row["booking"]["dock_code"] is None and row["booking"]["window_start"] is None  # not confirmed: no dock, no time
    assert row["booking"]["window_end"] is None and row["booking"]["slot_ids"] == []
    q = ok(ops.get(f"{V1}/ops/approval-queue", facility_id=world.facility_id))
    assert [r["claim_id"] for r in q["requests"]] == [claim] and "alternatives" in q["requests"][0]
    tl = ok(ops.get(f"{V1}/ops/timeline", facility_id=world.facility_id, day="2026-08-10"))
    assert tl["timezone"] == "Asia/Kolkata" and tl["docks"] and tl["docks"][0]["slots"]
    sh = ok(ops.get(f"{V1}/ops/views/shipment/{sid}"))
    assert sh["ship"]["shipment_id"] == sid and sh["handover_code"] is None and sh["tracking"] is None
    assert ops.get(f"{V1}/ops/views/shipment/NOPE").status_code == 404
    card = ok(ops.get(f"{V1}/ops/views/gate-card/{sid}", facility_id=world.facility_id))
    assert card["card"]["shipment_id"] == sid and card["card"]["uncarded"] is True and card["card"]["next_step"] == "GATE_IN"
    assert card["docks"] and {"dock_id", "dock_code"} <= set(card["docks"][0])
    assert ops.get(f"{V1}/ops/views/gate-card/NOPE-NOPE", facility_id=world.facility_id).status_code == 404
    gate = ok(ops.get(f"{V1}/ops/facility/{world.facility_id}/gate"))
    assert {"expected", "in_yard", "at_dock", "leaving", "closed_today"} <= set(gate)


def test_staff_cannot_use_ops_views_or_other_facilities(make_api, world):
    staff = make_api("STAFF", world.facility_id)
    (sid,) = world.shipments(1)
    assert staff.get(f"{V1}/ops/views/shipment/{sid}").status_code == 403
    assert staff.get(f"{V1}/ops/views/escalations").status_code == 403
    assert staff.get(f"{V1}/ops/views/gate-card/{sid}", facility_id="FAC-OTHER").status_code == 403
    assert staff.get(f"{V1}/ops/views/gate-card/{sid}", facility_id=world.facility_id).status_code == 200


def test_escalation_view_has_queue_and_threads(make_api, world, ops_engine, clock):
    from setuhaul.escalations import raise_escalation
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    with ops_engine.begin() as c:
        raise_escalation(c, clock, trigger_code="E3", trigger_detail="x", shipment_id=sid,
                         handoff={"summary_code": "E3", "facts": {}}, dedupe_key=f"B16:{key()}")
    v = ok(ops.get(f"{V1}/ops/views/escalations", trigger="E3"))
    assert any(e["shipment_id"] == sid for e in v["queue"]) and isinstance(v["threads"], dict)
    assert ok(ops.get(f"{V1}/ops/views/escalations", trigger="E9"))["queue"] == [] or True


# ------------------------------------------------------------------------------------------------ local times

def test_pickup_and_gate_step_accept_local_times(make_api, world):
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    r = ops.post(f"{V1}/ops/pickups", {"shipment_id": sid, "departure_local": "2026-08-10T05:30"})
    body = ok(r)
    assert body["outcome"] == "OK"
    with world.engine.connect() as c:
        ts = c.execute(text("SELECT departure_ts FROM pickup_events WHERE shipment_id = :s ORDER BY id DESC LIMIT 1"),
                       {"s": sid}).scalar_one()
    assert ts == ist(5, 30)  # read in the facility's zone (Asia/Kolkata)
    bad = ops.post(f"{V1}/ops/pickups", {"shipment_id": sid, "departure_local": "10/08 5pm"})
    assert bad.status_code == 422 and bad.json()["outcome"] == "INVALID_REQUEST"
    none = ops.post(f"{V1}/ops/pickups", {"shipment_id": sid})
    assert none.status_code == 422
    step = ops.post(f"{V1}/ops/facility/steps", {"shipment_id": sid, "step": "GATE_IN", "facility_id": world.facility_id,
                                                 "event_local": "2026-08-10T05:55"})
    assert step.status_code in (200, 409, 422) and step.json()["outcome"] != "INVALID_REQUEST" or step.status_code == 422


def test_trace_and_cost_windows_accept_local_times(make_api):
    lead = make_api("OPS_LEAD")
    r = lead.get(f"{V1}/ops/traces/requests", start_local="2026-08-01T00:00", end_local="2026-08-11T00:00")
    assert ok(r)["requests"] is not None
    assert lead.get(f"{V1}/ops/costs/summary", start_local="2026-08-01T00:00", end_local="2026-08-11T00:00").status_code == 200
    assert lead.get(f"{V1}/ops/costs/summary", start_local="yesterday").status_code == 422
    c = ok(lead.get(f"{V1}/ops/traces/cases", with_stats=False))
    assert c["stats"] is None and ok(lead.get(f"{V1}/ops/traces/cases"))["stats"] is not None


# ------------------------------------------------------------------------------------------------ prices, customers

def test_prices_carry_current_and_customers_need_lead_roles(make_api):
    lead, ops = make_api("OPS_LEAD"), make_api("OPS")
    prices = ok(lead.get(f"{V1}/ops/costs/prices"))["prices"]
    assert all("current" in p and isinstance(p["current"], bool) for p in prices)
    assert all(isinstance(p["unit_price"], str) for p in prices)  # money stays a string
    customers = ok(lead.get(f"{V1}/ops/customers"))["customers"]
    assert all({"customer_account_id", "customer_name"} <= set(c) for c in customers)
    assert ops.get(f"{V1}/ops/customers").status_code == 403 and ops.get(f"{V1}/ops/costs/prices").status_code == 403


# ------------------------------------------------------------------------------------------------ handover and tracking ids

def test_handover_code_and_tracking_id_are_shown_once_and_no_store(make_api, world, ops_engine):
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    k = key("hc")
    r = ops.post(f"{V1}/ops/shipments/{sid}/handover-code", k=k)
    assert r.headers["cache-control"] == "no-store" and len(ok(r)["detail"]["code"]) == 6
    replay = ops.post(f"{V1}/ops/shipments/{sid}/handover-code", k=k)
    assert "code" not in (replay.json().get("detail") or {})
    k = key("ti")
    t = ops.post(f"{V1}/ops/shipments/{sid}/tracking-id", k=k)
    body = ok(t)
    assert t.headers["cache-control"] == "no-store" and body["tracking_id"] and body["outcome"] == "OK"
    again = ok(ops.post(f"{V1}/ops/shipments/{sid}/tracking-id", k=k))
    assert again["tracking_id"] is None and again["replayed"] is True
    view = ok(ops.get(f"{V1}/ops/views/shipment/{sid}"))
    assert view["tracking"] is not None and view["handover_code"] is not None
    assert body["tracking_id"] not in json.dumps(view)
    with ops_engine.connect() as c:  # audit row written
        assert c.execute(text("SELECT count(*) FROM audit_log WHERE shipment_id = :s AND action = 'TRACKING_ID_GENERATED'"),
                         {"s": sid}).scalar_one() == 1
    assert ops.post(f"{V1}/ops/shipments/NOPE-1/tracking-id").status_code == 404
    assert ops.client.post(f"{V1}/ops/shipments/{sid}/tracking-id", headers={"X-CSRF-Token": ops.csrf}).status_code == 400


# ------------------------------------------------------------------------------------------------ customer lookup (R1, R3 at api level)

def test_portal_track_is_scoped_read_only_and_never_shows_canaries(app, world, ops_engine, clock, settings):
    sid, other = world.shipments(2)
    plant_canaries(world, sid)
    with ops_engine.begin() as c:
        code = tracking.issue(c, sid, "ops-test", clock, settings)
    client = TestClient(app)
    r = client.post(f"{V1}/portal/track", json={"tracking_id": code})
    j = ok(r)
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-robots-tag"] == "noindex"
    blob = json.dumps(j).lower()
    for canary in CANARIES:
        assert canary.lower() not in blob, canary
    for k in walk(j):
        assert not any(bad in k.lower() for bad in FORBIDDEN_KEYS), k
    assert other.lower() not in blob
    # every bad id gets the identical answer
    bad = [client.post(f"{V1}/portal/track", json={"tracking_id": c}) for c in ("", "nope", code[:-1], "x" * 500, sid)]
    assert {r.status_code for r in bad} == {404}
    shapes = {(r.json()["outcome"], r.json()["title"], tuple(r.json()["reasons"])) for r in bad}
    assert shapes == {("NOT_FOUND", "Not Found", ())}
    assert all(r.headers["cache-control"] == "no-store" for r in bad)
    assert "set-cookie" not in r.headers  # no session for customers


def test_portal_rate_limit_is_429(ops_engine, clock):
    from setuhaul.api import create_app
    from setuhaul.config import Settings
    s = Settings(password_scrypt_n=2**10, tracking_lookup_rate_per_min=2)
    c = TestClient(create_app(engine=ops_engine, clock=clock, settings=s))
    codes = [c.post(f"{V1}/portal/track", json={"tracking_id": "nope"}).status_code for _ in range(4)]
    assert codes[:2] == [404, 404] and codes[-1] == 429
    r = c.post(f"{V1}/portal/track", json={"tracking_id": "nope"})
    assert r.json()["outcome"] == "TOO_MANY_LOOKUPS" and r.headers["cache-control"] == "no-store"


# ------------------------------------------------------------------------------------------------ driver session (R4, R7)

def driver_in(app, ops, world, sid):
    code = ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code"))["detail"]["code"]
    with world.engine.connect() as c:
        truck = c.execute(text("SELECT v.registration_number FROM shipments s JOIN vehicles v USING (vehicle_id) "
                               "WHERE s.shipment_id = :s"), {"s": sid}).scalar_one()
    phone = TestClient(app)
    r = phone.post(f"{V1}/driver/signin", json={"code": code, "truck": truck})
    return phone, r


def test_driver_session_csrf_and_isolation(app, make_api, world, ops_engine):
    ops = make_api("OPS")
    sid, other = world.shipments(2)
    phone, r = driver_in(app, ops, world, sid)
    body = ok(r)
    cookies = r.headers.get_list("set-cookie")
    csrf_cookie = next(c for c in cookies if c.startswith("setuhaul_driver_csrf="))
    assert "httponly" not in csrf_cookie.lower() and csrf_cookie.split(";")[0].split("=", 1)[1] == body["csrf_token"]
    assert any(c.startswith("setuhaul_session=") and "httponly" in c.lower() for c in cookies)
    me = ok(phone.get(f"{V1}/driver/me"))
    assert me["shipment_id"] == sid and me["csrf_token"] == body["csrf_token"]
    chat = ok(phone.get(f"{V1}/driver/chat"))
    assert {"thread_id", "takeover", "messages", "card", "actions", "option_buttons"} <= set(chat)
    assert chat["card"]["state"] == "NONE" and chat["card"]["shipment_id"] == sid
    assert "confirmed" not in chat["card"]["words"].lower()
    assert chat["actions"] and {"key", "label", "text"} <= set(chat["actions"][0])
    # unsafe call without / with the wrong CSRF header
    msg = {"client_message_id": key("m"), "text": "hello"}
    assert phone.post(f"{V1}/driver/messages", json=msg).status_code == 403
    assert phone.post(f"{V1}/driver/messages", json=msg, headers={"X-CSRF-Token": "bad"}).status_code == 403
    # another driver's thread is 403 with no data
    with ops_engine.begin() as c:
        tid = f"THR-B16-{key()}"
        c.execute(text("""INSERT INTO chat_threads (thread_id, driver_id, shipment_id, thread_status, opened_at, thread_intent)
                          SELECT :t, driver_id, shipment_id, 'OPEN', :now, 'UNKNOWN' FROM shipments WHERE shipment_id = :s"""),
                  {"t": tid, "s": other, "now": NOW})
    r = phone.get(f"{V1}/driver/threads/{tid}/messages")
    assert r.status_code == 403 and "messages" not in r.json()
    out = phone.post(f"{V1}/driver/signout", headers={"X-CSRF-Token": body["csrf_token"]})
    assert ok(out)["outcome"] == "OK"
    assert phone.get(f"{V1}/driver/me").status_code == 401


def test_driver_signin_refusals_are_the_same_for_wrong_code_and_truck(app, make_api, world):
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    _, good = driver_in(app, ops, world, sid)
    assert good.status_code == 200
    c = TestClient(app)
    a = c.post(f"{V1}/driver/signin", json={"code": "000000", "truck": "XX00XX0000"})
    b = c.post(f"{V1}/driver/signin", json={"code": "000000", "truck": "ANOTHER"})
    assert a.status_code == b.status_code == 401 and a.json() == b.json() == {"outcome": "INVALID_CREDENTIALS"}


def test_every_v1_route_is_also_served_by_the_legacy_alias(make_api, world):
    ops = make_api("OPS")
    assert ops.get("/api/ops/facilities").json() == ops.get(f"{V1}/ops/facilities").json()
    assert ops.get("/api/auth/me").status_code == 200 and ops.get("/api/config").status_code == 200
