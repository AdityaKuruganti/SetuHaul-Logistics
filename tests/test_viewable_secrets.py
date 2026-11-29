"""Ops can view the CURRENT handover code and tracking id again (user decision 2026-11-27): encrypted copy next to the
hash, ops-only read, generate refuses while active, regenerate needs a reason and revokes the old value and the driver
sessions, plaintext never in audit / logs / usage / spans / idempotency rows. Real PostgreSQL, FakeClock."""
from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from setuhaul.auth import secretbox
from setuhaul.config import Settings
from setuhaul.portal import tracking
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import key
from tests.test_b16_api_v1 import V1, driver_in, ok


@pytest.fixture(autouse=True)
def fresh_limits(ops_engine):
    with ops_engine.begin() as c:
        c.execute(text("DELETE FROM tracking_lookup_attempts"))
        c.execute(text("DELETE FROM handover_attempts"))
    yield


# ------------------------------------------------------------------------------------------------ unit

def test_seal_roundtrip_and_tamper():
    s = Settings(session_secret="a" * 32)
    token = secretbox.seal("123456", "handover:S1", s)
    assert "123456" not in token and secretbox.unseal(token, "handover:S1", s) == "123456"
    flipped = token[:-4] + ("A" if token[-4] != "A" else "B") + token[-3:]
    assert secretbox.unseal(flipped, "handover:S1", s) is None  # tampered
    assert secretbox.unseal(token, "handover:S2", s) is None  # bound to its shipment / kind
    assert secretbox.unseal(token, "tracking:S1", s) is None
    assert secretbox.unseal(None, "handover:S1", s) is None and secretbox.unseal("junk", "handover:S1", s) is None
    assert secretbox.unseal(token, "handover:S1", Settings(session_secret="b" * 32)) is None  # other key


def test_key_is_dedicated_or_derived_from_session_secret():
    base = Settings(session_secret="s" * 32)
    token = secretbox.seal("x", "c", base)
    assert secretbox.unseal(token, "c", Settings(session_secret="s" * 32)) == "x"  # derived, stable
    dedicated = Settings(session_secret="s" * 32, secret_box_key="dedicated")
    assert secretbox.unseal(token, "c", dedicated) is None  # a dedicated key replaces the derivation
    other = Settings(session_secret="other", secret_box_key="dedicated")
    assert secretbox.unseal(secretbox.seal("y", "c", dedicated), "c", other) == "y"


# ------------------------------------------------------------------------------------------------ api

def test_read_returns_current_value_with_generator_and_no_store(make_api, world):
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    assert ok(ops.get(f"{V1}/ops/shipments/{sid}/handover-code")) == {
        "shipment_id": sid, "active": False, "value": None, "viewable": False, "generated_by": None, "generated_at": None}
    code = ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code"))["detail"]["code"]
    trk = ok(ops.post(f"{V1}/ops/shipments/{sid}/tracking-id"))["tracking_id"]
    lead = make_api("OPS_LEAD")
    for who in (ops, lead):
        r = who.get(f"{V1}/ops/shipments/{sid}/handover-code")
        b = ok(r)
        assert r.headers["cache-control"] == "no-store" and b["value"] == code and b["viewable"] and b["active"]
        assert b["generated_by"] and b["generated_at"]
        t = ok(who.get(f"{V1}/ops/shipments/{sid}/tracking-id"))
        assert t["value"] == trk and t["viewable"]
    assert ops.get(f"{V1}/ops/shipments/NOPE-1/handover-code").status_code == 404


def test_roles_are_ops_only_never_staff_customer_or_driver(app, make_api, world):
    ops = make_api("OPS")
    sid, other = world.shipments(2)
    ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code"))
    ok(ops.post(f"{V1}/ops/shipments/{sid}/tracking-id"))
    staff = make_api("STAFF", world.facility_id)
    anon = TestClient(app)
    paths = [f"{V1}/ops/shipments/{sid}/handover-code", f"{V1}/ops/shipments/{sid}/tracking-id"]
    for p in paths:
        assert staff.get(p).status_code == 403 and anon.get(p).status_code == 401
        if p.endswith("handover-code"):  # a tracking id has no regenerate
            assert staff.post(p + "/regenerate", {"reason": "lost it"}).status_code == 403
            assert anon.post(p + "/regenerate", json={"reason": "lost it"}).status_code in (401, 403)
    phone, r = driver_in(app, ops, world, other)
    ok(r)
    for p in paths:  # a signed-in driver session is not an ops user
        assert phone.get(p).status_code in (401, 403)


