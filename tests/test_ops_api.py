"""B7a ops API contract tests: auth (401 / 403 / CSRF), every command (happy path + refusal codes + HTTP status),
and the read models. Real PostgreSQL, FakeClock, signed-in TestClient."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.auth import hash_password, verify_password
from setuhaul.capacity import DRIVER, Actor
from setuhaul.escalations import raise_escalation
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import NOW, PASSWORD, ist, key

OPS_ACTOR = Actor("OPS", "ops-fixture")


def at(value: str) -> datetime:
    """The API returns UTC ISO strings; parse them for comparison with IST fixtures."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# ------------------------------------------------------------------------------------------------ helpers

def driver_actor(world, sid):
    return Actor(DRIVER, world.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"])


def requested(world, clock, settings, sid, hour=9, dock=0, with_end=True):
    """A REQUESTED booking (what a driver's chat request produces), created through the capacity service."""
    a = driver_actor(world, sid)
    h = cap.hold_window(world.engine, clock, settings, actor=a, idempotency_key=key("h"), shipment_id=sid,
                        **world.window_kwargs(hour, with_end=with_end))
    assert h.outcome == "HELD", h
    r = cap.request_booking(world.engine, clock, settings, actor=a, idempotency_key=key("r"), claim_id=h.claim_id)
    assert r.outcome == "REQUESTED", r
    return r.claim_id


def booked(world, clock, settings, sid, hour=9, dock=0):
    r = cap.book_initial(world.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("b"), shipment_id=sid,
                         start_slot_id=world.slot(dock, hour))
    assert r.outcome == "CONFIRMED", r
    return r.claim_id


def claim_status(world, claim_id):
    return world.claim(claim_id)["status"]


# ------------------------------------------------------------------------------------------------ auth

OPS_ONLY_POSTS = [
    "/api/ops/imports/planning", "/api/ops/imports/carrier", "/api/ops/slots/generate",
    "/api/ops/bookings/book-initial", "/api/ops/bookings/x/confirm", "/api/ops/bookings/x/reject",
    "/api/ops/bookings/x/assign-dock", "/api/ops/bookings/x/reroute", "/api/ops/bookings/x/cancel", "/api/ops/priority/reschedule",
    "/api/ops/pickups", "/api/ops/escalations/x/take", "/api/ops/escalations/x/resolve",
]
OPS_ONLY_GETS = ["/api/ops/approval-queue", "/api/ops/escalations", "/api/ops/timeline?facility_id=F",
                 "/api/ops/priority/S/proposals"]
STAFF_OK_GETS = ["/api/ops/board", "/api/ops/facility/F/gate", "/api/ops/facility/find?q=ab"]
STAFF_OK_POSTS = ["/api/ops/facility/steps", "/api/ops/facility/steps/undo", "/api/ops/facility/unexpected-truck"]


@pytest.mark.parametrize("path", OPS_ONLY_GETS + STAFF_OK_GETS + ["/api/auth/me"])
def test_anonymous_get_is_401(app, path):
    from fastapi.testclient import TestClient
    assert TestClient(app).get(path).status_code == 401


@pytest.mark.parametrize("path", OPS_ONLY_POSTS + STAFF_OK_POSTS + ["/api/auth/logout"])
def test_anonymous_post_is_401(app, path):
    from fastapi.testclient import TestClient
    r = TestClient(app).post(path, json={}, headers={"Idempotency-Key": "k-anon-1"})
    assert r.status_code == 401


@pytest.mark.parametrize("path", OPS_ONLY_POSTS)
def test_staff_on_ops_command_is_403(make_api, world, path):
    staff = make_api("STAFF", world.facility_id)
    r = staff.post(path, {})
    assert r.status_code == 403 and r.json()["detail"]["outcome"] == "FORBIDDEN"


@pytest.mark.parametrize("path", OPS_ONLY_GETS)
def test_staff_on_ops_read_is_403(make_api, world, path):
    assert make_api("STAFF", world.facility_id).get(path).status_code == 403


def test_staff_sees_only_own_facility(make_api, world, make_world):
    other = make_world()
    staff = make_api("STAFF", world.facility_id)
    assert staff.get(f"/api/ops/facility/{world.facility_id}/gate").status_code == 200
    r = staff.get(f"/api/ops/facility/{other.facility_id}/gate")
    assert r.status_code == 403 and r.json()["detail"]["outcome"] == "NOT_YOUR_FACILITY"
    sid = world.shipments(1)[0]
    rows = staff.get("/api/ops/board").json()
    assert rows and {r["facility_id"] for r in rows} <= {world.facility_id}
    assert sid in {r["shipment_id"] for r in rows}
    assert staff.get("/api/ops/board", facility_id=other.facility_id).status_code == 403


def test_login_logout_and_bad_credentials(make_api):
    api = make_api("OPS", login=False)
    assert api.login("wrong-password").status_code == 401
    assert api.client.post("/api/auth/login", json={"username": "nobody", "password": "x" * 10}).status_code == 401
    assert api.login().status_code == 200
    me = api.get("/api/auth/me").json()
    assert me["role"] == "OPS" and "password" not in str(me)
    assert api.post("/api/auth/logout").status_code == 200
    assert api.get("/api/auth/me").status_code == 401


def test_csrf_token_required_on_unsafe_methods(ops, world):
    sid = world.shipments(1)[0]
    body = {"shipment_id": sid, "start_slot_id": world.slot(0, 9)}
    assert ops.post("/api/ops/bookings/book-initial", body, csrf=False).status_code == 403
    assert ops.post("/api/ops/bookings/book-initial", body, csrf=False,
                    headers={"X-CSRF-Token": "forged"}).json()["detail"]["outcome"] == "CSRF_FAILED"
    assert ops.post("/api/ops/bookings/book-initial", body).status_code == 200


def test_idempotency_key_is_required(ops, world):
    sid = world.shipments(1)[0]
    r = ops.client.post("/api/ops/bookings/book-initial", json={"shipment_id": sid, "start_slot_id": world.slot(0, 9)},
                        headers={"X-CSRF-Token": ops.csrf})
    assert r.status_code == 400 and r.json()["detail"]["outcome"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_inactive_user_is_signed_out(ops, ops_engine):
    with ops_engine.begin() as c:
        c.execute(text("UPDATE ops_users SET active_flag = false WHERE user_id = :u"), {"u": ops.user.user_id})
    assert ops.get("/api/auth/me").status_code == 401


def test_passwords_are_salted_scrypt_hashes():
    a, b = hash_password("a-long-password", n=2**10), hash_password("a-long-password", n=2**10)
    assert a != b and a.startswith("scrypt$") and "a-long-password" not in a
    assert verify_password("a-long-password", a) and not verify_password("a-long-passwore", a)
    assert not verify_password("anything", None) and not verify_password("anything", "garbage")
    with pytest.raises(ValueError):
        hash_password("short")


def test_cli_create_user(test_url, ops_engine, capsys):
    from setuhaul.cli import main
    url = ops_engine.url.render_as_string(hide_password=False)
    name = f"cli-{int(NOW.timestamp())}-{key()}"
    assert main(["create-user", "--url", url, "--username", name, "--role", "OPS_LEAD", "--password", PASSWORD]) == 0
    assert "created user" in capsys.readouterr().out
    assert main(["create-user", "--url", url, "--username", name, "--role", "OPS", "--password", PASSWORD]) == 2
    assert main(["create-user", "--url", url, "--username", name + "x", "--role", "STAFF", "--password", PASSWORD]) == 2


def _mk_user(ops_engine, clock, tag):
    from setuhaul.auth import create_user
    with ops_engine.begin() as c:
        return create_user(c, clock, username=f"sp-{tag}-{key()}", password=PASSWORD, role="OPS")


def test_set_password_changes_hash_revokes_sessions_clears_lockout_and_audits(ops_engine, clock):
    from setuhaul.auth import (authenticate, create_session, record_login_attempt, session_user, set_password)
    u, other = _mk_user(ops_engine, clock, "a"), _mk_user(ops_engine, clock, "b")
    new = "brand-new-secret-9"
    with ops_engine.begin() as c:
        mine = create_session(c, clock, u.user_id, 60)
        theirs = create_session(c, clock, other.user_id, 60)
        for _ in range(3):
            record_login_attempt(c, clock, u.username, "1.2.3.4", False)
        record_login_attempt(c, clock, other.username, "1.2.3.4", False)
        old_hash = c.execute(text("SELECT password_hash FROM ops_users WHERE user_id = :i"), {"i": u.user_id}).scalar_one()
    with ops_engine.begin() as c:
        got = set_password(c, clock, username=u.username.upper(), password=new)
    assert got.user_id == u.user_id
    with ops_engine.connect() as c:
        assert authenticate(c, u.username, PASSWORD) is None
        assert authenticate(c, u.username, new).user_id == u.user_id
        assert session_user(c, clock, mine) is None
        assert session_user(c, clock, theirs).user_id == other.user_id
        n = lambda name: c.execute(text("SELECT count(*) FROM login_attempts WHERE username = :u"), {"u": name}).scalar_one()
        assert n(u.username) == 0 and n(other.username) == 1
        new_hash = c.execute(text("SELECT password_hash FROM ops_users WHERE user_id = :i"), {"i": u.user_id}).scalar_one()
        audit = c.execute(text("SELECT * FROM audit_log WHERE action = 'PASSWORD_SET' AND entity_id = :e"),
                          {"e": str(u.user_id)}).mappings().all()
    assert new_hash != old_hash and len(audit) == 1
    dump = str(dict(audit[0]))
    assert new not in dump and new_hash not in dump and old_hash not in dump and PASSWORD not in dump


def test_set_password_unknown_user_raises(ops_engine, clock):
    from setuhaul.auth import set_password
    with pytest.raises(ValueError, match="no such user"), ops_engine.begin() as c:
        set_password(c, clock, username="nobody-here-xyz", password=PASSWORD)


def test_cli_set_password(ops_engine, clock, monkeypatch, capsys):
    from setuhaul.auth import authenticate
    from setuhaul.cli import main
    u = _mk_user(ops_engine, clock, "cli")
    url = ops_engine.url.render_as_string(hide_password=False)
    monkeypatch.setenv("SETUHAUL_USER_PASSWORD", "env-supplied-secret")
    assert main(["set-password", "--url", url, "--username", u.username]) == 0
    out = capsys.readouterr().out
    assert f"password updated for {u.username} (OPS)" in out and "env-supplied-secret" not in out
    with ops_engine.connect() as c:
        assert authenticate(c, u.username, "env-supplied-secret") is not None
    assert main(["set-password", "--url", url, "--username", "nobody-here-xyz"]) == 2
    assert "error:" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------ bookings

def test_book_initial_happy_refusals_and_replay(ops, world, clock, settings):
    a, b, bad = world.shipments(3)
    world.invalidate(bad)
    body = {"shipment_id": a, "start_slot_id": world.slot(0, 9)}
    r = ops.post("/api/ops/bookings/book-initial", body, k="book-1")
    assert r.status_code == 200 and r.json()["outcome"] == "CONFIRMED" and r.json()["slot_count"] >= 1
    assert at(r.json()["window_start"]) == ist(9, 0)
    again = ops.post("/api/ops/bookings/book-initial", body, k="book-1")
    assert again.status_code == 200 and again.json()["replayed"] is True
    reused = ops.post("/api/ops/bookings/book-initial", {**body, "shipment_id": b}, k="book-1")
    assert reused.status_code == 409 and reused.json()["outcome"] == "IDEMPOTENCY_KEY_REUSED"
    assert ops.post("/api/ops/bookings/book-initial", body).json()["outcome"] == "ALREADY_BOOKED"
    assert ops.post("/api/ops/bookings/book-initial", {"shipment_id": b, "start_slot_id": world.slot(0, 9)}
                    ).status_code == 409  # slot taken
    r = ops.post("/api/ops/bookings/book-initial", {"shipment_id": bad, "start_slot_id": world.slot(0, 11)})
    assert r.status_code == 422 and r.json()["outcome"] == "ORDER_NOT_BOOKABLE"
    r = ops.post("/api/ops/bookings/book-initial", {"shipment_id": "NOPE", "start_slot_id": world.slot(0, 11)})
    assert r.status_code == 422 and "SHIPMENT_NOT_FOUND" in r.json()["reasons"]
    assert world.count("capacity_claims", "shipment_id = :s AND status = 'CONFIRMED'", s=bad) == 0


def test_confirm_reject_and_assign_dock(make_world, make_api, clock, settings):
    w = make_world(docks=2)
    ops = make_api("OPS")
    a, b, c, d = w.shipments(4)
    ca, cb, cc = (requested(w, clock, settings, s, hour=h) for s, h in ((a, 9), (b, 10), (c, 11)))
    r = ops.post(f"/api/ops/bookings/{ca}/confirm", {})
    assert r.status_code == 200 and r.json()["outcome"] == "CONFIRMED" and claim_status(w, ca) == "CONFIRMED"
    assert ops.post(f"/api/ops/bookings/{ca}/confirm", {}).status_code == 409  # no longer REQUESTED
    assert ops.post(f"/api/ops/bookings/{ca}/confirm", {}).json()["outcome"] == "INVALID_STATE"
    assert ops.post("/api/ops/bookings/not-a-claim/confirm", {}).status_code == 404
    # confirm on another dock (dock 2, same hour) through the target
    r = ops.post(f"/api/ops/bookings/{cb}/confirm", {"target_start_slot_id": w.slot(1, 10)})
    assert r.status_code == 200 and r.json()["dock_code"] == "D2"
    # reject needs a reason
    assert ops.post(f"/api/ops/bookings/{cc}/reject", {"reason": "  "}).status_code == 422
    r = ops.post(f"/api/ops/bookings/{cc}/reject", {"reason": "No capacity"})
    assert r.status_code == 200 and r.json()["outcome"] == "REJECTED" and claim_status(w, cc) == "REJECTED"
    # assign dock to a CONFIRMED booking = reassign (reason required), taken target -> 409 nothing changed
    r = ops.post(f"/api/ops/bookings/{ca}/assign-dock", {"target_start_slot_id": w.slot(1, 9), "reason": "closer"})
    assert r.status_code == 200 and r.json()["dock_code"] == "D2"
    taken = ops.post(f"/api/ops/bookings/{ca}/assign-dock", {"target_start_slot_id": w.slot(1, 10), "reason": "x"})
    assert taken.status_code == 409 and w.claim(ca)["slot_id"] == w.slot(1, 9)
    assert ops.post(f"/api/ops/bookings/{ca}/assign-dock", {"target_start_slot_id": w.slot(0, 12), "reason": " "}
                    ).status_code == 422
    # assign dock on a REQUESTED claim confirms it on the target
    cd = requested(w, clock, settings, d, hour=13)
    r = ops.post(f"/api/ops/bookings/{cd}/assign-dock", {"target_start_slot_id": w.slot(1, 13), "reason": "ok"})
    assert r.status_code == 200 and r.json()["status"] == "CONFIRMED" and r.json()["dock_code"] == "D2"
    assert w.count("usage_events", "unit = 'OPS_MINUTES' AND shipment_id = ANY(:s)", s=[a, b, c]) == 3


def _active_slots(w, sid):
    with w.engine.connect() as c:
        return sorted(r[0] for r in c.execute(text(
            "SELECT slot_id FROM capacity_claims WHERE shipment_id = :s AND status IN ('REQUESTED','CONFIRMED','IN_PROGRESS')"),
            {"s": sid}))


def _run_booking(w, clock, settings, sid, hour, count, dock=0):
    r = cap.book_initial(w.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("run"), shipment_id=sid,
                         start_slot_id=w.slot(dock, hour), slot_count=count)
    assert r.outcome == "CONFIRMED" and r.slot_count == count, r
    return r.claim_id


def test_ops_cancel_booking_frees_every_slot_and_audits(make_world, make_api, clock, settings):
    w = make_world(docks=1)
    ops = make_api("OPS")
    a, b = w.shipments(2)
    cid = _run_booking(w, clock, settings, a, 9, 2)
    assert len(_active_slots(w, a)) == 2
    assert ops.post(f"/api/ops/bookings/{cid}/cancel", {}).status_code == 422          # reason is required
    assert ops.post(f"/api/ops/bookings/{cid}/cancel", {"reason": "   "}).status_code == 422
    assert len(_active_slots(w, a)) == 2
    k = key("cancel")
    r = ops.post(f"/api/ops/bookings/{cid}/cancel", {"reason": "Customer postponed"}, k=k)
    assert r.status_code == 200 and r.json()["outcome"] == "CANCELLED", r.text
    assert _active_slots(w, a) == []                                                   # every slot of the run freed
    assert w.count("capacity_claims", "booking_ref = CAST(:c AS uuid) AND status = 'CANCELLED'", c=cid) == 2
    assert w.one("SELECT appointment_status FROM appointments WHERE shipment_id = :s", s=a)["appointment_status"] == "CANCELLED"
    assert w.count("audit_log", "entity_id = :c AND action = 'BOOKING_CANCELLED_BY_OPS' AND reason = 'Customer postponed'", c=cid) == 1
    again = ops.post(f"/api/ops/bookings/{cid}/cancel", {"reason": "Customer postponed"}, k=k)  # same key: replay
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert w.count("audit_log", "entity_id = :c AND action = 'BOOKING_CANCELLED_BY_OPS'", c=cid) == 1
    # the freed run can be booked by another load at once
    r = ops.post("/api/ops/bookings/book-initial", {"shipment_id": b, "start_slot_id": w.slot(0, 9), "slot_count": 2})
    assert r.status_code == 200
    # a second cancel with a new key finds nothing cancellable
    assert ops.post(f"/api/ops/bookings/{cid}/cancel", {"reason": "again"}).status_code == 409
    assert ops.post("/api/ops/bookings/not-a-claim/cancel", {"reason": "x"}).status_code == 404


def test_ops_cancel_refused_when_unloading_or_completed(make_world, make_api, clock, settings):
    w = make_world(docks=1)
    ops = make_api("OPS")
    a = w.shipments(1)[0]
    cid = _run_booking(w, clock, settings, a, 9, 2)
    assert cap.start_unloading(w.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("s"), claim_id=cid).outcome == "IN_PROGRESS"
    r = ops.post(f"/api/ops/bookings/{cid}/cancel", {"reason": "too late"})
    assert r.status_code == 409 and r.json()["outcome"] == "INVALID_STATE" and r.json()["reasons"] == ["BOOKING_IN_PROGRESS"]
    assert len(_active_slots(w, a)) == 2 and claim_status(w, cid) == "IN_PROGRESS"
    assert cap.complete(w.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("c"), claim_id=cid).outcome == "COMPLETED"
    r = ops.post(f"/api/ops/bookings/{cid}/cancel", {"reason": "too late"})
    assert r.status_code == 409 and r.json()["reasons"] == ["BOOKING_COMPLETED"]
    assert claim_status(w, cid) == "COMPLETED"


def test_ops_cancel_is_ops_only(make_world, make_api, clock, settings):
    w = make_world(docks=1)
    a = w.shipments(1)[0]
    cid = booked(w, clock, settings, a)
    assert make_api("STAFF", w.facility_id).post(f"/api/ops/bookings/{cid}/cancel", {"reason": "x"}).status_code == 403
    assert claim_status(w, cid) == "CONFIRMED"
    assert make_api("OPS_LEAD").post(f"/api/ops/bookings/{cid}/cancel", {"reason": "lead cancels"}).status_code == 200


def test_modify_swaps_whole_run_atomically(make_world, make_api, clock, settings):
    w = make_world(docks=2)
    ops = make_api("OPS")
    a, b = w.shipments(2)
    cid = _run_booking(w, clock, settings, a, 9, 2)
    old = _active_slots(w, a)
    # a taken target: refused, the old booking stays exactly as it was
    _run_booking(w, clock, settings, b, 13, 2, dock=1)
    k = key("mod")
    r = ops.post(f"/api/ops/bookings/{cid}/assign-dock",
                 {"target_start_slot_id": w.slot(1, 13), "reason": "Modified by ops", "slot_count": 2}, k=k)
    assert r.status_code == 409 and _active_slots(w, a) == old and claim_status(w, cid) == "CONFIRMED"
    # a run that does not exist (not enough contiguous slots) is refused the same way
    r = ops.post(f"/api/ops/bookings/{cid}/assign-dock",
                 {"target_start_slot_id": w.slot(1, 15), "reason": "too long", "slot_count": 24})
    assert r.status_code in (409, 422) and _active_slots(w, a) == old
    # a free target: the whole old run moves to the new run in one go (same booking id, no gap)
    k2 = key("mod2")
    body = {"target_start_slot_id": w.slot(1, 15), "reason": "Modified by ops", "slot_count": 3}
    r = ops.post(f"/api/ops/bookings/{cid}/assign-dock", body, k=k2)
    assert r.status_code == 200 and r.json()["outcome"] == "CONFIRMED", r.text
    new = _active_slots(w, a)
    assert len(new) == 3 and not set(new) & set(old) and claim_status(w, cid) == "CONFIRMED"
    assert w.count("capacity_claims", "shipment_id = :s AND status IN ('REQUESTED','CONFIRMED')", s=a) == 3
    assert w.count("appointments", "shipment_id = :s AND is_current AND appointment_status = 'CONFIRMED'", s=a) == 1
    assert w.count("outbox", "aggregate_id = :c AND event_type = 'BOOKING_MOVED'", c=cid) == 1
    # replay with the same key: same answer, nothing moves again
    r = ops.post(f"/api/ops/bookings/{cid}/assign-dock", body, k=k2)
    assert r.status_code == 200 and r.json()["replayed"] is True and _active_slots(w, a) == new
    # the old run is free for someone else
    c = w.shipments(1)[0]
    assert ops.post("/api/ops/bookings/book-initial", {"shipment_id": c, "start_slot_id": w.slot(0, 9), "slot_count": 2}).status_code == 200


def test_reroute_to_another_facility(make_world, make_api, clock, settings):
    w, other = make_world(docks=1), make_world(docks=1)
    ops = make_api("OPS")
    (sid,) = w.shipments(1)
    cid = booked(w, clock, settings, sid, hour=9)
    r = ops.post(f"/api/ops/bookings/{cid}/reroute", {"target_start_slot_id": other.slot(0, 10), "reason": "diverted"})
    assert r.status_code == 200 and r.json()["facility_id"] == other.facility_id
    assert r.json()["detail"]["rerouted"] is True
    assert w.one("SELECT destination_facility_id FROM shipments WHERE shipment_id = :s", s=sid)[
        "destination_facility_id"] == other.facility_id


def test_manual_pickup_mark(ops, world):
    ok, mismatch = world.shipments(2)
    with world.engine.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'ASSIGNED', actual_departure_ts = NULL "
                       "WHERE shipment_id = ANY(:s)"), {"s": [ok, mismatch]})
    ts = (NOW - timedelta(hours=1)).isoformat()
    r = ops.post("/api/ops/pickups", {"shipment_id": ok, "departure_ts": ts})
    assert r.status_code == 200 and r.json()["detail"]["pickup_outcome"] == "ACCEPTED"
    row = world.one("SELECT source, recorded_by FROM pickup_events WHERE shipment_id = :s", s=ok)
    assert row["source"] == "OPS_MANUAL" and row["recorded_by"] == str(ops.user.user_id)
    assert world.one("SELECT current_status FROM shipments WHERE shipment_id = :s", s=ok)["current_status"] == "IN_TRANSIT"
    r = ops.post("/api/ops/pickups", {"shipment_id": mismatch, "departure_ts": ts, "reported_order_reference": "ORD-WRONG"})
    assert r.status_code == 200 and r.json()["detail"]["pickup_outcome"] == "ORDER_MISMATCH"
    assert r.json()["detail"]["escalation_id"]
    assert ops.post("/api/ops/pickups", {"shipment_id": "NOPE", "departure_ts": ts}).status_code == 404
    assert ops.post("/api/ops/pickups", {"shipment_id": ok, "departure_ts": "2026-08-10T05:00:00"}).status_code == 422  # naive time


