"""Delete shipment (OPS, OPS_LEAD): hard delete at any stage in one locked transaction, tombstone, audit, idempotency, seed
loader + planning import interplay, and a delete racing a concurrent hold. Real PostgreSQL."""
from __future__ import annotations

import threading

import pytest
from sqlalchemy import create_engine, text

from setuhaul import capacity as cap
from setuhaul.capacity import Actor
from setuhaul.cli import migrate, recreate_database
from setuhaul.clock import FakeClock
from setuhaul.orders.importer import PlanningOrder, import_planning
from setuhaul.seed.loader import seed
from tests.conftest import SEED_CLOCK_START
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import NOW, key

OPS_ACTOR = Actor("OPS", "ops-fixture")


def url_of(sid):
    return f"/api/v1/ops/shipments/{sid}/delete"


def body(sid, reason="stale test order"):
    return {"reason": reason, "confirm_shipment_id": sid}


def book(world, clock, settings, sid, hour=9):
    r = cap.book_initial(world.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("b"), shipment_id=sid,
                         start_slot_id=world.slot(0, hour))
    assert r.outcome == "CONFIRMED", r
    return r.claim_id


def owned_row_count(world, sid) -> dict[str, int]:
    """Rows that belong to the shipment, per table: every table with a FK to shipments, the tables keyed by it without
    a FK, and the thread-keyed ones."""
    fk_tables = [r["t"] for r in world.q(
        "SELECT DISTINCT conrelid::regclass::text AS t FROM pg_constraint "
        "WHERE contype = 'f' AND confrelid = 'shipments'::regclass")]
    out = {}
    for t in fk_tables + ["handover_attempts", "order_import_rejections", "outbox"]:
        out[t] = world.count(t, "shipment_id = :s", s=sid)
    threads = "(SELECT thread_id FROM chat_threads WHERE shipment_id = :s)"
    for t in ("chat_messages", "message_intake", "thread_controls"):
        out[t] = world.count(t, f"thread_id IN {threads}", s=sid)
    out["chat_message_options"] = world.count(
        "chat_message_options", f"message_id IN (SELECT chat_message_id FROM chat_messages WHERE thread_id IN {threads})", s=sid)
    out["notifications"] = world.count("notifications", "outbox_id IN (SELECT id FROM outbox WHERE shipment_id = :s)", s=sid)
    out["shipments"] = world.count("shipments", "shipment_id = :s", s=sid)
    return out


def populate(world, clock, settings, lead, sid):
    """Give the shipment a booking plus rows in many of the dependent tables."""
    from setuhaul.escalations import raise_escalation
    from setuhaul.ops import commands as cmd
    book(world, clock, settings, sid)
    thread = f"THR-DEL-{sid}"
    with world.engine.begin() as c:
        driver = c.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = :s"), {"s": sid}).scalar_one()
        c.execute(text("INSERT INTO chat_threads (thread_id, shipment_id, driver_id, opened_at, thread_status, "
                       "thread_intent) VALUES (:t, :s, :d, :n, 'OPEN', 'REPORT_DELAY')"),
                  {"t": thread, "s": sid, "d": driver, "n": NOW})
        c.execute(text("INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, message_text, message_ts, "
                       "is_duplicate, requires_human_review) VALUES (:m, :t, 'DRIVER', 'hello', :n, false, false)"),
                  {"m": f"MSG-{sid}", "t": thread, "n": NOW})
        c.execute(text("INSERT INTO chat_message_options (message_id, n, option_id, dock_code, window_start, window_end, "
                       "slot_count) VALUES (:m, 1, 'OPT-x', 'D1', :n, :n, 2)"), {"m": f"MSG-{sid}", "n": NOW})
        c.execute(text("INSERT INTO thread_controls (thread_id, takeover) VALUES (:t, false)"), {"t": thread})
        c.execute(text("INSERT INTO message_intake (message_id, thread_id, driver_id, client_message_id, status, "
                       "received_at, updated_at) VALUES (:m, :t, :d, :m, 'DONE', :n, :n)"),
                  {"m": f"MI-{sid}", "t": thread, "d": driver, "n": NOW})
        c.execute(text("INSERT INTO eta_updates (eta_update_id, shipment_id, source_type, declared_eta_ts, "
                       "confidence_code, created_at) VALUES (:e, :s, 'DRIVER_DECLARED', :n, 'HIGH', :n)"),
                  {"e": f"ETA-{sid}", "s": sid, "n": NOW})
        c.execute(text("INSERT INTO handover_attempts (client_ip, shipment_id, attempted_at, succeeded) "
                       "VALUES ('1.2.3.4', :s, :n, false)"), {"s": sid, "n": NOW})
        c.execute(text("INSERT INTO order_import_rejections (received_at, feed, shipment_id, reason, payload) "
                       "VALUES (:n, 'PLANNING', :s, 'X', '{}'::jsonb)"), {"s": sid, "n": NOW})
        c.execute(text("INSERT INTO notifications (outbox_id, channel, recipient_ref, status, attempt, updated_at) "
                       "SELECT id, 'EMAIL', 'r', 'SENT', 1, :n FROM outbox WHERE shipment_id = :s LIMIT 1"),
                  {"s": sid, "n": NOW})
        raise_escalation(c, clock, trigger_code="E1", trigger_detail=None, shipment_id=sid, handoff={"summary_code": "TEST"},
                         dedupe_key=f"del:{sid}", driver_id=driver, thread_id=thread)
    cmd.generate_tracking_id(world.engine, clock, settings, user=lead.user, shipment_id=sid, idempotency_key=key("t"))
    cmd.generate_handover_code(world.engine, clock, settings, user=lead.user, shipment_id=sid, idempotency_key=key("hc"))