def test_generate_refuses_while_active_with_problem_json(make_api, world, ops_engine):
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code"))
    ok(ops.post(f"{V1}/ops/shipments/{sid}/tracking-id"))
    for p in ("handover-code", "tracking-id"):
        r = ops.post(f"{V1}/ops/shipments/{sid}/{p}")
        assert r.status_code == 409 and r.headers["content-type"].startswith("application/problem+json")
        j = r.json()
        if p == "handover-code":
            assert j["outcome"] == "ALREADY_ACTIVE" and "USE_REGENERATE" in j["reasons"]
        else:
            assert j["outcome"] == "ALREADY_ISSUED" and "USE_REGENERATE" not in j["reasons"]
    with ops_engine.connect() as c:  # still exactly one active row each
        assert c.execute(text("SELECT count(*) FROM shipment_access_codes WHERE shipment_id=:s AND revoked_at IS NULL"),
                         {"s": sid}).scalar_one() == 1
        assert c.execute(text("SELECT count(*) FROM order_tracking_ids WHERE shipment_id=:s AND revoked_at IS NULL"),
                         {"s": sid}).scalar_one() == 1


def test_regenerate_needs_reason_revokes_code_sessions_and_tracking(app, make_api, world, ops_engine, clock, settings):
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    phone, r = driver_in(app, ops, world, sid)
    ok(r)
    old_code = ok(ops.get(f"{V1}/ops/shipments/{sid}/handover-code"))["value"]
    trk = ok(ops.post(f"{V1}/ops/shipments/{sid}/tracking-id"))["tracking_id"]
    assert phone.get(f"{V1}/driver/me").status_code == 200
    for blank in ({}, {"reason": ""}, {"reason": "   "}):
        assert ops.post(f"{V1}/ops/shipments/{sid}/handover-code/regenerate", blank).status_code == 422
    new = ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code/regenerate", {"reason": "driver changed"}))["detail"]["code"]
    assert new != old_code
    # there is no tracking-id regenerate route any more, and a second generate is refused
    assert ops.post(f"{V1}/ops/shipments/{sid}/tracking-id/regenerate", {"reason": "leaked in a photo"}).status_code in (404, 405)
    dup = ops.post(f"{V1}/ops/shipments/{sid}/tracking-id")
    assert dup.status_code == 409 and dup.headers["content-type"].startswith("application/problem+json")
    assert dup.json()["outcome"] == "ALREADY_ISSUED"
    from setuhaul.api.present import MESSAGES
    assert MESSAGES["ALREADY_ISSUED"] == "A tracking id was already issued for this shipment"
    assert ok(ops.get(f"{V1}/ops/shipments/{sid}/handover-code"))["value"] == new
    assert ok(ops.get(f"{V1}/ops/shipments/{sid}/tracking-id"))["value"] == trk
    assert phone.get(f"{V1}/driver/me").status_code == 401  # open driver session revoked
    with ops_engine.connect() as c:
        assert tracking.resolve(c, trk, clock, settings) == sid
        audit = c.execute(text("SELECT action, reason FROM audit_log WHERE shipment_id = :s AND action LIKE '%REGENERATED'"),
                          {"s": sid}).all()
    assert {(a, why) for a, why in audit} == {("HANDOVER_CODE_REGENERATED", "driver changed")}
    # replaying a regenerate key does not rotate again and does not return the value
    k = key("rg")
    first = ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code/regenerate", {"reason": "again"}, k=k))
    replay = ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code/regenerate", {"reason": "again"}, k=k))
    assert replay["replayed"] is True and "code" not in (replay.get("detail") or {})
    assert ok(ops.get(f"{V1}/ops/shipments/{sid}/handover-code"))["value"] == first["detail"]["code"]


