"""B6: priority reschedule. Real PostgreSQL, FakeClock. The rule matrix (one pass and one fail per 9b row), the
happy-path end state, rollback proof, idempotency, concurrency and tracing. The invariant check runs after every
test (autouse fixture from capacity_fixtures)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import reschedule as RS
from setuhaul.capacity import results as R
from setuhaul.capacity import service as S
from setuhaul.capacity.states import ActorNotAllowed
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.feasibility.engine import FeasibilityResult
from setuhaul.ledger import write_audit
from setuhaul.tracing import configure_tracing
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, IST, NOW, OPS_ACTOR, SYS_ACTOR, ist, key
from tests.test_capacity_bookings import Ctx
from tests.test_capacity_concurrency import race


# ---------------------------------------------------------------------------------------------- helpers

def set_priority(w, sid, code):
    with w.engine.begin() as c:
        c.execute(text("UPDATE shipments SET priority_code = :p WHERE shipment_id = :s"), {"p": code, "s": sid})


def default_priority(w, sid):
    with w.engine.begin() as c:
        c.execute(text("UPDATE order_checks SET priority_defaulted = true WHERE shipment_id = :s AND is_current"),
                  {"s": sid})


def gate_in(w, sid, at=NOW):
    with w.engine.begin() as c:
        c.execute(text("""INSERT INTO facility_checkins (checkin_id, shipment_id, facility_id, gate_in_ts, updated_at)
                          VALUES (:i, :s, :f, :t, :t)"""), {"i": f"CHK-{sid}", "s": sid, "f": w.facility_id, "t": at})


class Scn:
    """One facility, one dock, hourly slots 08-14. N (NORMAL) is booked at `n_hour`, P (CRITICAL) has nothing."""

    def __init__(self, make_world, cap_engine, clock, settings, *, docks=1, hours=range(8, 14), slot_minutes=60,
                 n_unload=45, p_unload=45, n_hour=9, alt_hour=11, p_prio="CRITICAL", n_prio="NORMAL"):
        self.w = make_world(docks=docks, hours=hours, slot_minutes=slot_minutes)
        self.ctx = Ctx(self.w, cap_engine, clock, settings)
        self.e, self.c, self.s = cap_engine, clock, settings
        (self.n,) = self.w.shipments(1, unload_min=n_unload)
        (self.p,) = self.w.shipments(1, unload_min=p_unload)
        set_priority(self.w, self.p, p_prio)
        set_priority(self.w, self.n, n_prio)
        self.n_claim = cap.book_initial(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(),
                                        shipment_id=self.n, start_slot_id=self.w.slot(0, n_hour)).claim_id
        self.n_slot = self.w.slot(0, n_hour)
        self.alt = self.w.slot(0, alt_hour)

    def go(self, *, actor=OPS_ACTOR, p=None, claim=None, alt="default", reason=None, k=None, settings=None):
        return cap.priority_reschedule(
            self.e, self.c, settings or self.s, actor=actor, idempotency_key=k or key("pr"),
            priority_shipment_id=p or self.p, moved_claim_id=claim or self.n_claim,
            alternative_slot_id=self.alt if alt == "default" else alt, reason=reason)

    def claim_rows(self, sid):
        return self.w.q("SELECT * FROM capacity_claims WHERE shipment_id = :s ORDER BY created_at, run_index", s=sid)


@pytest.fixture
def scn(make_world, cap_engine, clock, settings):
    return Scn(make_world, cap_engine, clock, settings)


def snapshot(w, sids):
    return {
        "claims": [dict(r) for r in w.q("""SELECT claim_id::text, booking_ref::text, run_index, run_length, status,
                   slot_id, appointment_id, end_reason, replaces_claim_id::text, updated_at, shipment_id
                   FROM capacity_claims WHERE shipment_id = ANY(:s) ORDER BY claim_id""", s=list(sids))],
        "appts": [dict(r) for r in w.q("""SELECT appointment_id, shipment_id, slot_id, appointment_status, is_current,
                   cancellation_reason, replaced_appointment_id, booking_source, updated_at FROM appointments
                   WHERE shipment_id = ANY(:s) ORDER BY appointment_id""", s=list(sids))],
        "audit": w.count("audit_log", "shipment_id = ANY(:s)", s=list(sids)),
        "outbox": w.count("outbox", "shipment_id = ANY(:s)", s=list(sids)),
    }


def untouched(scn, result, outcome, reason=None):
    assert result.outcome == outcome, result
    if reason is not None:
        assert reason in result.reasons, result.reasons


# ---------------------------------------------------------------------------------------------- happy path

def test_happy_path_end_state(scn):
    w = scn.w
    before_n_appt = scn.w.one("SELECT appointment_id FROM appointments WHERE shipment_id = :s", s=scn.n)["appointment_id"]
    r = scn.go(reason="Critical medical load")
    assert r.outcome == R.RESCHEDULED and r.shipment_id == scn.p and r.status == "CONFIRMED"
    # N: old booking cancelled with the priority reschedule marker, new confirmed run on the alternative
    old = w.claim(scn.n_claim)
    assert (old["status"], old["end_reason"]) == ("CANCELLED", "RESCHEDULED_BY_FACILITY")
    old_appt = w.appt(before_n_appt)
    assert (old_appt["appointment_status"], old_appt["cancellation_reason"], old_appt["is_current"]) == (
        "CANCELLED", "PRIORITY_RESCHEDULE", False)
    n_new = w.claim(r.detail["moved_claim_id"])
    assert (n_new["status"], n_new["slot_id"], str(n_new["replaces_claim_id"])) == ("CONFIRMED", scn.alt, scn.n_claim)
    n_appt = w.appt(n_new["appointment_id"])
    assert (n_appt["appointment_status"], n_appt["booking_source"], n_appt["is_current"],
            n_appt["replaced_appointment_id"]) == ("CONFIRMED", "MANUAL_OVERRIDE", True, before_n_appt)
    # P: confirmed on N's old slot
    p_claim = w.claim(r.claim_id)
    assert (p_claim["status"], p_claim["slot_id"]) == ("CONFIRMED", scn.n_slot)
    p_appt = w.appt(p_claim["appointment_id"])
    assert (p_appt["appointment_status"], p_appt["booking_source"], p_appt["is_current"]) == (
        "CONFIRMED", "MANUAL_OVERRIDE", True)
    # audit (who, why) and outbox
    a = w.one("SELECT actor_type, actor_ref, reason, after FROM audit_log WHERE action = 'PRIORITY_RESCHEDULE' "
              "AND shipment_id = :s", s=scn.n)
    assert (a["actor_type"], a["actor_ref"], a["reason"]) == ("OPS", "ops-1", "Critical medical load")
    assert a["after"]["priority_shipment_id"] == scn.p
    assert w.count("audit_log", "action = 'PRIORITY_RESCHEDULE_GRANTED' AND shipment_id = :s", s=scn.p) == 1
    moved = w.one("SELECT payload FROM outbox WHERE event_type = 'BOOKING_MOVED' AND shipment_id = :s", s=scn.n)
    assert moved["payload"]["reason_code"] == "RESCHEDULED_BY_FACILITY" and moved["payload"]["slot_id"] == scn.alt
    assert w.count("outbox", "event_type = 'BOOKING_CONFIRMED' AND shipment_id = :s", s=scn.p) == 1
    # the old slot was taken over at once: no SLOT_FREED for it
    assert w.count("outbox", "event_type = 'SLOT_FREED' AND payload->>'slot_id' = :slot", slot=scn.n_slot) == 0


def test_moved_drivers_messages_never_reveal_the_other_load(scn):
    scn.go(reason="Private clinical reason text")
    rows = scn.w.q("SELECT event_type, payload FROM outbox WHERE shipment_id = :s", s=scn.n)
    blob = json.dumps([dict(r) for r in rows], default=str)
    assert scn.p not in blob and "CRITICAL" not in blob and "priority" not in blob.lower()
    assert "Private clinical" not in blob  # the free-text reason lives in the audit row only
    assert {r["event_type"] for r in rows} == {"BOOKING_CONFIRMED", "BOOKING_MOVED"}  # BOOKING_RELEASED_FOR_MOVE is internal: never enqueued (Q12)


def test_priority_loads_own_hold_and_booking_are_released_in_the_same_transaction(scn):
    ctx, w = scn.ctx, scn.w
    old = ctx.confirmed(scn.p, 12)  # P already has a confirmed booking ...
    held = ctx.hold(scn.p, 10)  # ... and a pending rebook hold
    assert held.outcome == R.HELD
    r = scn.go()
    assert r.outcome == R.RESCHEDULED
    assert w.claim(old)["status"] == "CANCELLED" and w.claim(old)["end_reason"] == "REBOOK_SWAP"
    assert w.claim(held.claim_id)["status"] == "RELEASED"
    assert str(w.claim(r.claim_id)["replaces_claim_id"]) == old
    assert w.appt(w.claim(r.claim_id)["appointment_id"])["replaced_appointment_id"] == w.claim(old)["appointment_id"]
    assert w.count("capacity_claims", "shipment_id = :s AND status IN ('HELD','REQUESTED','CONFIRMED')", s=scn.p) == 1
    # P's old slot is free again for others
    assert w.count("outbox", "event_type = 'SLOT_FREED' AND shipment_id = :s", s=scn.p) == 0  # Q12: internal event, not enqueued (see audit_log)


def test_replay_returns_the_original_result_and_changes_nothing_more(scn):
    k = key("replay")
    first = scn.go(k=k)
    snap = snapshot(scn.w, [scn.n, scn.p])
    again = scn.go(k=k)
    assert again.replayed is True and again.claim_id == first.claim_id and again.outcome == R.RESCHEDULED
    assert snapshot(scn.w, [scn.n, scn.p]) == snap


def test_same_key_with_a_different_request_is_refused(scn):
    k = key("reuse")
    scn.go(k=k)
    clash = scn.go(k=k, alt=scn.w.slot(0, 12))
    assert clash.outcome == R.IDEMPOTENCY_KEY_REUSED


def test_a_refusal_is_not_stored_so_the_same_key_can_be_retried_with_a_reason(scn, clock):
    gate_in(scn.w, scn.n)
    k = key("retry")
    first = scn.go(k=k)
    assert first.outcome == R.REASON_REQUIRED
    second = scn.go(k=k, reason="Truck is in the yard but the load is urgent")
    assert second.outcome == R.RESCHEDULED and not second.replayed


# ---------------------------------------------------------------------------------------------- 9b rule matrix
# Row: priority defaulted -> excluded

def test_rule_defaulted_priority_is_never_moved__fail(scn):
    default_priority(scn.w, scn.n)
    snap = snapshot(scn.w, [scn.n, scn.p])
    untouched(scn, scn.go(), R.NOT_ELIGIBLE, "PRIORITY_DEFAULTED")
    assert snapshot(scn.w, [scn.n, scn.p]) == snap


def test_rule_defaulted_priority__pass_when_the_real_value_arrived(scn):
    default_priority(scn.w, scn.n)
    with scn.w.engine.begin() as c:  # planning sent the real value: flag cleared
        c.execute(text("UPDATE order_checks SET priority_defaulted = false WHERE shipment_id = :s AND is_current"),
                  {"s": scn.n})
    assert scn.go().outcome == R.RESCHEDULED


def test_rule_defaulted_priority_load_cannot_displace_anyone(scn):
    default_priority(scn.w, scn.p)  # P's priority is a guess too
    untouched(scn, scn.go(), R.NOT_ELIGIBLE, "P_PRIORITY_DEFAULTED")


# Row: unloading -> excluded

def test_rule_unloading_is_excluded__fail(scn):
    cap.start_unloading(scn.e, scn.c, scn.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=scn.n_claim)
    snap = snapshot(scn.w, [scn.n, scn.p])
    untouched(scn, scn.go(), R.NOT_ELIGIBLE, "UNLOADING")
    assert snapshot(scn.w, [scn.n, scn.p]) == snap


def test_rule_unloading__pass_when_not_unloading(scn):
    assert scn.w.claim(scn.n_claim)["status"] == "CONFIRMED" and scn.go().outcome == R.RESCHEDULED


def test_rule_only_a_confirmed_booking_can_be_moved(scn):
    other = scn.w.shipments(1)[0]
    set_priority(scn.w, other, "LOW")
    requested = scn.ctx.requested(other, 12)
    r = scn.go(claim=requested)
    assert r.outcome == R.INVALID_STATE
    assert scn.go(claim="00000000-0000-0000-0000-000000000000").outcome == R.CLAIM_NOT_FOUND


# Row: no confirmed alternative -> excluded

def test_rule_no_alternative_is_excluded__fail_none(scn):
    snap = snapshot(scn.w, [scn.n, scn.p])
    untouched(scn, scn.go(alt=None), R.NOT_ELIGIBLE, "NO_ALTERNATIVE")
    assert snapshot(scn.w, [scn.n, scn.p]) == snap


def test_rule_no_alternative__fail_slot_already_taken(scn):
    (x,) = scn.w.shipments(1)
    scn.ctx.booked(x, 11)
    snap = snapshot(scn.w, [scn.n, scn.p])
    untouched(scn, scn.go(), R.SLOT_NOT_FREE, "ALTERNATIVE_NOT_FREE")
    assert snapshot(scn.w, [scn.n, scn.p]) == snap


def test_rule_no_alternative__fail_not_feasible_for_the_moved_load(scn):
    scn.w.set_slot_status(0, 11, "BLOCKED")
    r = scn.go()
    assert r.outcome == R.NOT_FEASIBLE and r.detail["for"] == "MOVED"
    assert scn.w.claim(scn.n_claim)["status"] == "CONFIRMED"


def test_rule_no_alternative__fail_alternative_is_the_priority_slot_itself(scn):
    r = scn.go(alt=scn.n_slot)
    assert r.outcome == R.SLOT_NOT_FREE and "ALTERNATIVE_OVERLAPS" in r.reasons


def test_rule_no_alternative__pass_free_feasible_alternative(scn):
    assert scn.go().outcome == R.RESCHEDULED


# Row: already moved today -> excluded

def test_rule_moved_today__fail_the_second_move_the_same_day(scn):
    assert scn.go().outcome == R.RESCHEDULED
    n_now = scn.w.one("SELECT claim_id::text AS c FROM capacity_claims WHERE shipment_id = :s AND status = 'CONFIRMED'",
                      s=scn.n)["c"]
    (p2,) = scn.w.shipments(1)
    set_priority(scn.w, p2, "CRITICAL")
    snap = snapshot(scn.w, [scn.n, p2])
    r = scn.go(p=p2, claim=n_now, alt=scn.w.slot(0, 12))
    untouched(scn, r, R.NOT_ELIGIBLE, "MOVED_TODAY")
    assert snapshot(scn.w, [scn.n, p2]) == snap


def test_rule_moved_today__pass_when_the_limit_is_two(scn, settings):
    s2 = Settings(max_moves_per_booking_per_day=2)
    assert scn.go(settings=s2).outcome == R.RESCHEDULED
    n_now = scn.w.one("SELECT claim_id::text AS c FROM capacity_claims WHERE shipment_id = :s AND status = 'CONFIRMED'",
                      s=scn.n)["c"]
    (p2,) = scn.w.shipments(1)
    set_priority(scn.w, p2, "CRITICAL")
    assert scn.go(p=p2, claim=n_now, alt=scn.w.slot(0, 12), settings=s2).outcome == R.RESCHEDULED


def test_moves_are_counted_per_facility_local_day(scn, cap_engine):
    sid = "SHP-DAYCOUNT-1"
    for when in (datetime(2026, 8, 10, 23, 50, tzinfo=IST), datetime(2026, 8, 10, 19, 0, tzinfo=timezone.utc)):
        with cap_engine.begin() as c:  # 19:00 UTC = 00:30 IST on the 11th
            write_audit(c, FakeClock(when), action="PRIORITY_RESCHEDULE", entity_type="capacity_claim",
                        entity_id="x", shipment_id=sid)
    with cap_engine.connect() as c:
        count = lambda now: RS.moves_today(c, sid, "Asia/Kolkata", now)  # noqa: E731
        assert count(datetime(2026, 8, 10, 23, 59, tzinfo=IST)) == 1  # the 23:50 row is today; the 00:30 row is tomorrow
        assert count(datetime(2026, 8, 11, 0, 40, tzinfo=IST)) == 1  # only the 00:30 row is on the 11th; 23:50 is not
        assert count(datetime(2026, 8, 11, 6, 0, tzinfo=IST)) == 1  # the UTC-evening row is on the 11th locally
        assert count(datetime(2026, 8, 12, 6, 0, tzinfo=IST)) == 0


# Row: at gate or under 60 min -> only with a written reason

def test_rule_at_gate_needs_a_written_reason__fail(scn):
    gate_in(scn.w, scn.n)
    snap = snapshot(scn.w, [scn.n, scn.p])
    untouched(scn, scn.go(), R.REASON_REQUIRED, "AT_GATE")
    assert snapshot(scn.w, [scn.n, scn.p]) == snap
    assert scn.go(reason="   ").outcome == R.REASON_REQUIRED  # blank is not a reason


def test_rule_at_gate__pass_with_a_reason_recorded_in_the_audit(scn):
    gate_in(scn.w, scn.n)
    r = scn.go(reason="Insulin shipment, hospital stock out")
    assert r.outcome == R.RESCHEDULED and r.detail["needs_reason"] == ["AT_GATE"]
    a = scn.w.one("SELECT reason FROM audit_log WHERE action = 'PRIORITY_RESCHEDULE' AND shipment_id = :s", s=scn.n)
    assert a["reason"] == "Insulin shipment, hospital stock out"


def test_rule_under_60_minutes_needs_a_written_reason__fail(scn, clock):
    clock.set(ist(8, 30))  # N's slot starts 09:00: 30 minutes away
    snap = snapshot(scn.w, [scn.n, scn.p])
    untouched(scn, scn.go(), R.REASON_REQUIRED, "UNDER_NOTICE")
    assert snapshot(scn.w, [scn.n, scn.p]) == snap


def test_rule_under_60_minutes__pass_with_a_reason(scn, clock):
    clock.set(ist(8, 30))
    assert scn.go(reason="Customer escalation").outcome == R.RESCHEDULED


def test_rule_under_60_minutes__boundary_exactly_60_needs_no_reason(scn, clock):
    clock.set(ist(8, 0))  # slot 09:00: exactly 60 minutes; "under 60" is strict
    assert scn.go().outcome == R.RESCHEDULED


def test_rule_under_60_minutes__a_slot_that_already_started_needs_a_reason(scn, clock):
    clock.set(ist(9, 20))
    assert scn.go().outcome == R.REASON_REQUIRED


# Row: priority comparison and ops only

@pytest.mark.parametrize("p_prio,n_prio,expected,why", [
    ("CRITICAL", "HIGH", R.RESCHEDULED, None),
    ("HIGH", "NORMAL", R.RESCHEDULED, None),
    ("HIGH", "HIGH", R.NOT_ELIGIBLE, "NOT_LOWER_PRIORITY"),
    ("HIGH", "CRITICAL", R.NOT_ELIGIBLE, "NOT_LOWER_PRIORITY"),
    ("NORMAL", "LOW", R.NOT_ELIGIBLE, "P_NOT_PRIORITY_LOAD"),
])
def test_rule_priority_must_be_strictly_higher_and_a_priority_load(make_world, cap_engine, clock, settings,
                                                                    p_prio, n_prio, expected, why):
    sc = Scn(make_world, cap_engine, clock, settings, p_prio=p_prio, n_prio=n_prio)
    r = sc.go()
    untouched(sc, r, expected, why)


@pytest.mark.parametrize("actor", [DRIVER_OF("SHP-W1-001"), SYS_ACTOR])
def test_rule_only_ops_may_reschedule(scn, actor):
    snap = snapshot(scn.w, [scn.n, scn.p])
    with pytest.raises(ActorNotAllowed):
        scn.go(actor=actor)
    assert snapshot(scn.w, [scn.n, scn.p]) == snap


def test_rule_priority_orders_must_be_valid(scn):
    scn.w.invalidate(scn.p)
    assert scn.go().outcome == R.ORDER_NOT_BOOKABLE


def test_a_shipment_cannot_displace_itself(scn):
    assert scn.go(p=scn.n).outcome == R.NOT_ELIGIBLE


# ---------------------------------------------------------------------------------------------- runs (B4.1)

def test_priority_run_longer_than_the_moved_run_takes_the_free_next_slot(make_world, cap_engine, clock, settings):
    sc = Scn(make_world, cap_engine, clock, settings, slot_minutes=30, n_unload=20, p_unload=45, alt_hour=11)
    r = sc.go()
    assert r.outcome == R.RESCHEDULED and r.slot_count == 2
    assert r.window_end - r.window_start == timedelta(minutes=60)
    assert sc.w.claim(r.detail["moved_claim_id"])["run_length"] == 1


def test_priority_run_longer_than_the_moved_run__fail_when_the_next_slot_is_taken(make_world, cap_engine, clock,
                                                                                  settings):
    sc = Scn(make_world, cap_engine, clock, settings, slot_minutes=30, n_unload=20, p_unload=45)
    (x,) = sc.w.shipments(1, unload_min=20)
    assert cap.book_initial(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=x,
                            start_slot_id=sc.w.slot(0, 9, 30)).outcome == R.CONFIRMED
    snap = snapshot(sc.w, [sc.n, sc.p, x])
    r = sc.go()
    untouched(sc, r, R.SLOT_NOT_FREE, "PRIORITY_RUN_NOT_FREE")
    assert snapshot(sc.w, [sc.n, sc.p, x]) == snap


def test_priority_run_shorter_than_the_moved_run_frees_the_tail(make_world, cap_engine, clock, settings):
    sc = Scn(make_world, cap_engine, clock, settings, slot_minutes=30, n_unload=45, p_unload=20)
    assert sc.w.claim(sc.n_claim)["run_length"] == 2
    r = sc.go()
    assert r.outcome == R.RESCHEDULED and r.slot_count == 1
    assert sc.w.claim(r.detail["moved_claim_id"])["run_length"] == 2
    # the tail slot is free again (the SLOT_FREED event is internal and not enqueued, Q12)
    assert sc.w.count("capacity_claims", "slot_id = :s AND status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')",
                      s=sc.w.slot(0, 9, 30)) == 0


def test_priority_load_that_does_not_fit_the_moved_run_is_refused(make_world, cap_engine, clock, settings):
    sc = Scn(make_world, cap_engine, clock, settings)
    with sc.w.engine.begin() as c:
        c.execute(text("UPDATE shipments SET load_weight_kg = 40000 WHERE shipment_id = :s"), {"s": sc.p})
    snap = snapshot(sc.w, [sc.n, sc.p])
    r = sc.go()
    assert r.outcome == R.NOT_FEASIBLE and r.detail["for"] == "PRIORITY"
    assert snapshot(sc.w, [sc.n, sc.p]) == snap  # N had already been released inside the transaction: rolled back


# ---------------------------------------------------------------------------------------------- rollback proof

def test_failed_recheck_for_the_priority_load_rolls_everything_back(scn, monkeypatch):
    real, calls, seen = RS.recheck_run, [], {}

    def flaky(conn, bundle, slot_ids, *a, **kw):
        calls.append(list(slot_ids))
        if len(calls) == 2:  # the priority load's re-check, AFTER N was moved
            seen["n_old"] = conn.execute(text("SELECT status FROM capacity_claims WHERE claim_id = CAST(:c AS uuid)"),
                                         {"c": scn.n_claim}).scalar_one()
            seen["n_new"] = conn.execute(text("SELECT count(*) FROM capacity_claims WHERE shipment_id = :s AND "
                                              "status = 'CONFIRMED'"), {"s": scn.n}).scalar_one()
            return FeasibilityResult(False, False, ("FORCED_FAILURE",), ())
        return real(conn, bundle, slot_ids, *a, **kw)

    monkeypatch.setattr(RS, "recheck_run", flaky)
    snap = snapshot(scn.w, [scn.n, scn.p])
    r = scn.go()
    assert r.outcome == R.NOT_FEASIBLE and r.reasons == ("FORCED_FAILURE",)
    assert seen == {"n_old": "CANCELLED", "n_new": 1}  # the failure really came after step 3
    assert snapshot(scn.w, [scn.n, scn.p]) == snap
    assert scn.w.count("capacity_claims", "slot_id = :s AND status = 'CONFIRMED'", s=scn.n_slot) == 1


def test_a_crash_while_claiming_the_priority_slot_rolls_everything_back(scn, monkeypatch):
    real, n = S._insert_run, []

    def boom(*a, **kw):
        n.append(1)
        if len(n) == 2:  # P's run: N's new booking is already inserted
            raise RuntimeError("disk on fire")
        return real(*a, **kw)

    monkeypatch.setattr(S, "_insert_run", boom)
    snap = snapshot(scn.w, [scn.n, scn.p])
    with pytest.raises(RuntimeError):
        scn.go()
    assert len(n) == 2 and snapshot(scn.w, [scn.n, scn.p]) == snap


def test_a_taken_alternative_slot_rolls_back_all_changes(scn, monkeypatch):
    """The alternative looks free at the checks but a rival claim exists when N's run is inserted."""
    (x,) = scn.w.shipments(1)
    real = S._insert_appointment
    state = {"done": False}

    def rival_first(conn, clock, **kw):
        if kw["shipment_id"] == scn.n and not state["done"]:
            state["done"] = True  # a claim on the alternative slot appears (same transaction, as a stand-in rival)
            S._insert_run(conn, shipment_id=x, slot_ids=[scn.alt], status="HELD", now=clock.now(),
                          actor=S.Actor("DRIVER", "rival"), idempotency_key=None,
                          expires_at=clock.now() + timedelta(minutes=10))
        return real(conn, clock, **kw)

    monkeypatch.setattr(S, "_insert_appointment", rival_first)
    snap = snapshot(scn.w, [scn.n, scn.p, x])
    r = scn.go()
    untouched(scn, r, R.SLOT_NOT_FREE, "ALTERNATIVE_NOT_FREE")
    assert snapshot(scn.w, [scn.n, scn.p, x]) == snap