# ------------------------------------------------------------------------------------------------ priority

def priority_scene(world, clock, settings, n_hour=9):
    n, p = world.shipments(2)
    with world.engine.begin() as c:
        c.execute(text("UPDATE shipments SET priority_code = 'CRITICAL' WHERE shipment_id = :s"), {"s": p})
    return n, p, booked(world, clock, settings, n, hour=n_hour)


def test_priority_reschedule_and_proposals(make_world, make_api, clock, settings):
    w = make_world(docks=1, hours=range(8, 14))
    ops = make_api("OPS")
    n, p, n_claim = priority_scene(w, clock, settings)
    prop = ops.get(f"/api/ops/priority/{p}/proposals")
    assert prop.status_code == 200
    cands = prop.json()["candidates"]
    assert [c["shipment_id"] for c in cands] == [n] and cands[0]["alternative"]["start_slot_id"]
    r = ops.post("/api/ops/priority/reschedule", {
        "priority_shipment_id": p, "moved_claim_id": n_claim,
        "alternative_slot_id": cands[0]["alternative"]["start_slot_id"]})
    assert r.status_code == 200 and r.json()["outcome"] == "RESCHEDULED" and r.json()["shipment_id"] == p
    assert w.count("capacity_claims", "shipment_id = :s AND status = 'CONFIRMED'", s=p) >= 1
    assert w.count("capacity_claims", "shipment_id = :s AND status = 'CONFIRMED'", s=n) >= 1
    assert ops.get("/api/ops/priority/NOPE/proposals").status_code == 404


