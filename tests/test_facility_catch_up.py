"""Catch-up (ops only): record every missing facility step up to UNLOAD_END / GATE_OUT in one transaction, each as a
late entry, through the normal in-transaction step functions. Real PostgreSQL, FakeClock, signed-in TestClient."""
from __future__ import annotations

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import Actor
from setuhaul.facility import service as F
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import ist, key

OPS_ACTOR = Actor("OPS", "ops-fixture")
URL = "/api/v1/ops/facility/steps/catch-up"
STEP_URL = "/api/v1/ops/facility/steps"
ORDER = ["GATE_IN", "SEND_TO_DOCK", "DOCK_IN", "UNLOAD_START", "UNLOAD_END", "GATE_OUT"]


def booked(world, clock, settings, sid, hour=9, dock=0):
    r = cap.book_initial(world.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("b"), shipment_id=sid,
                         start_slot_id=world.slot(dock, hour))
    assert r.outcome == "CONFIRMED", r
    return r.claim_id


def events(world, sid):
    return world.q("SELECT * FROM facility_events WHERE shipment_id = :s AND undone_at IS NULL "
                   "AND event_type <> 'YARD_QUEUE' ORDER BY id", s=sid)


def claim(world, cid):
    return world.one("SELECT status FROM capacity_claims WHERE claim_id = :c", c=cid)["status"]


def catch(who, sid, target, when, reason="tablet was offline", **kw):
    return who.post(URL, {"shipment_id": sid, "target_step": target, "event_ts": when.isoformat(),
                          "reason": reason, **kw})


@pytest.fixture
def setup(make_world, make_api, clock, settings):
    w = make_world(docks=2)
    (sid,) = w.shipments(1)
    cid = booked(w, clock, settings, sid, hour=9)
    clock.set(ist(12, 0))
    return w, sid, cid, make_api("OPS")


def test_catch_up_to_unload_end_records_all_steps_as_late_entries(setup):
    w, sid, cid, ops = setup
    r = catch(ops, sid, "UNLOAD_END", ist(10, 30))
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "RECORDED" and r.json()["detail"]["steps"] == ORDER[:5]
    evs = events(w, sid)
    assert [e["event_type"] for e in evs] == ORDER[:5]
    assert all(e["is_late_entry"] and e["late_reason"] == "tablet was offline" and e["event_ts"] == ist(10, 30)
               and e["source"] == "OPS_MANUAL" for e in evs)
    assert claim(w, cid) == "COMPLETED"
    assert w.one("SELECT current_status FROM shipments WHERE shipment_id = :s", s=sid)["current_status"] == "COMPLETED"
    ck = w.one("SELECT * FROM facility_checkins WHERE shipment_id = :s", s=sid)
    assert ck["unload_end_ts"] == ist(10, 30) and ck["gate_out_ts"] is None
    assert w.count("audit_log", "shipment_id = :s AND action = 'FACILITY_CATCH_UP'", s=sid) == 1
    assert w.count("audit_log", "shipment_id = :s AND action LIKE 'FACILITY_%' AND action <> 'FACILITY_CATCH_UP'",
                   s=sid) == 5
    audit = w.one("SELECT * FROM audit_log WHERE shipment_id = :s AND action = 'FACILITY_CATCH_UP'", s=sid)
    assert audit["reason"] == "tablet was offline" and audit["after"]["steps"] == ORDER[:5]
    # slots are free again (the claim is no longer active) and undo goes one step at a time
    assert w.count("capacity_claims", "claim_id = :c AND status IN ('CONFIRMED','IN_PROGRESS','HELD')", c=cid) == 0
    u = ops.post(f"{STEP_URL}/undo", {"shipment_id": sid})
    assert u.json()["outcome"] == "UNDONE" and u.json()["step"] == "UNLOAD_END" and u.json()["next_step"] == "UNLOAD_END"
    assert claim(w, cid) == "IN_PROGRESS"


def test_catch_up_to_gate_out(setup):
    w, sid, cid, ops = setup
    r = catch(ops, sid, "GATE_OUT", ist(11, 0))
    assert r.status_code == 200 and r.json()["detail"]["steps"] == ORDER
    assert [e["event_type"] for e in events(w, sid)] == ORDER
    assert claim(w, cid) == "COMPLETED"
    assert w.one("SELECT gate_out_ts FROM facility_checkins WHERE shipment_id = :s", s=sid)["gate_out_ts"] == ist(11, 0)