@pytest.fixture
def lead(make_api):
    return make_api("OPS_LEAD")


def test_lead_deletes_booked_shipment_everything_goes(world, clock, settings, lead):
    sid, other = world.shipments(2)
    populate(world, clock, settings, lead, sid)
    other_claim = book(world, clock, settings, other, hour=11)
    before = owned_row_count(world, sid)
    for t in ("capacity_claims", "outbox", "chat_threads", "chat_messages", "escalations", "order_tracking_ids",
              "shipment_access_codes", "eta_updates", "handover_attempts", "order_import_rejections", "notifications",
              "message_intake", "thread_controls", "order_checks", "chat_message_options"):
        assert before[t] >= 1, (t, before)

    r = lead.post(url_of(sid), body(sid))
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "OK"
    assert all(v == 0 for v in owned_row_count(world, sid).values()), owned_row_count(world, sid)
    # the freed window can be booked again
    newcomer = world.shipments(1)[0]
    r2 = cap.book_initial(world.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("b2"),
                          shipment_id=newcomer, start_slot_id=world.slot(0, 9))
    assert r2.outcome == "CONFIRMED", r2
    assert world.one("SELECT slot_status FROM appointment_slots WHERE slot_id = :s",
                     s=world.slot(0, 9))["slot_status"] == "OPEN"
    assert world.claim(other_claim)["status"] == "CONFIRMED"  # the other shipment is untouched
    a = world.one("SELECT * FROM audit_log WHERE action = 'SHIPMENT_DELETED' AND entity_id = :s", s=sid)
    assert a["reason"] == "stale test order" and a["actor_ref"] == str(lead.user.user_id)
    assert a["after"]["deleted_rows"]["capacity_claims"] >= 1 and "hello" not in str(a["after"])
    t = world.one("SELECT * FROM deleted_shipments WHERE shipment_id = :s", s=sid)
    assert t["deleted_by"] == str(lead.user.user_id) and t["reason"] == "stale test order"
    assert world.count("audit_log", "shipment_id = :s", s=sid) >= 2  # earlier history is kept
    assert lead.get(f"/api/v1/ops/views/shipment/{sid}").status_code == 404


def test_checkpoints_are_removed(world, clock, settings, lead):
    from langgraph.checkpoint.postgres import PostgresSaver
    dsn = world.engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
    with PostgresSaver.from_conn_string(dsn) as saver:  # the same tables the runtime creates (idempotent)
        saver.setup()
    sid = world.shipments(1)[0]
    thread = f"THR-CP-{sid}"
    with world.engine.begin() as c:
        driver = c.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = :s"), {"s": sid}).scalar_one()
        c.execute(text("INSERT INTO chat_threads (thread_id, shipment_id, driver_id, opened_at, thread_status, "
                       "thread_intent) VALUES (:t, :s, :d, :n, 'OPEN', 'REPORT_DELAY')"),
                  {"t": thread, "s": sid, "d": driver, "n": NOW})
        c.execute(text("INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata) "
                       "VALUES (:t, '', 'c1', '{}'::jsonb, '{}'::jsonb)"), {"t": thread})
    assert lead.post(url_of(sid), body(sid)).status_code == 200
    assert world.count("checkpoints", "thread_id = :t", t=thread) == 0