def test_priority_reschedule_refusals(make_world, make_api, clock, settings):
    w = make_world(docks=1, hours=range(7, 14))
    ops = make_api("OPS")
    n, p, n_claim = priority_scene(w, clock, settings, n_hour=7)  # starts in 60 min: needs a reason
    clock.set(ist(6, 30))
    alt = w.slot(0, 10)
    body = {"priority_shipment_id": p, "moved_claim_id": n_claim, "alternative_slot_id": alt}
    r = ops.post("/api/ops/priority/reschedule", body)
    assert r.status_code == 422 and r.json()["outcome"] in ("REASON_REQUIRED", "NOT_ELIGIBLE")
    assert claim_status(w, n_claim) == "CONFIRMED"
    # the lower-priority load cannot displace the higher one
    r = ops.post("/api/ops/priority/reschedule", {"priority_shipment_id": n, "moved_claim_id": n_claim,
                                                  "alternative_slot_id": alt})
    assert r.status_code == 422 and r.json()["outcome"] == "NOT_ELIGIBLE"
    ok = ops.post("/api/ops/priority/reschedule", {**body, "reason": "Critical medical load"})
    assert ok.status_code == 200 and ok.json()["outcome"] == "RESCHEDULED"


# ------------------------------------------------------------------------------------------------ facility over HTTP