def test_partial_only_fills_the_gap(setup, clock):
    w, sid, cid, ops = setup
    clock.set(ist(9, 0))
    for name in ("GATE_IN", "SEND_TO_DOCK"):
        assert ops.post(STEP_URL, {"shipment_id": sid, "step": name}).status_code == 200
    clock.set(ist(12, 0))
    before = [e["id"] for e in events(w, sid)]
    r = catch(ops, sid, "UNLOAD_END", ist(10, 0))
    assert r.status_code == 200 and r.json()["detail"]["steps"] == ["DOCK_IN", "UNLOAD_START", "UNLOAD_END"]
    evs = events(w, sid)
    assert [e["id"] for e in evs[:2]] == before and not evs[0]["is_late_entry"]
    assert all(e["is_late_entry"] for e in evs[2:])


def test_staff_is_forbidden(setup, make_api):
    w, sid, cid, ops = setup
    assert catch(make_api("STAFF", w.facility_id), sid, "UNLOAD_END", ist(10, 0)).status_code == 403
    assert events(w, sid) == []


def test_service_refuses_non_ops_actor(setup, clock, settings):
    w, sid, cid, ops = setup
    out = F.catch_up(w.engine, clock, settings, actor=F.FacilityActor("2", "STAFF", w.facility_id), shipment_id=sid,
                     target_step="UNLOAD_END", idempotency_key=key("c"), event_ts=ist(10, 0), reason="x")
    assert out.outcome == "CATCH_UP_OPS_ONLY" and events(w, sid) == []


def test_no_booking_and_no_gate_in_is_refused(make_world, make_api, clock):
    w = make_world(docks=1)
    (sid,) = w.shipments(1)
    clock.set(ist(12, 0))
    r = catch(make_api("OPS"), sid, "UNLOAD_END", ist(10, 0))
    assert r.status_code == 409 and r.json()["outcome"] == "NO_BOOKING"
    assert events(w, sid) == []


def test_target_already_done(setup):
    w, sid, cid, ops = setup
    assert catch(ops, sid, "UNLOAD_END", ist(10, 0)).status_code == 200
    r = catch(ops, sid, "UNLOAD_END", ist(10, 5))
    assert r.status_code == 409 and r.json()["outcome"] == "TARGET_ALREADY_DONE"
    assert catch(ops, sid, "GATE_OUT", ist(10, 5)).status_code == 200
    assert catch(ops, sid, "GATE_OUT", ist(10, 6)).json()["outcome"] == "TARGET_ALREADY_DONE"


def test_time_and_reason_validation(setup):
    w, sid, cid, ops = setup
    future = catch(ops, sid, "UNLOAD_END", ist(12, 30))
    assert future.status_code == 422 and future.json()["outcome"] == "LATE_TIME_INVALID"
    assert catch(ops, sid, "UNLOAD_END", ist(10, 0), reason="  ").json()["outcome"] == "REASON_REQUIRED"
    assert catch(ops, sid, "UNLOAD_END", ist(10, 0), reason=None).status_code == 422
    assert ops.post(URL, {"shipment_id": sid, "target_step": "UNLOAD_END", "reason": "x"}).status_code == 422
    assert ops.post(URL, {"shipment_id": sid, "target_step": "GATE_IN", "event_ts": ist(10, 0).isoformat(),
                          "reason": "x"}).json()["outcome"] == "UNKNOWN_STEP"
    assert events(w, sid) == []
    # before the last recorded step
    assert catch(ops, sid, "UNLOAD_END", ist(10, 0)).status_code == 200
    r = catch(ops, sid, "GATE_OUT", ist(9, 59))
    assert r.status_code == 422 and r.json()["outcome"] == "LATE_TIME_INVALID"
    assert [e["event_type"] for e in events(w, sid)] == ORDER[:5]


def test_event_local_is_read_in_facility_time(setup):
    w, sid, cid, ops = setup
    r = ops.post(URL, {"shipment_id": sid, "facility_id": w.facility_id, "target_step": "UNLOAD_END",
                       "event_local": "2026-08-10T10:15", "reason": "typed in"})
    assert r.status_code == 200, r.text
    assert events(w, sid)[-1]["event_ts"] == ist(10, 15)


def test_unknown_shipment_is_404(setup):
    w, sid, cid, ops = setup
    assert catch(ops, "SHP-NOPE", "UNLOAD_END", ist(10, 0)).status_code == 404


def test_cancelled_shipment_refused(setup):
    w, sid, cid, ops = setup
    with w.engine.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'CANCELLED' WHERE shipment_id = :s"), {"s": sid})
    r = catch(ops, sid, "UNLOAD_END", ist(10, 0))
    assert r.status_code == 409 and r.json()["outcome"] == "SHIPMENT_CANCELLED"
    assert events(w, sid) == []