# ---------------------------------------------------------------------------------------------- concurrency

def test_reschedule_racing_a_driver_hold_on_the_alternative_slot_has_exactly_one_winner(make_world, cap_engine, clock,
                                                                                          settings):
    wins = {"resched": 0, "hold": 0}
    for _ in range(8):
        sc = Scn(make_world, cap_engine, clock, settings, hours=range(8, 12), alt_hour=8)
        for h in (10, 11):
            sc.w.set_slot_status(0, h, "BLOCKED")  # the 08:00 slot is the only free one
        (x,) = sc.w.shipments(1)
        results = race([
            lambda: sc.go(),
            lambda: cap.hold_window(cap_engine, clock, settings, actor=DRIVER_OF(x), idempotency_key=key(),
                                    shipment_id=x, **sc.w.window_kwargs(8, with_end=False)),
        ])
        resched, hold = results
        assert (resched.outcome == R.RESCHEDULED) != (hold.outcome == R.HELD), (resched, hold)
        active = sc.w.count("capacity_claims", "slot_id = :s AND status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')",
                            s=sc.alt)
        assert active == 1
        if resched.outcome == R.RESCHEDULED:
            wins["resched"] += 1
            assert hold.outcome in (R.WINDOW_TAKEN, R.NOT_FEASIBLE)
            assert sc.w.claim(resched.claim_id)["slot_id"] == sc.n_slot and sc.w.claim(sc.n_claim)["status"] == "CANCELLED"
        else:
            wins["hold"] += 1
            assert resched.outcome == R.SLOT_NOT_FREE
            snap = sc.w.claim(sc.n_claim)
            assert snap["status"] == "CONFIRMED"
            assert sc.w.count("capacity_claims", "shipment_id = :s", s=sc.p) == 0
    assert sum(wins.values()) == 8