def test_sign_in_still_uses_the_hash_and_legacy_rows_say_regenerate(app, make_api, world, ops_engine):
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    code = ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code"))["detail"]["code"]
    ok(ops.post(f"{V1}/ops/shipments/{sid}/tracking-id"))
    with ops_engine.begin() as c:  # a row issued before the migration: no ciphertext
        c.execute(text("UPDATE shipment_access_codes SET code_cipher = NULL WHERE shipment_id = :s"), {"s": sid})
        c.execute(text("UPDATE order_tracking_ids SET id_cipher = NULL WHERE shipment_id = :s"), {"s": sid})
        truck = c.execute(text("SELECT v.registration_number FROM shipments s JOIN vehicles v USING (vehicle_id) "
                               "WHERE s.shipment_id = :s"), {"s": sid}).scalar_one()
    for p in ("handover-code", "tracking-id"):
        b = ok(ops.get(f"{V1}/ops/shipments/{sid}/{p}"))
        assert b["active"] is True and b["viewable"] is False and b["value"] is None
    assert TestClient(app).post(f"{V1}/driver/signin", json={"code": code, "truck": truck}).status_code == 200
    with ops_engine.begin() as c:  # a corrupted ciphertext behaves like a missing one
        c.execute(text("UPDATE shipment_access_codes SET code_cipher = 'gAAAAAnotatoken' WHERE shipment_id = :s"), {"s": sid})
    assert ok(ops.get(f"{V1}/ops/shipments/{sid}/handover-code"))["viewable"] is False


def test_plaintext_never_in_audit_idempotency_usage_spans_logs_or_errors(make_api, world, ops_engine, caplog):
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    with caplog.at_level(logging.DEBUG):
        code = ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code"))["detail"]["code"]
        trk = ok(ops.post(f"{V1}/ops/shipments/{sid}/tracking-id"))["tracking_id"]
        ops.get(f"{V1}/ops/shipments/{sid}/handover-code")
        ops.get(f"{V1}/ops/shipments/{sid}/tracking-id")
        errors = [ops.post(f"{V1}/ops/shipments/{sid}/handover-code"), ops.post(f"{V1}/ops/shipments/{sid}/tracking-id"),
                  ops.post(f"{V1}/ops/shipments/{sid}/handover-code/regenerate", {})]
        new = ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code/regenerate", {"reason": "rotate"}))["detail"]["code"]
    blobs = [r.text for r in errors] + [caplog.text]
    with ops_engine.connect() as c:
        for table in ("audit_log", "idempotency_keys", "usage_events", "trace_spans"):
            blobs.append("\n".join(c.execute(text(f"SELECT t::text FROM {table} t")).scalars().all()))  # whole-table dump
        for table in ("shipment_access_codes", "order_tracking_ids"):  # hash + ciphertext only
            blobs.append("\n".join(c.execute(text(f"SELECT t::text FROM {table} t WHERE shipment_id = :s"), {"s": sid}).scalars().all()))
    dump = "\n".join(blobs)
    assert trk not in dump
    for secret in (code, new):  # a 6-digit number can occur by chance in ids: look for labelled leaks
        for label in ("code", "tracking_id", "value", "detail"):
            assert f'"{label}": "{secret}"' not in dump and f"{label}={secret}" not in dump
        assert f'"code":"{secret}"' not in dump
    assert code not in json.dumps([r.json() for r in errors])


def test_board_rows_carry_tracking_id_for_ops_only(make_api, world, ops_engine):
    ops = make_api("OPS")
    (sid,) = world.shipments(1)
    trk = ok(ops.post(f"{V1}/ops/shipments/{sid}/tracking-id"))["tracking_id"]
    hcode = ok(ops.post(f"{V1}/ops/shipments/{sid}/handover-code"))["detail"]["code"]
    row = next(r for r in ok(ops.get(f"{V1}/ops/board")) if r["shipment_id"] == sid)
    assert row["tracking_id"] == trk and row["tracking_legacy"] is False
    assert hcode not in json.dumps(row)  # no handover code in lists
    with ops_engine.begin() as c:
        c.execute(text("UPDATE order_tracking_ids SET id_cipher = NULL WHERE shipment_id = :s"), {"s": sid})
    row = next(r for r in ok(ops.get(f"{V1}/ops/board")) if r["shipment_id"] == sid)
    assert row["tracking_id"] is None and row["tracking_legacy"] is True
    staff = make_api("STAFF", world.facility_id)
    srow = next((r for r in ok(staff.get(f"{V1}/ops/board")) if r["shipment_id"] == sid), None)
    assert srow is None or (srow["tracking_id"] is None and not srow["tracking_legacy"])