def test_different_dock_is_recorded_with_the_reason(setup):
    w, sid, cid, ops = setup
    r = catch(ops, sid, "UNLOAD_END", ist(10, 0), dock_id=w.dock_ids[1])
    assert r.status_code == 200, r.text
    send = [e for e in events(w, sid) if e["event_type"] == "SEND_TO_DOCK"][0]
    assert send["dock_id"] == w.dock_ids[1] and send["details"]["dock_reason"] == "tablet was offline"


def test_idempotent_replay(setup):
    w, sid, cid, ops = setup
    k = key("catch")
    body = {"shipment_id": sid, "target_step": "UNLOAD_END", "event_ts": ist(10, 0).isoformat(), "reason": "offline"}
    a = ops.post(URL, body, k=k)
    b = ops.post(URL, body, k=k)
    assert a.status_code == b.status_code == 200 and b.json()["replayed"] is True
    assert len(events(w, sid)) == 5
    assert w.count("audit_log", "shipment_id = :s AND action = 'FACILITY_CATCH_UP'", s=sid) == 1


def test_atomic_when_a_step_fails_midway(setup, clock, settings, monkeypatch):
    w, sid, cid, ops = setup
    real, calls = F.record_step_in_tx, []

    def flaky(*a, **kw):
        calls.append(kw["step"])
        if len(calls) == 3:
            raise RuntimeError("boom")
        return real(*a, **kw)

    monkeypatch.setattr(F, "record_step_in_tx", flaky)
    with pytest.raises(RuntimeError):
        F.catch_up(w.engine, clock, settings, actor=F.FacilityActor("1", "OPS"), shipment_id=sid,
                   target_step="UNLOAD_END", idempotency_key=key("c"), event_ts=ist(10, 0), reason="x")
    assert calls == ["GATE_IN", "SEND_TO_DOCK", "DOCK_IN"]
    assert events(w, sid) == []
    assert w.count("audit_log", "shipment_id = :s AND action LIKE 'FACILITY_%'", s=sid) == 0
    assert claim(w, cid) == "CONFIRMED"
    assert w.count("facility_checkins", "shipment_id = :s", s=sid) == 0


def test_driver_report_changes_nothing(setup):
    w, sid, cid, ops = setup
    with w.engine.begin() as c:
        c.execute(text("""INSERT INTO driver_facility_reports (shipment_id, driver_id, facility_id, report_type,
                          reported_ts, received_at, idempotency_key) VALUES (:s, :d, :f, 'DELIVERED', :r, :r, :k)"""),
                  {"s": sid, "d": f"DRV-{sid.split('SHP-')[1]}", "f": w.facility_id, "r": ist(10, 40), "k": key("rep")})
    assert events(w, sid) == [] and claim(w, cid) == "CONFIRMED"
    panel = ops.get(f"/api/v1/ops/views/facility-panel/{sid}").json()
    assert panel["card"]["next_step"] == "GATE_IN" and panel["card"]["driver_reports"][0]["report_type"] == "DELIVERED"
    assert catch(ops, sid, "UNLOAD_END", ist(10, 0)).status_code == 200
    assert claim(w, cid) == "COMPLETED"


def test_panel_read_before_and_after_and_staff_scope(setup, make_api, make_world):
    w, sid, cid, ops = setup
    p = ops.get(f"/api/v1/ops/views/facility-panel/{sid}").json()
    assert p["card"]["next_step"] == "GATE_IN" and p["facility_id"] == w.facility_id and p["blocked_reason"] is None
    assert catch(ops, sid, "GATE_OUT", ist(10, 0)).status_code == 200
    p = ops.get(f"/api/v1/ops/views/facility-panel/{sid}").json()
    assert p["card"]["next_step"] is None and p["card"]["last_step"] == "GATE_OUT" and len(p["card"]["history"]) == 6
    assert make_api("STAFF", w.facility_id).get(f"/api/v1/ops/views/facility-panel/{sid}").status_code == 200
    other = make_api("STAFF", make_world().facility_id)
    assert other.get(f"/api/v1/ops/views/facility-panel/{sid}").status_code == 403
    assert ops.get("/api/v1/ops/views/facility-panel/SHP-NOPE").status_code == 404


def test_panel_blocked_without_booking(make_world, make_api):
    w = make_world(docks=1)
    (sid,) = w.shipments(1)
    p = make_api("OPS").get(f"/api/v1/ops/views/facility-panel/{sid}").json()
    assert p["blocked_reason"] == "NO_BOOKING" and p["card"]["next_step"] is None