def test_ops_can_delete_and_audit_records_role(world, ops):
    sid = world.shipments(1)[0]
    assert ops.post(url_of(sid), body(sid)).status_code == 200
    assert world.count("shipments", "shipment_id = :s", s=sid) == 0
    a = world.one("SELECT * FROM audit_log WHERE action = 'SHIPMENT_DELETED' AND entity_id = :s", s=sid)
    assert a["after"]["actor_role"] == "OPS" and "stage_at_delete" in a["after"]


def test_staff_is_forbidden_and_nothing_deleted(world, make_api):
    sid = world.shipments(1)[0]
    fac = world.one("SELECT destination_facility_id AS f FROM shipments WHERE shipment_id = :s", s=sid)["f"]
    staff = make_api("STAFF", facility_id=fac)
    assert staff.post(url_of(sid), body(sid)).status_code == 403
    assert world.count("shipments", "shipment_id = :s", s=sid) == 1


def test_anonymous_and_missing_csrf(world, lead, app):
    from fastapi.testclient import TestClient
    sid = world.shipments(1)[0]
    assert TestClient(app).post(url_of(sid), json=body(sid), headers={"Idempotency-Key": "k-anon-del"}).status_code == 401
    assert lead.post(url_of(sid), body(sid), csrf=False).status_code == 403
    assert world.count("shipments", "shipment_id = :s", s=sid) == 1


def test_confirmation_mismatch_is_422(world, lead):
    sid = world.shipments(1)[0]
    r = lead.post(url_of(sid), {"reason": "x", "confirm_shipment_id": "SHP-OTHER"})
    assert r.status_code == 422 and r.json()["outcome"] == "CONFIRMATION_MISMATCH"
    assert world.count("shipments", "shipment_id = :s", s=sid) == 1


@pytest.mark.parametrize("reason", ["", "   ", "x" * 501])
def test_reason_required_and_bounded(world, lead, reason):
    sid = world.shipments(1)[0]
    assert lead.post(url_of(sid), body(sid, reason)).status_code == 422
    assert world.count("shipments", "shipment_id = :s", s=sid) == 1


def test_unknown_shipment_is_404(lead):
    assert lead.post(url_of("NOPE-1"), body("NOPE-1")).status_code == 404


def _facility_rows(world, sid):
    return {t: world.count(t, "shipment_id = :s", s=sid) for t in ("facility_checkins", "facility_events", "capacity_claims")}


def _add_facility_record(world, sid):
    with world.engine.begin() as c:
        c.execute(text("INSERT INTO facility_checkins (checkin_id, shipment_id, facility_id, gate_in_ts, updated_at) "
                       "SELECT 'CHK-' || :s, :s, destination_facility_id, :n, :n FROM shipments WHERE shipment_id = :s"),
                  {"s": sid, "n": NOW})
        c.execute(text("INSERT INTO facility_events (shipment_id, facility_id, event_type, event_ts, recorded_at, source, "
                       "recorded_by) SELECT :s, destination_facility_id, 'GATE_IN', :n, :n, 'FACILITY_STAFF', 'gate' "
                       "FROM shipments WHERE shipment_id = :s"), {"s": sid, "n": NOW})


@pytest.mark.parametrize("status", ["AT_GATE", "WAITING", "IN_DOCK"])
def test_truck_at_facility_is_deleted_cleanly(world, clock, settings, lead, status):
    sid = world.shipments(1)[0]
    book(world, clock, settings, sid)
    with world.engine.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = :st WHERE shipment_id = :s"), {"st": status, "s": sid})
    _add_facility_record(world, sid)
    assert _facility_rows(world, sid) == {"facility_checkins": 1, "facility_events": 1, "capacity_claims": 1}
    assert lead.post(url_of(sid), body(sid)).status_code == 200
    assert all(v == 0 for v in owned_row_count(world, sid).values())
    assert _facility_rows(world, sid) == {"facility_checkins": 0, "facility_events": 0, "capacity_claims": 0}
    a = world.one("SELECT * FROM audit_log WHERE action = 'SHIPMENT_DELETED' AND entity_id = :s", s=sid)
    assert a["after"]["stage_at_delete"] == status and a["after"]["actor_role"] == "OPS_LEAD"


