"""B5: every timer of architecture section 11 with a FakeClock: before the threshold nothing happens, at / after
it the action happens exactly once (the sweeper runs twice), and clearing conditions clear. Real PostgreSQL."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import results as R
from setuhaul.pickups.service import record_pickup
from setuhaul.sweeper.alerts import no_show_grace_min
from setuhaul.sweeper.stages import stage_times
from tests.sweeper_fixtures import *  # noqa: F401,F403
from tests.sweeper_fixtures import DRIVER_OF, IST, NOW, OPS_ACTOR, ist, key


def escalations(w, sid, code):
    return w.q("SELECT * FROM escalations WHERE shipment_id = :s AND trigger_code = :c", s=sid, c=code)


# ---- hold expiry -----------------------------------------------------------------------------------------------

def test_hold_expiry_before_at_and_once(ctx):
    (sid,) = ctx.w.shipments()
    h = ctx.hold(sid)
    assert h.expires_at == NOW + timedelta(minutes=ctx.s.hold_ttl_min)
    ctx.c.set(h.expires_at - timedelta(seconds=1))
    assert ctx.sweep(["hold_expiry"]).total == 0
    assert ctx.claim_status(h.claim_id) == "HELD"
    ctx.c.set(h.expires_at)  # exactly at the threshold
    assert ctx.sweep(["hold_expiry"]).get("hold_expiry.EXPIRED") == 1
    assert ctx.claim_status(h.claim_id) == "EXPIRED"
    assert ctx.sweep(["hold_expiry"]).total == 0  # second sweep: nothing to do
    assert ctx.outbox("SLOT_FREED", sid) == 0 and ctx.outbox("HOLD_EXPIRED", sid) == 0  # Q12: internal, not enqueued
    other, = ctx.w.shipments()  # the slot is really free again
    assert ctx.hold(other).outcome == R.HELD


def test_hold_expiry_is_attempt_specific_after_a_new_hold(ctx):
    (sid,) = ctx.w.shipments()
    first = ctx.hold(sid)
    ctx.c.set(first.expires_at)
    ctx.sweep(["hold_expiry"])
    second = ctx.hold(sid)  # same shipment, same slot: a new claim, a new expiry, a new attempt key
    ctx.c.set(second.expires_at)
    assert ctx.sweep(["hold_expiry"]).get("hold_expiry.EXPIRED") == 1
    assert ctx.claim_status(second.claim_id) == "EXPIRED"


# ---- overdue request ----------------------------------------------------------------------------------------------

def test_overdue_request_escalates_once_and_never_cancels(ctx):
    (sid,) = ctx.w.shipments()
    claim_id = ctx.requested(sid)
    due = NOW + timedelta(minutes=ctx.s.request_overdue_min)
    ctx.c.set(due - timedelta(seconds=1))
    assert ctx.sweep(["overdue_request"]).total == 0 and escalations(ctx.w, sid, "E8") == []
    ctx.c.set(due)
    assert ctx.sweep(["overdue_request"]).get("overdue_request.ESCALATED") == 1
    ctx.c.advance(minutes=40)
    assert ctx.sweep(["overdue_request"]).total == 0
    (esc,) = escalations(ctx.w, sid, "E8")
    assert esc["status"] == "OPEN" and esc["handoff"]["summary_code"] == "REQUEST_OVERDUE"
    assert ctx.claim_status(claim_id) == "REQUESTED"  # never cancelled or changed
    # ops resolves it; the problem is still there, but it was escalated once and stays that way
    with ctx.e.begin() as c:
        c.execute(text("UPDATE escalations SET status = 'RESOLVED', resolved_at = :n WHERE escalation_id = :i"),
                  {"n": ctx.c.now(), "i": esc["escalation_id"]})
    ctx.c.advance(minutes=10)
    assert ctx.sweep(["overdue_request"]).total == 0
    assert len(escalations(ctx.w, sid, "E8")) == 1 and ctx.claim_status(claim_id) == "REQUESTED"


# ---- cancel prompt expiry -------------------------------------------------------------------------------------------

def test_cancel_prompt_expiry(ctx):
    a, b = ctx.w.shipments(2)
    cid_a = ctx.booked(a, 9)
    cid_b = ctx.booked(b, 10)
    prep_a = cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(a), idempotency_key=key(), claim_id=cid_a)
    prep_b = cap.prepare_cancel(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(b), idempotency_key=key(), claim_id=cid_b)
    assert prep_a.outcome == R.CANCEL_PREPARED and prep_a.token_expires_at == NOW + timedelta(minutes=5)
    # b's prompt is answered (token used): it must never be marked expired
    done = cap.cancel_booking(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(b), idempotency_key=key(), token=prep_b.token,
                              explicit_yes=True)
    assert done.outcome == R.CANCELLED
    ctx.c.set(prep_a.token_expires_at - timedelta(seconds=1))
    assert ctx.sweep(["cancel_prompt_expiry"]).total == 0
    ctx.c.set(prep_a.token_expires_at)
    assert ctx.sweep(["cancel_prompt_expiry"]).get("cancel_prompt_expiry.EXPIRED") == 1
    assert ctx.sweep(["cancel_prompt_expiry"]).total == 0
    assert ctx.outbox("CANCEL_PROMPT_EXPIRED", a) == 1 and ctx.outbox("CANCEL_PROMPT_EXPIRED", b) == 0
    assert ctx.claim_status(cid_a) == "CONFIRMED"  # booking untouched: "No changes made"
    assert ctx.w.count("cancel_confirmations", "token = :t AND expired_at IS NOT NULL", t=prep_a.token) == 1
    late = cap.cancel_booking(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(a), idempotency_key=key(), token=prep_a.token,
                              explicit_yes=True)
    assert late.outcome == R.TOKEN_INVALID and ctx.claim_status(cid_a) == "CONFIRMED"


# ---- pickup overdue -----------------------------------------------------------------------------------------------------

def test_pickup_overdue_alert_and_e3_once_then_clears_on_pickup(ctx):
    (sid,) = ctx.w.shipments()
    with ctx.e.begin() as c:  # not departed yet: planned for 06:00
        c.execute(text("UPDATE shipments SET current_status = 'ASSIGNED', actual_departure_ts = NULL, "
                       "planned_departure_ts = :p WHERE shipment_id = :s"), {"p": NOW, "s": sid})
    due = NOW + timedelta(minutes=ctx.s.pickup_overdue_min)
    ctx.c.set(due - timedelta(seconds=1))
    assert ctx.sweep(["pickup_overdue"]).total == 0 and ctx.alerts("PICKUP_OVERDUE", sid) == []
    ctx.c.set(due)
    rep = ctx.sweep(["pickup_overdue"])
    assert rep.get("alert.PICKUP_OVERDUE.RAISED") == 1
    assert ctx.sweep(["pickup_overdue"]).total == 0
    assert len(ctx.alerts("PICKUP_OVERDUE", sid)) == 1 and len(escalations(ctx.w, sid, "E3")) == 1
    assert ctx.alerts("PICKUP_OVERDUE", sid)[0]["details"]["threshold_min"] == ctx.s.pickup_overdue_min
    with ctx.e.begin() as c:
        r = record_pickup(c, ctx.c, shipment_id=sid, source="OPS_MANUAL", departure_ts=due,
                          reported_order_reference=None, recorded_by="ops-1", idempotency_key=key("pick"))
    assert r.outcome == "ACCEPTED"
    assert ctx.sweep(["pickup_overdue"]).get("alert.PICKUP_OVERDUE.CLEARED") == 1
    assert ctx.alerts("PICKUP_OVERDUE", sid, open_only=True) == [] and len(escalations(ctx.w, sid, "E3")) == 1


# ---- no-show --------------------------------------------------------------------------------------------------------------

def test_no_show_default_grace_and_once(ctx):
    (sid,) = ctx.w.shipments()
    claim_id = ctx.booked(sid, 9)
    grace = 30  # facilities.checkin_grace_min default (no NO_SHOW_GRACE_MIN rule on this world)
    ctx.c.set(ist(9) + timedelta(minutes=grace) - timedelta(seconds=1))
    assert ctx.sweep(["no_show"]).total == 0 and ctx.claim_status(claim_id) == "CONFIRMED"
    ctx.c.set(ist(9) + timedelta(minutes=grace))
    assert ctx.sweep(["no_show"]).get("no_show.NO_SHOW") == 1
    assert ctx.sweep(["no_show"]).total == 0
    assert ctx.claim_status(claim_id) == "NO_SHOW"
    assert ctx.outbox("NO_SHOW", sid) == 1 and ctx.w.count("audit_log", "entity_id = :e AND action = 'CLAIM_NO_SHOW'", e=claim_id) == 1


def test_no_show_uses_facility_rule_grace_not_the_column(ctx):
    a, b = ctx.w.shipments(2)
    claim_id = ctx.booked(a, 9)
    with ctx.e.begin() as c:  # rule 20 (like Gurugram) beats the column default of 30
        c.execute(text("INSERT INTO facility_rules (rule_id, facility_id, rule_type, rule_value, description, "
                       "effective_from, active_flag) VALUES (:i, :f, 'NO_SHOW_GRACE_MIN', '20', 'x', '2026-01-01', true)"),
                  {"i": f"R-{ctx.w.n}", "f": ctx.w.facility_id})
    ctx.at(9, 19, 59)
    assert ctx.sweep(["no_show"]).total == 0
    ctx.c.set(ist(9, 20))
    assert ctx.sweep(["no_show"]).get("no_show.NO_SHOW") == 1 and ctx.claim_status(claim_id) == "NO_SHOW"


def test_no_show_grace_of_the_seeded_facilities(engine):
    when = ist(8, day=4)
    with engine.connect() as c:
        fid = {r.city: r.facility_id for r in c.execute(text("SELECT facility_id, city FROM facilities"))}
        assert no_show_grace_min(c, fid["Jaipur"], when) == 30
        assert no_show_grace_min(c, fid["Gurugram"], when) == 20


def test_gate_in_prevents_no_show_event_or_checkin_fallback(ctx):
    a, b = ctx.w.shipments(2)
    ca, cb = ctx.booked(a, 9), ctx.booked(b, 10)
    ctx.stage(a, "GATE_IN", ist(9, 5))  # official event
    with ctx.e.begin() as c:  # seeded-style row: facility_checkins only
        c.execute(text("INSERT INTO facility_checkins (checkin_id, shipment_id, facility_id, gate_in_ts, updated_at) "
                       "VALUES (:i, :s, :f, :g, :n)"), {"i": f"CI-{ctx.w.n}", "s": b, "f": ctx.w.facility_id,
                                                         "g": ist(10, 10), "n": NOW})
    ctx.at(11, 0)
    assert ctx.sweep(["no_show"]).total == 0
    assert ctx.claim_status(ca) == "CONFIRMED" and ctx.claim_status(cb) == "CONFIRMED"


def test_undone_gate_in_does_not_count(ctx):
    (sid,) = ctx.w.shipments()
    claim_id = ctx.booked(sid, 9)
    ctx.stage(sid, "GATE_IN", ist(9, 1), undone=True)
    ctx.at(9, 30)
    assert ctx.sweep(["no_show"]).get("no_show.NO_SHOW") == 1 and ctx.claim_status(claim_id) == "NO_SHOW"


# ---- not at gate ---------------------------------------------------------------------------------------------------------------

def test_not_at_gate_alert_clears_on_gate_in(ctx):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, 9)
    start = ist(9) - timedelta(minutes=ctx.s.arrive_by_buffer_min)
    ctx.c.set(start - timedelta(seconds=1))
    assert ctx.sweep(["not_at_gate"]).total == 0
    ctx.c.set(start)
    assert ctx.sweep(["not_at_gate"]).get("alert.NOT_AT_GATE.RAISED") == 1
    assert ctx.sweep(["not_at_gate"]).total == 0
    assert len(ctx.alerts("NOT_AT_GATE", sid)) == 1
    ctx.stage(sid, "GATE_IN", ist(9, 2))
    ctx.at(9, 3)
    assert ctx.sweep(["not_at_gate"]).get("alert.NOT_AT_GATE.CLEARED") == 1
    assert ctx.alerts("NOT_AT_GATE", sid, open_only=True) == []


def test_not_at_gate_clears_on_no_show(ctx):
    (sid,) = ctx.w.shipments()
    claim_id = ctx.booked(sid, 9)
    ctx.at(9, 5)
    ctx.sweep(["not_at_gate"])
    assert len(ctx.alerts("NOT_AT_GATE", sid, open_only=True)) == 1
    ctx.at(9, 30)
    rep = ctx.sweep()  # a full sweep: the no-show runs before the alert reconciliation
    assert rep.get("no_show.NO_SHOW") >= 1 and ctx.claim_status(claim_id) == "NO_SHOW"
    assert ctx.alerts("NOT_AT_GATE", sid, open_only=True) == []
    assert not rep.errors


# ---- yard wait / unload overrun / gate out ---------------------------------------------------------------------------------

def test_long_yard_wait_clears_on_dock_in(ctx):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, 9)
    ctx.stage(sid, "GATE_IN", ist(9, 0), dock=None)
    limit = ist(9) + timedelta(minutes=ctx.s.yard_wait_alert_min)
    ctx.c.set(limit - timedelta(seconds=1))
    assert ctx.sweep(["yard_and_unload"]).total == 0
    ctx.c.set(limit)
    assert ctx.sweep(["yard_and_unload"]).get("alert.LONG_YARD_WAIT.RAISED") == 1
    assert ctx.sweep(["yard_and_unload"]).total == 0 and len(ctx.alerts("LONG_YARD_WAIT", sid)) == 1
    ctx.stage(sid, "DOCK_IN", limit + timedelta(minutes=1))
    ctx.c.advance(minutes=2)
    assert ctx.sweep(["yard_and_unload"]).get("alert.LONG_YARD_WAIT.CLEARED") == 1


def test_unload_overrun_and_next_booking_at_risk(ctx):
    a, b = ctx.w.shipments(2)  # unload 45 min each, same dock
    ctx.booked(a, 9)
    cb = ctx.booked(b, 10)
    ctx.stage(a, "GATE_IN", ist(8, 55), dock=None)
    ctx.stage(a, "DOCK_IN", ist(9, 0))
    limit = ist(9) + timedelta(minutes=45 + ctx.s.unload_overrun_min)
    ctx.c.set(limit - timedelta(seconds=1))
    assert ctx.sweep(["yard_and_unload"]).total == 0
    ctx.c.set(limit)
    rep = ctx.sweep(["yard_and_unload"])
    assert rep.get("alert.UNLOAD_OVERRUN.RAISED") == 1 and rep.get("alert.NEXT_BOOKING_AT_RISK.RAISED") == 1
    assert ctx.sweep(["yard_and_unload"]).total == 0
    over = ctx.alerts("UNLOAD_OVERRUN", a)[0]
    assert over["dock_id"] == ctx.w.dock_ids[0] and over["details"]["minutes_over"] == ctx.s.unload_overrun_min
    risk = ctx.alerts("NEXT_BOOKING_AT_RISK")[0]
    assert risk["shipment_id"] == b and risk["details"]["claim_id"] == cb and risk["details"]["overrun_shipment_id"] == a
    ctx.stage(a, "UNLOAD_END", limit + timedelta(minutes=1))
    ctx.c.advance(minutes=2)
    rep = ctx.sweep(["yard_and_unload"])
    assert rep.get("alert.UNLOAD_OVERRUN.CLEARED") == 1 and rep.get("alert.NEXT_BOOKING_AT_RISK.CLEARED") == 1
    assert all(x["alert_type"] not in ("UNLOAD_OVERRUN", "NEXT_BOOKING_AT_RISK") for x in ctx.alerts(open_only=True))


def test_gate_out_missing_clears_on_gate_out(ctx):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, 9)
    ctx.stage(sid, "UNLOAD_END", ist(10, 0))
    limit = ist(10) + timedelta(minutes=ctx.s.gate_out_missing_min)
    ctx.c.set(limit - timedelta(seconds=1))
    assert ctx.sweep(["gate_out_missing"]).total == 0
    ctx.c.set(limit)
    assert ctx.sweep(["gate_out_missing"]).get("alert.GATE_OUT_MISSING.RAISED") == 1
    assert ctx.sweep(["gate_out_missing"]).total == 0
    ctx.stage(sid, "GATE_OUT", limit + timedelta(minutes=1))
    ctx.c.advance(minutes=2)
    assert ctx.sweep(["gate_out_missing"]).get("alert.GATE_OUT_MISSING.CLEARED") == 1


# ---- driver reports -----------------------------------------------------------------------------------------------------------

def test_driver_report_not_recorded_clears_when_staff_record_and_never_moves_a_stage(ctx):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, 9)
    ctx.driver_report(sid, "GATE_IN", ist(9, 0))
    limit = ist(9) + timedelta(minutes=ctx.s.driver_report_unrecorded_min)
    ctx.c.set(limit - timedelta(seconds=1))
    assert ctx.sweep(["driver_reports"]).total == 0
    ctx.c.set(limit)
    assert ctx.sweep(["driver_reports"]).get("alert.DRIVER_REPORT_NOT_RECORDED.RAISED") == 1
    assert ctx.sweep(["driver_reports"]).total == 0
    # the driver's report is evidence only: no stage moved, no event written, even after many sweeps
    ctx.c.advance(hours=3)
    ctx.sweep()
    with ctx.e.connect() as c:
        assert stage_times(c, [sid])[sid]["gate_in"] is None
    assert ctx.w.count("facility_events", "shipment_id = :s", s=sid) == 0
    assert ctx.w.count("facility_checkins", "shipment_id = :s", s=sid) == 0
    ctx.stage(sid, "GATE_IN", ist(9, 5))  # staff record it (5 min apart: no gap alert)
    assert ctx.sweep(["driver_reports"]).get("alert.DRIVER_REPORT_NOT_RECORDED.CLEARED") == 1
    assert ctx.alerts("DRIVER_STAFF_TIME_GAP", sid) == []


def test_driver_staff_gap_boundary_and_kept_as_evidence(ctx):
    a, b = ctx.w.shipments(2)
    for sid, minutes in ((a, ctx.s.driver_staff_gap_min), (b, ctx.s.driver_staff_gap_min + 1)):
        ctx.driver_report(sid, "DOCK_IN", ist(9, 0))
        ctx.stage(sid, "DOCK_IN", ist(9, 0) + timedelta(minutes=minutes))
    ctx.at(9, 30)
    assert ctx.sweep(["driver_reports"]).get("alert.DRIVER_STAFF_TIME_GAP.RAISED") == 1  # exactly 15 is not a gap
    assert ctx.alerts("DRIVER_STAFF_TIME_GAP", a) == [] and len(ctx.alerts("DRIVER_STAFF_TIME_GAP", b)) == 1
    assert ctx.sweep(["driver_reports"]).total == 0
    ctx.c.advance(hours=5)  # evidence: it does not clear
    ctx.sweep(["driver_reports"])
    assert len(ctx.alerts("DRIVER_STAFF_TIME_GAP", b, open_only=True)) == 1


def test_delivered_report_matches_unload_end(ctx):
    (sid,) = ctx.w.shipments()
    ctx.driver_report(sid, "DELIVERED", ist(10, 0))
    ctx.at(10, 10)
    assert ctx.sweep(["driver_reports"]).get("alert.DRIVER_REPORT_NOT_RECORDED.RAISED") == 1
    ctx.stage(sid, "UNLOAD_END", ist(10, 2))
    assert ctx.sweep(["driver_reports"]).get("alert.DRIVER_REPORT_NOT_RECORDED.CLEARED") == 1


# ---- booking unfit --------------------------------------------------------------------------------------------------------------

def test_booking_unfit_alert_raised_and_cleared_when_fixed(ctx):
    (sid,) = ctx.w.shipments()
    claim_id = ctx.booked(sid, 9)
    assert ctx.sweep(["booking_unfit"]).total == 0
    assert ctx.alerts("BOOKING_UNFIT", sid) == []  # fits: 45 + 5 in 60
    with ctx.e.begin() as c:  # the load grows to 80 min: the 60-minute booking no longer fits
        c.execute(text("UPDATE shipments SET expected_unload_min = 80 WHERE shipment_id = :s"), {"s": sid})
    assert ctx.sweep(["booking_unfit"]).get("alert.BOOKING_UNFIT.RAISED") == 1
    (alert,) = ctx.alerts("BOOKING_UNFIT", sid)
    assert alert["details"]["claim_id"] == claim_id and "UNLOAD_EXCEEDS_SLOT" in alert["details"]["reasons"]
    assert ctx.claim_status(claim_id) == "CONFIRMED"  # flagged, never changed
    assert ctx.sweep(["booking_unfit"]).get("alert.BOOKING_UNFIT.RAISED") == 0
    with ctx.e.begin() as c:
        c.execute(text("UPDATE shipments SET expected_unload_min = 45 WHERE shipment_id = :s"), {"s": sid})
    ctx.sweep(["booking_unfit"])
    assert ctx.alerts("BOOKING_UNFIT", sid, open_only=True) == []


def test_booking_unfit_on_the_seed_flags_exactly_the_reported_bookings(engine):
    from setuhaul.capacity.report import booking_fit_report
    from setuhaul.clock import FakeClock
    from setuhaul.config import Settings
    from setuhaul.sweeper import run_once
    from tests.conftest import SEED_CLOCK_START

    s, clk = Settings(), FakeClock(SEED_CLOCK_START)
    snap = lambda: (  # noqa: E731
        engine.connect().execute(text("SELECT claim_id, status, updated_at FROM capacity_claims ORDER BY claim_id")).all(),
        engine.connect().execute(text("SELECT appointment_id, appointment_status, updated_at FROM appointments "
                                      "ORDER BY appointment_id")).all())
    before = snap()
    with engine.connect() as c:
        expected = {u.claim_id: u for u in booking_fit_report(c, clk.now(), s)}
    assert len(expected) == 9
    try:
        rep = run_once(engine, clk, s, jobs=["booking_unfit"])
        assert rep.get("alert.BOOKING_UNFIT.RAISED") == 9 and not rep.errors
        assert run_once(engine, clk, s, jobs=["booking_unfit"]).total == 0  # once
        with engine.connect() as c:
            rows = c.execute(text("SELECT shipment_id, details FROM ops_alerts WHERE alert_type = 'BOOKING_UNFIT' "
                                  "AND cleared_at IS NULL")).all()
        assert {r.details["claim_id"] for r in rows} == set(expected)
        assert all(r.details["reasons"] for r in rows)
        assert snap() == before  # nothing else changed
    finally:
        with engine.begin() as c:
            c.execute(text("DELETE FROM ops_alerts"))