def test_two_reschedules_for_the_same_booking_move_it_once(make_world, cap_engine, clock, settings):
    sc = Scn(make_world, cap_engine, clock, settings)
    (p2,) = sc.w.shipments(1)
    set_priority(sc.w, p2, "CRITICAL")
    a, b = race([lambda: sc.go(), lambda: sc.go(p=p2, alt=sc.w.slot(0, 12))])
    outcomes = sorted([a.outcome, b.outcome])
    assert outcomes[0] in (R.INVALID_STATE, R.NOT_ELIGIBLE) and outcomes[1] == R.RESCHEDULED, outcomes
    assert sc.w.count("audit_log", "action = 'PRIORITY_RESCHEDULE' AND shipment_id = :s", s=sc.n) == 1


# ---------------------------------------------------------------------------------------------- tracing

def test_reschedule_and_proposal_run_in_spans_with_the_priority_shipment_as_trace_id(scn):
    from setuhaul.scheduling import propose_priority_moves
    exporter = InMemorySpanExporter()
    configure_tracing(exporter)
    try:
        with scn.e.connect() as c:
            proposal = propose_priority_moves(c, scn.p, scn.w.facility_id, scn.c.now(), scn.s)
        assert proposal.outcome == R.OK
        r = scn.go(reason="Free text that must not become a span attribute")
        spans = {s.name: s for s in exporter.get_finished_spans()}
    finally:
        configure_tracing(None)
    prop = spans["scheduling.propose_priority_moves"]
    assert prop.attributes["shipment_id"] == scn.p and prop.attributes["outcome"] == R.OK
    outer, inner = spans["capacity.priority_reschedule"], spans["capacity.priority_reschedule.apply"]
    assert outer.attributes["shipment_id"] == scn.p and outer.attributes["outcome"] == R.RESCHEDULED
    assert inner.attributes["shipment_id"] == scn.p and inner.parent.span_id == outer.context.span_id
    blob = json.dumps([dict(s.attributes) for s in spans.values()], default=str)
    assert "Free text" not in blob and r.outcome == R.RESCHEDULED