def test_in_progress_claim_is_deleted_slots_freed_sweeper_and_gate_ok(world, clock, settings, lead):
    from setuhaul.sweeper import run_once
    sid = world.shipments(1)[0]
    claim_id = book(world, clock, settings, sid)
    with world.engine.begin() as c:
        c.execute(text("UPDATE capacity_claims SET status = 'IN_PROGRESS' WHERE claim_id = CAST(:c AS uuid)"), {"c": claim_id})
        c.execute(text("UPDATE appointments SET appointment_status = 'IN_PROGRESS' WHERE appointment_id = "
                       "(SELECT appointment_id FROM capacity_claims WHERE claim_id = CAST(:c AS uuid))"), {"c": claim_id})
        c.execute(text("UPDATE shipments SET current_status = 'IN_DOCK' WHERE shipment_id = :s"), {"s": sid})
    _add_facility_record(world, sid)
    fac = world.one("SELECT destination_facility_id AS f FROM shipments WHERE shipment_id = :s", s=sid)["f"]
    assert lead.post(url_of(sid), body(sid)).status_code == 200
    assert _facility_rows(world, sid) == {"facility_checkins": 0, "facility_events": 0, "capacity_claims": 0}
    assert world.count("appointments", "shipment_id = :s", s=sid) == 0
    newcomer = world.shipments(1)[0]
    r2 = cap.book_initial(world.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("b3"),
                          shipment_id=newcomer, start_slot_id=world.slot(0, 9))
    assert r2.outcome == "CONFIRMED", r2
    report = run_once(world.engine, clock, settings)
    assert not [e for e in report.errors if e[1] == sid], report.errors
    assert lead.get(f"/api/v1/ops/facility/{fac}/gate").status_code == 200


def test_idempotent_replay(world, lead):
    sid = world.shipments(1)[0]
    k = key("del")
    first = lead.post(url_of(sid), body(sid), k=k)
    again = lead.post(url_of(sid), body(sid), k=k)
    assert first.status_code == 200 and again.status_code == 200
    assert again.json()["replayed"] is True
    assert world.count("deleted_shipments", "shipment_id = :s", s=sid) == 1
    assert world.count("audit_log", "action = 'SHIPMENT_DELETED' AND entity_id = :s", s=sid) == 1