def test_facility_steps_over_http(make_world, make_api, clock, settings):
    w = make_world(docks=2)
    ops, staff = make_api("OPS"), make_api("STAFF", w.facility_id)
    other_staff = make_api("STAFF", make_world().facility_id)
    (sid,) = w.shipments(1)
    booked(w, clock, settings, sid, hour=9)
    clock.set(ist(9, 0))
    step = lambda who, name, **kw: who.post("/api/ops/facility/steps", {"shipment_id": sid, "step": name, **kw})  # noqa: E731
    assert step(staff, "DOCK_IN").status_code == 409
    assert step(staff, "DOCK_IN").json()["outcome"] == "OUT_OF_ORDER"
    r = step(staff, "GATE_IN")
    assert r.status_code == 200 and r.json()["shipment_status"] == "AT_GATE" and r.json()["next_step"] == "SEND_TO_DOCK"
    assert step(other_staff, "SEND_TO_DOCK").status_code == 403
    assert step(staff, "SEND_TO_DOCK", dock_id=w.dock_ids[1]).json()["outcome"] == "WRONG_DOCK_REASON_REQUIRED"
    assert step(staff, "SEND_TO_DOCK", dock_id=w.dock_ids[1]).status_code == 422
    assert step(staff, "SEND_TO_DOCK").status_code == 200
    r = step(ops, "DOCK_IN", event_ts=(ist(9, 0) - timedelta(minutes=1)).isoformat())
    assert r.status_code == 422 and r.json()["outcome"] == "LATE_TIME_INVALID"
    clock.advance(minutes=3)
    r = step(ops, "DOCK_IN", event_ts=ist(9, 2).isoformat())
    assert r.status_code == 422 and r.json()["outcome"] == "LATE_REASON_REQUIRED"
    r = step(ops, "DOCK_IN", event_ts=ist(9, 2).isoformat(), late_reason="tablet offline")
    assert r.status_code == 200 and r.json()["is_late_entry"] is True and r.json()["claim_status"] == "IN_PROGRESS"
    undo = lambda who: who.post("/api/ops/facility/steps/undo", {"shipment_id": sid})  # noqa: E731
    assert undo(staff).status_code == 403 and undo(staff).json()["outcome"] == "UNDO_NOT_ALLOWED"  # ops recorded it
    assert undo(ops).json()["outcome"] == "UNDONE" and w.one(
        "SELECT status FROM capacity_claims WHERE shipment_id = :s AND run_index = 0", s=sid)["status"] == "CONFIRMED"
    clock.advance(minutes=settings.undo_window_min + 1)
    r = undo(ops)  # the latest step is now SEND_TO_DOCK, recorded long ago
    assert r.status_code == 409 and r.json()["outcome"] == "UNDO_WINDOW_PASSED"
    assert ops.post("/api/ops/facility/steps", {"shipment_id": "NOPE", "step": "GATE_IN"}).status_code == 404
    assert step(ops, "FLY").status_code == 422