def test_delete_races_a_concurrent_hold_without_orphans(world, clock, settings, lead):
    sid = world.shipments(1)[0]
    driver = world.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"]
    results = {}

    def hold():
        try:
            results["hold"] = cap.hold_window(world.engine, clock, settings, actor=Actor("DRIVER", driver),
                                              idempotency_key=key("h"), shipment_id=sid, **world.window_kwargs(9))
        except Exception as exc:  # a hold that loses the race may be refused or raise; it must never leave rows
            results["hold"] = exc

    def delete():
        results["del"] = lead.post(url_of(sid), body(sid))

    threads = [threading.Thread(target=hold), threading.Thread(target=delete)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results["del"].status_code == 200
    assert world.count("capacity_claims", "shipment_id = :s", s=sid) == 0
    assert world.count("shipments", "shipment_id = :s", s=sid) == 0


# ------------------------------------------------------------------------------------------------ seed + import

def test_seed_loader_skips_a_tombstoned_shipment_and_planning_import_recreates_it(scratch_db):
    from setuhaul.ops.shipment_delete import delete_shipment_in_tx
    url = scratch_db("setuhaul_del_seed_test")
    recreate_database(url)
    migrate(url)
    eng = create_engine(url)
    try:
        clock = FakeClock(SEED_CLOCK_START)
        seed(eng, clock=clock)
        sid = "SHP1003"
        with eng.begin() as c:
            order = c.execute(text("SELECT * FROM shipments WHERE shipment_id = :s"), {"s": sid}).mappings().one()
            c.execute(text("UPDATE shipments SET current_status = 'IN_TRANSIT' WHERE shipment_id = :s"), {"s": sid})
            delete_shipment_in_tx(c, clock, shipment_id=sid, actor_ref="lead", reason="test")
        with eng.connect() as c:
            total = c.execute(text("SELECT count(*) FROM shipments")).scalar_one()
        seed(eng, clock=clock)  # what `docker compose up` does again
        with eng.connect() as c:
            for t in ("shipments", "appointments", "eta_updates", "chat_threads", "facility_checkins", "capacity_claims",
                      "facility_events", "operational_messages", "driver_exceptions"):
                assert c.execute(text(f"SELECT count(*) FROM {t} WHERE shipment_id = :s"), {"s": sid}).scalar_one() == 0, t
            assert c.execute(text("SELECT count(*) FROM shipments")).scalar_one() == total
            assert c.execute(text("SELECT count(*) FROM deleted_shipments WHERE shipment_id = :s"), {"s": sid}).scalar_one() == 1
        # an explicit planning import of the same id is a deliberate re-create and clears the tombstone
        po = PlanningOrder(shipment_id=sid, order_reference="ORD-RECREATED-1", origin_name="O", origin_city="C",
                           destination_facility_id=order["destination_facility_id"], customer_name="Cust",
                           product_category="GENERAL", load_weight_kg=1000, required_dock_type="STANDARD",
                           temperature_control_required=False, priority_code="NORMAL",
                           planned_departure_ts=clock.now(), original_eta_ts=clock.now(), expected_unload_min=30)
        with eng.begin() as c:
            summary = import_planning(c, clock, [po])
        assert summary.created == 1, summary
        with eng.connect() as c:
            assert c.execute(text("SELECT count(*) FROM shipments WHERE shipment_id = :s"), {"s": sid}).scalar_one() == 1
            assert c.execute(text("SELECT count(*) FROM deleted_shipments WHERE shipment_id = :s"), {"s": sid}).scalar_one() == 0
        seed(eng, clock=clock)  # and it stays
        with eng.connect() as c:
            assert c.execute(text("SELECT count(*) FROM shipments WHERE shipment_id = :s"), {"s": sid}).scalar_one() == 1
    finally:
        eng.dispose()


# ------------------------------------------------------------------------------------------------ vanished claim

def test_lock_claim_race_with_delete_is_typed_claim_not_found(world, clock, settings, lead, monkeypatch):
    from setuhaul import db
    from setuhaul.capacity import service as S
    sid = world.shipments(1)[0]
    claim_id = book(world, clock, settings, sid)
    real = S._load_booking

    def vanished(conn, ref, lock=False):  # the delete committed between the unlocked read and the locked reload
        return None if lock else real(conn, ref, lock)

    monkeypatch.setattr(S, "_load_booking", vanished)
    with pytest.raises(S.Refusal) as exc:
        with db.transaction(world.engine) as conn:
            S.expire_hold_in_tx(conn, clock, settings, actor=Actor("SYSTEM", "sweeper"), claim_id=claim_id)
    assert exc.value.result.outcome == "CLAIM_NOT_FOUND"
    # the real engine-level path returns the typed outcome instead of raising
    res = cap.expire_hold(world.engine, clock, settings, actor=Actor("SYSTEM", "sweeper"),
                          idempotency_key=key("x"), claim_id=claim_id)
    assert res.outcome == "CLAIM_NOT_FOUND"


def test_sweeper_after_delete_of_held_shipment_has_no_errors(world, clock, settings, lead):
    from setuhaul.sweeper import run_once
    sid = world.shipments(1)[0]
    driver = world.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"]
    h = cap.hold_window(world.engine, clock, settings, actor=Actor("DRIVER", driver), idempotency_key=key("h"),
                        shipment_id=sid, **world.window_kwargs(9))
    assert h.outcome == "HELD", h
    assert lead.post(url_of(sid), body(sid)).status_code == 200
    res = cap.expire_hold(world.engine, clock, settings, actor=Actor("SYSTEM", "sweeper"),
                          idempotency_key=key("e"), claim_id=h.claim_id)
    assert res.outcome == "CLAIM_NOT_FOUND"
    report = run_once(world.engine, clock, settings)
    assert not [e for e in report.errors if e[1] == sid], report.errors