def test_unexpected_truck_over_http_and_find(make_world, make_api, clock, settings):
    w = make_world(docks=1)
    staff = make_api("STAFF", w.facility_id)
    (sid,) = w.shipments(1)
    clock.set(ist(9, 0))
    r = staff.post("/api/ops/facility/steps", {"shipment_id": sid, "step": "GATE_IN"})
    assert r.status_code == 200 and r.json()["outcome"] == "UNEXPECTED_TRUCK" and r.json()["escalation_id"]
    r = staff.post("/api/ops/facility/unexpected-truck",
                   {"facility_id": w.facility_id, "details": {"truck_registration": "RJ-99-9999"}})
    assert r.status_code == 200 and r.json()["detail"]["identity"] == {"truck_registration": "RJ-99-9999"}
    assert staff.post("/api/ops/facility/unexpected-truck", {"facility_id": "FAC-OTHER"}).status_code == 403
    found = staff.get("/api/ops/facility/find", q="REG-W", facility_id=w.facility_id)
    assert found.status_code == 200 and sid in {f["shipment_id"] for f in found.json()}
    assert staff.get("/api/ops/facility/find", q="x").json() == []


# ------------------------------------------------------------------------------------------------ escalations

def raise_one(world, code="E4", sid=None):
    with world.engine.begin() as c:
        return raise_escalation(c, FakeClock(NOW), trigger_code=code, trigger_detail="TEST", shipment_id=sid,
                                dedupe_key=f"B7TEST:{code}:{sid}:{key()}",
                                handoff={"summary_code": "TEST", "facts": {"k": 1}, "options_tried": []})


def test_escalation_take_and_resolve(make_api, world, clock, ops_engine):
    ops1, ops2 = make_api("OPS"), make_api("OPS")
    (sid,) = world.shipments(1)
    esc = raise_one(world, "E4", sid)
    clock.advance(minutes=42)
    queue = ops1.get("/api/ops/escalations", trigger_code="E4").json()
    mine = next(e for e in queue if e["escalation_id"] == esc)
    assert mine["status"] == "OPEN" and mine["handoff"]["facts"] == {"k": 1} and mine["age_min"] == 42.0
    r = ops1.post(f"/api/ops/escalations/{esc}/take", {})
    assert r.status_code == 200 and r.json()["detail"]["assigned_to"] == str(ops1.user.user_id)
    assert ops1.post(f"/api/ops/escalations/{esc}/take", {}).status_code == 200  # own item again: fine
    r = ops2.post(f"/api/ops/escalations/{esc}/take", {})
    assert r.status_code == 409 and r.json()["outcome"] == "ALREADY_TAKEN"
    assert ops1.get("/api/ops/escalations", status="IN_PROGRESS").json()[0]["assigned_to"] == str(ops1.user.user_id)
    assert ops1.post(f"/api/ops/escalations/{esc}/resolve", {"resolution_code": "bad code!"}).status_code == 422
    r = ops1.post(f"/api/ops/escalations/{esc}/resolve", {"resolution_code": "SENT_TO_PLANNING", "note": "called"})
    assert r.status_code == 200 and r.json()["detail"]["open_minutes"] == 42.0
    row = world.one("SELECT status, resolution, resolved_at FROM escalations WHERE escalation_id = :e", e=esc)
    assert row["status"] == "RESOLVED" and row["resolution"] == "SENT_TO_PLANNING" and row["resolved_at"] == clock.now()
    usage = world.one("SELECT quantity, unit, component FROM usage_events WHERE shipment_id = :s AND unit = 'OPS_MINUTES'", s=sid)
    assert float(usage["quantity"]) == 42.0
    assert ops1.post(f"/api/ops/escalations/{esc}/resolve", {"resolution_code": "X"}).status_code == 409
    assert ops1.post("/api/ops/escalations/nope/take", {}).status_code == 404
    assert esc not in {e["escalation_id"] for e in ops1.get("/api/ops/escalations").json()}


# ------------------------------------------------------------------------------------------------ imports / slots

def test_generate_slots_command(ops, make_api, world):
    r = ops.post("/api/ops/slots/generate", {"facility_id": world.facility_id, "from_date": "2026-09-01", "days": 1})
    assert r.status_code == 200 and r.json()["detail"]["created"] > 0
    again = ops.post("/api/ops/slots/generate", {"facility_id": world.facility_id, "from_date": "2026-09-01", "days": 1})
    assert again.json()["detail"]["created"] == 0
    assert ops.post("/api/ops/slots/generate", {"facility_id": "NOPE", "from_date": "2026-09-01", "days": 1}
                    ).status_code == 404
    assert ops.post("/api/ops/slots/generate", {"facility_id": world.facility_id, "from_date": "2026-09-01",
                                                "days": 99}).status_code == 422


def test_import_endpoints(ops, world):
    n = world.n
    order = {"shipment_id": f"IMP-{n}-1", "order_reference": f"IMPREF-{n}-1", "origin_name": "O", "origin_city": "Delhi",
             "destination_facility_id": world.facility_id, "customer_name": "Cust", "product_category": "GENERAL",
             "load_weight_kg": 9000, "required_dock_type": "STANDARD", "temperature_control_required": False,
             "priority_code": "NORMAL", "planned_departure_ts": "2026-08-10T01:00:00+05:30",
             "original_eta_ts": "2026-08-10T05:00:00+05:30", "expected_unload_min": 45}
    r = ops.post("/api/ops/imports/planning", {"orders": [order, {**order, "shipment_id": f"IMP-{n}-2", "order_reference": None}]})
    assert r.status_code == 200 and r.json()["created"] == 1 and r.json()["rejected"] == 1
    assert ops.post("/api/ops/imports/planning", {"orders": [{"shipment_id": "bad"}]}).status_code == 422
    r = ops.post("/api/ops/imports/carrier", {"assignments": [
        {"shipment_id": f"IMP-{n}-1", "carrier_id": world.carrier_id, "driver_id": "NOPE", "vehicle_id": "NOPE"}]})
    assert r.status_code == 200 and r.json()["rejected"] >= 0
    assert world.one("SELECT result FROM order_checks WHERE shipment_id = :s AND is_current", s=f"IMP-{n}-1")["result"] in (
        "VALID", "INVALID")


# ------------------------------------------------------------------------------------------------ read models

def test_board_rows(ops, world, clock, settings):
    ok, unbooked, bad = world.shipments(3)
    world.invalidate(bad)
    booked(world, clock, settings, ok, hour=9)
    rows = {r["shipment_id"]: r for r in ops.get("/api/ops/board", facility_id=world.facility_id).json()}
    assert set(rows) == {ok, unbooked, bad}
    r = rows[ok]
    assert r["booking_status"] == "CONFIRMED" and r["booking"]["dock_code"] == "D1" and r["booking"]["slot_count"] >= 1
    assert r["check"]["result"] == "VALID" and r["truck_registration"] and r["driver_name"] and r["eta"]["source"]
    assert r["pickup"]["planned_ts"] and "alerts" in r
    assert rows[unbooked]["alerts"] == ["VALID_NOT_BOOKED"] and rows[unbooked]["booking_status"] == "NOT_BOOKED"
    assert rows[bad]["check"]["result"] == "INVALID" and rows[bad]["check"]["reasons"] == ["DRIVER_MISSING_OR_INACTIVE"]
    assert "VALID_NOT_BOOKED" not in rows[bad]["alerts"]
    only = ops.get("/api/ops/board", facility_id=world.facility_id, alert="VALID_NOT_BOOKED").json()
    assert [r["shipment_id"] for r in only] == [unbooked]
    only = ops.get("/api/ops/board", facility_id=world.facility_id, status="CONFIRMED").json()
    assert [r["shipment_id"] for r in only] == [ok]
    with world.engine.begin() as c:
        c.execute(text("""INSERT INTO ops_alerts (alert_type, shipment_id, facility_id, raised_at, dedupe_key, details)
                          VALUES ('BOOKING_UNFIT', :s, :f, :t, :k, '{}')"""),
                  {"s": ok, "f": world.facility_id, "t": NOW, "k": key("unfit")})
    assert "BOOKING_UNFIT" in {r["shipment_id"]: r for r in ops.get("/api/ops/board", facility_id=world.facility_id).json()}[ok]["alerts"]


def test_approval_queue(ops, world, clock, settings, ops_engine):
    fresh, req, other = world.shipments(3)
    claim = requested(world, clock, settings, req, hour=9)
    clock.advance(minutes=settings.request_overdue_min + 5)
    q = ops.get("/api/ops/approval-queue", facility_id=world.facility_id).json()
    assert {x["shipment_id"] for x in q["book_first"]} == {fresh, other}
    first = next(x for x in q["book_first"] if x["shipment_id"] == fresh)
    assert first["options"] == []  # the list carries no slot searches; options are fetched per item
    got = ops.get(f"/api/ops/approval-queue/orders/{fresh}/options").json()["options"]
    assert got and got[0]["start_slot_id"] and len(got) <= settings.max_options_shown
    with ops_engine.connect() as c:  # same answer the old embedded field had
        from setuhaul.api.ops import to_plain
        from setuhaul.ops_views import slot_options
        old = to_plain(slot_options(c, fresh, clock.now(), settings))
    keys = ("start_slot_id", "slot_ids", "dock_id", "dock_code", "facility_id", "slot_count", "warnings", "fit_tier")
    assert [{k: o[k] for k in keys} for o in got] == [{k: o[k] for k in keys} for o in old]
    first = {**first, "options": got}
    assert first["kind"] == "BOOK_FIRST_SLOT" and first["overdue"] is True
    (r,) = q["requests"]
    assert r["claim_id"] == claim and r["overdue"] is True and r["waiting_min"] >= settings.request_overdue_min
    assert r["slot_ids"] == [world.slot(0, 9)] and r["alternatives"] == []
    alts = ops.get(f"/api/ops/approval-queue/requests/{claim}/alternatives").json()["options"]
    assert alts and all(world.slot(0, 9) not in a["slot_ids"] for a in alts)
    assert ops.get("/api/ops/approval-queue/requests/nope/alternatives").status_code == 404
    assert ops.get("/api/ops/approval-queue/orders/NOPE/options").status_code == 404
    # oldest first
    assert [x["waiting_min"] for x in q["book_first"]] == sorted((x["waiting_min"] for x in q["book_first"]), reverse=True)
    # the option can be booked straight away
    opt = first["options"][0]
    assert ops.post("/api/ops/bookings/book-initial", {"shipment_id": fresh, "start_slot_id": opt["start_slot_id"]}
                    ).status_code == 200
    q = ops.get("/api/ops/approval-queue", facility_id=world.facility_id).json()
    assert fresh not in {x["shipment_id"] for x in q["book_first"]}


def test_approval_queue_with_100_orders_runs_no_slot_search(ops, world, monkeypatch):
    """Load-test bug 1: the list call must never run slot_options (0.35 s CPU each)."""
    from setuhaul.ops_views import queues
    world.shipments(100)
    calls = []
    real = queues.slot_options
    monkeypatch.setattr(queues, "slot_options", lambda *a, **k: calls.append(1) or real(*a, **k))
    t0 = time.perf_counter()
    q = ops.get("/api/ops/approval-queue", facility_id=world.facility_id).json()
    took = time.perf_counter() - t0
    print(f"approval-queue, {len(q['book_first'])} orders: {took:.3f}s, slot_options calls: {len(calls)}")
    assert len(q["book_first"]) == 100 and calls == [] and took < 3.0
    assert all(x["options"] == [] for x in q["book_first"])
    # the per-item endpoint still searches (once, for that one order)
    one = ops.get(f"/api/ops/approval-queue/orders/{q['book_first'][0]['shipment_id']}/options")
    assert one.status_code == 200 and len(calls) == 0  # served through ops_views.slot_options, not the patched alias


def test_approval_queue_read_has_statement_timeout(ops, world, settings, monkeypatch):
    """A runaway query is cut off server-side (config ops_read_statement_timeout_ms) and answers 503, not a hang."""
    from setuhaul import ops_views
    monkeypatch.setattr(settings, "ops_read_statement_timeout_ms", 100)
    monkeypatch.setattr(ops_views, "approval_queue", lambda conn, *a, **k: conn.execute(text("SELECT pg_sleep(3)")))
    t0 = time.perf_counter()
    r = ops.get("/api/ops/approval-queue", facility_id=world.facility_id)
    assert r.status_code == 503 and r.json()["detail"]["outcome"] == "READ_TIMEOUT" and time.perf_counter() - t0 < 2.5


def test_dock_timeline_shows_runs_and_unfit_alerts(make_world, make_api, clock, settings):
    w = make_world(docks=2, hours=range(8, 13), slot_minutes=30)
    ops = make_api("OPS")
    (a,) = w.shipments(1, unload_min=70)  # 70 + 5 min -> a run of three 30-minute slots
    (b,) = w.shipments(1, unload_min=25)  # one 30-minute slot
    ca = booked(w, clock, settings, a, hour=9)
    cb = requested(w, clock, settings, b, hour=11, with_end=False)
    with w.engine.begin() as c:
        c.execute(text("UPDATE appointment_slots SET slot_status = 'BLOCKED', block_reason = 'TEST' WHERE slot_id = :s"),
                  {"s": w.slot(1, 11)})
        c.execute(text("""INSERT INTO ops_alerts (alert_type, shipment_id, facility_id, dock_id, raised_at, dedupe_key)
                          VALUES ('BOOKING_UNFIT', :s, :f, :d, :t, :k)"""),
                  {"s": a, "f": w.facility_id, "d": w.dock_ids[0], "t": NOW, "k": key("u")})
    r = ops.get("/api/ops/timeline", facility_id=w.facility_id, day="2026-08-10")
    assert r.status_code == 200
    body = r.json()
    d1 = next(d for d in body["docks"] if d["dock_code"] == "D1")
    bar = next(x for x in d1["bars"] if x["claim_id"] == ca)
    assert bar["state"] == "confirmed" and len(bar["slot_ids"]) == 3 and at(bar["start"]) == ist(9, 0)
    assert at(bar["end"]) == ist(10, 30)
    assert len([x for x in d1["slots"] if x["state"] == "confirmed"]) == 3
    assert any(x["state"] == "requested" for x in d1["slots"])
    d2 = next(d for d in body["docks"] if d["dock_code"] == "D2")
    assert any(x["state"] == "blocked" and x["block_reason"] == "TEST" for x in d2["slots"])
    assert any(x["state"] == "free" for x in d2["slots"])
    assert [x["alert_type"] for x in body["unfit_alerts"]] == ["BOOKING_UNFIT"] and d1["alerts"]
    assert body["schedule"]["facility_id"] == w.facility_id and "priority_proposals" in body
    assert ops.get("/api/ops/timeline", facility_id="NOPE").status_code == 404


def test_gate_and_docks_columns_and_side_by_side_times(make_world, make_api, clock, settings):
    w = make_world(docks=2)
    ops = make_api("OPS")
    a, b, c_, d = w.shipments(4)
    for sid, hour, dock in ((a, 9, 0), (b, 9, 1), (c_, 10, 0), (d, 15, 1)):
        booked(w, clock, settings, sid, hour=hour, dock=dock)
    clock.set(ist(9, 0))
    S = lambda sid, step, **kw: ops.post("/api/ops/facility/steps", {"shipment_id": sid, "step": step, **kw})  # noqa: E731
    assert S(a, "GATE_IN").status_code == 200
    S(a, "SEND_TO_DOCK"), S(a, "DOCK_IN")
    assert S(b, "GATE_IN").status_code == 200
    # a driver report 20 minutes after the staff gate-in time: shown beside it, flagged, moves nothing
    with w.engine.begin() as conn:
        conn.execute(text("""INSERT INTO driver_facility_reports (shipment_id, driver_id, facility_id, report_type,
                      reported_ts, received_at, reported_dock_code, idempotency_key)
                      SELECT shipment_id, driver_id, :f, 'GATE_IN', :t, :t, 'D2', :k FROM shipments WHERE shipment_id = :s"""),
                     {"f": w.facility_id, "t": ist(9, 20), "k": key("rep"), "s": b})
    clock.set(ist(9, 30))
    g = ops.get(f"/api/ops/facility/{w.facility_id}/gate").json()
    assert [x["shipment_id"] for x in g["expected"]] == [c_]  # d is beyond the 2 h horizon
    assert g["expected"][0]["next_step"] == "GATE_IN" and g["expected"][0]["eta"]["source"]
    assert at(g["expected"][0]["arrive_by"]) == ist(9, 50)
    (yard,) = g["in_yard"]
    assert yard["shipment_id"] == b and yard["next_step"] == "SEND_TO_DOCK" and yard["wait_min"] == 30.0
    t = yard["times"][0]
    assert t["step"] == "GATE_IN" and at(t["staff_ts"]) == ist(9, 0) and at(t["driver_ts"]) == ist(9, 20) and t["gap_min"] == 20.0 and t["gap_flag"] is True and yard["gap_flag"] is True
    (dock,) = g["at_dock"]
    assert dock["shipment_id"] == a and dock["next_step"] == "UNLOAD_START" and dock["actual_dock_id"] == w.dock_ids[0]
    assert dock["unload_expected_min"] == 45 and dock["overrun"] is False
    assert g["leaving"] == [] and g["closed_today"] == 0
    clock.set(ist(10, 30))
    assert ops.get(f"/api/ops/facility/{w.facility_id}/gate").json()["at_dock"][0]["overrun"] is True
    for step in ("UNLOAD_START", "UNLOAD_END", "GATE_OUT"):
        assert S(a, step).status_code == 200
        if step == "UNLOAD_END":
            assert ops.get(f"/api/ops/facility/{w.facility_id}/gate").json()["leaving"][0]["shipment_id"] == a
    g = ops.get(f"/api/ops/facility/{w.facility_id}/gate").json()
    assert g["closed_today"] == 1 and a not in {x["shipment_id"] for col in ("expected", "in_yard", "at_dock", "leaving")
                                                for x in g[col]}
    assert ops.get("/api/ops/facility/NOPE/gate").status_code == 404


def test_dock_timeline_keeps_unloaded_bookings_for_reference(make_world, make_api, clock, settings):
    w = make_world(docks=1, hours=range(8, 13), slot_minutes=30)
    ops = make_api("OPS")
    (a,) = w.shipments(1, unload_min=25)
    ca = booked(w, clock, settings, a, hour=9)
    for op in (cap.start_unloading, cap.complete):  # what unloading does to the booking (UNLOAD_START, UNLOAD_END)
        assert op(w.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("u"), claim_id=ca).outcome != "ERROR"
    assert claim_status(w, ca) == "COMPLETED"
    d1 = ops.get("/api/ops/timeline", facility_id=w.facility_id, day="2026-08-10").json()["docks"][0]
    bar = next(x for x in d1["bars"] if x["claim_id"] == ca)
    assert bar["state"] == "completed" and bar["status"] == "COMPLETED" and bar["shipment_id"] == a
    assert any(x["state"] == "completed" and x["shipment_id"] == a for x in d1["slots"])
