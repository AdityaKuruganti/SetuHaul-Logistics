"""B5 review fixes: exact gap, unbooked gate-ins, batch limit, per-booking guard and cadence, concurrency of offers,
literal LIKE characters, NEXT_BOOKING_AT_RISK only for confirmed bookings."""
from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.sweeper import run_once
from setuhaul.sweeper.runner import SweepReport
from setuhaul.sweeper.stages import stage_times
from tests.sweeper_fixtures import *  # noqa: F401,F403
from tests.sweeper_fixtures import ist


def test_driver_staff_gap_is_exact_not_floored(ctx):
    a, b, c_ = ctx.w.shipments(3)
    for sid, extra in ((a, timedelta(minutes=15)), (b, timedelta(minutes=15, seconds=59)),
                       (c_, timedelta(minutes=15, seconds=1))):
        ctx.driver_report(sid, "DOCK_IN", ist(9, 0))
        ctx.stage(sid, "DOCK_IN", ist(9, 0) + extra)
    ctx.at(9, 30)
    assert ctx.sweep(["driver_reports"]).get("alert.DRIVER_STAFF_TIME_GAP.RAISED") == 2
    assert ctx.alerts("DRIVER_STAFF_TIME_GAP", a) == []  # exactly 15:00 is not a gap
    assert len(ctx.alerts("DRIVER_STAFF_TIME_GAP", b)) == 1  # 15:59 is
    assert len(ctx.alerts("DRIVER_STAFF_TIME_GAP", c_)) == 1  # so is 15:01


def test_unbooked_gate_in_does_not_prevent_no_show_or_not_at_gate(ctx):
    a, b = ctx.w.shipments(2)
    ca, cb = ctx.booked(a, 9), ctx.booked(b, 10)
    ctx.stage(a, "GATE_IN", ist(9, 5), unbooked=True)  # recorded without a confirmed booking: not official
    ctx.stage(b, "GATE_IN", ist(10, 5), unbooked=True)
    ctx.at(9, 10)
    assert ctx.sweep(["not_at_gate"]).get("alert.NOT_AT_GATE.RAISED") == 1 and len(ctx.alerts("NOT_AT_GATE", a)) == 1
    ctx.at(10, 30)
    assert ctx.sweep(["no_show"]).get("no_show.NO_SHOW") == 2
    assert ctx.claim_status(ca) == "NO_SHOW" and ctx.claim_status(cb) == "NO_SHOW"
    with ctx.e.connect() as c:
        assert stage_times(c, [a])[a]["gate_in"] is None


def test_batch_limit_truncates_loudly_and_due_rows_are_not_crowded_out(ctx):
    one = Settings(sweeper_batch_limit=1)
    a, b = ctx.w.shipments(2)
    ha, hb = ctx.hold(a, 9), ctx.hold(b, 10)
    ctx.c.set(max(ha.expires_at, hb.expires_at))
    rep = run_once(ctx.e, ctx.c, one, jobs=["hold_expiry"])
    assert "hold_expiry" in rep.truncated
    assert rep.for_shipments(f"SHP-W{ctx.w.n}-").total == 1  # one per sweep, the rest waits
    run_once(ctx.e, ctx.c, one, jobs=["hold_expiry"])
    assert ctx.claim_status(ha.claim_id) == "EXPIRED" and ctx.claim_status(hb.claim_id) == "EXPIRED"
    assert "hold_expiry" not in run_once(ctx.e, ctx.c, one, jobs=["hold_expiry"]).truncated

    # no-show: bookings that already arrived (not due) never crowd out the one that did not
    c1, c2, c3 = ctx.w.shipments(3)
    k1, k2, k3 = ctx.booked(c1, 12), ctx.booked(c2, 13), ctx.booked(c3, 14)
    ctx.stage(c1, "GATE_IN", ist(12, 1))
    ctx.stage(c2, "GATE_IN", ist(13, 1))
    ctx.at(15, 0)
    run_once(ctx.e, ctx.c, one, jobs=["no_show"])
    assert ctx.claim_status(k3) == "NO_SHOW" and ctx.claim_status(k1) == ctx.claim_status(k2) == "CONFIRMED"


def test_a_truncated_not_at_gate_list_never_clears_alerts_beyond_the_limit(ctx):
    a, b = ctx.w.shipments(2)
    ctx.booked(a, 9)
    ctx.booked(b, 10)
    ctx.at(10, 5)
    assert ctx.sweep(["not_at_gate"]).get("alert.NOT_AT_GATE.RAISED") == 2
    rep = run_once(ctx.e, ctx.c, Settings(sweeper_batch_limit=1), jobs=["not_at_gate"])
    assert "not_at_gate" in rep.truncated and rep.for_shipments(f"SHP-W{ctx.w.n}-").total == 0
    assert len(ctx.alerts("NOT_AT_GATE", open_only=True)) == 2  # both still open


def test_one_bad_booking_does_not_kill_booking_unfit_and_keeps_its_alert(ctx, monkeypatch):
    import setuhaul.sweeper.alerts as alerts

    a, b = ctx.w.shipments(2)
    ctx.booked(a, 9)
    ctx.booked(b, 10)
    with ctx.e.begin() as c:
        c.execute(text("UPDATE shipments SET expected_unload_min = 80 WHERE shipment_id IN (:a, :b)"), {"a": a, "b": b})
    assert ctx.sweep(["booking_unfit"]).get("alert.BOOKING_UNFIT.RAISED") == 2
    with ctx.e.begin() as c:  # both fine again, but evaluating A blows up
        c.execute(text("UPDATE shipments SET expected_unload_min = 45 WHERE shipment_id IN (:a, :b)"), {"a": a, "b": b})
    real = alerts._fit_one

    def flaky(conn, booking, now, settings):
        if booking["shipment_id"] == a:
            raise RuntimeError("boom")
        return real(conn, booking, now, settings)

    monkeypatch.setattr(alerts, "_fit_one", flaky)
    rep = ctx.sweep(["booking_unfit"])
    assert rep.errors == [("booking_unfit", a, "RuntimeError")]
    assert rep.get("alert.BOOKING_UNFIT.CLEARED") == 1  # B was evaluated and cleared
    assert len(ctx.alerts("BOOKING_UNFIT", a, open_only=True)) == 1  # A keeps its alert: unknown is not fixed
    assert ctx.alerts("BOOKING_UNFIT", b, open_only=True) == []


def test_booking_unfit_runs_on_its_own_cadence_in_full_sweeps(ctx, monkeypatch):
    import setuhaul.sweeper.alerts as alerts

    calls = []
    monkeypatch.setattr(alerts, "booking_unfit", lambda *a, **k: calls.append(1))
    s = Settings(booking_unfit_every_n_sweeps=3)
    for _ in range(6):
        run_once(ctx.e, ctx.c, s)
    assert len(calls) == 2
    run_once(ctx.e, ctx.c, s, jobs=["booking_unfit"])  # naming it explicitly always runs it
    assert len(calls) == 3


def test_next_booking_at_risk_only_for_a_confirmed_booking(ctx):
    a, b = ctx.w.shipments(2)
    ctx.booked(a, 9)
    ctx.requested(b, 10)  # not confirmed yet: ops has not promised it
    ctx.stage(a, "DOCK_IN", ist(9, 0))
    ctx.at(10, 0)
    rep = ctx.sweep(["yard_and_unload"])
    assert rep.get("alert.UNLOAD_OVERRUN.RAISED") == 1 and rep.get("alert.NEXT_BOOKING_AT_RISK.RAISED") == 0


def test_escalated_before_treats_underscore_and_percent_literally(sw_engine):
    from setuhaul.sweeper.jobs import escalated_before

    with sw_engine.begin() as c:
        c.execute(text("INSERT INTO escalations (trigger_code, handoff, status, opened_at, dedupe_key) "
                       "VALUES ('E8', '{}'::jsonb, 'RESOLVED', now(), 'E8:LIKE_TEST:aXc#resolved:1')"))
    try:
        with sw_engine.connect() as c:
            assert escalated_before(c, "E8:LIKE_TEST:aXc")  # the real one
            assert not escalated_before(c, "E8:LIKE_TEST:a_c")  # '_' is not a wildcard
            assert not escalated_before(c, "E8:LIKE_TEST:%")
    finally:
        with sw_engine.begin() as c:
            c.execute(text("DELETE FROM escalations WHERE dedupe_key = 'E8:LIKE_TEST:aXc#resolved:1'"))


class TickClock(FakeClock):
    """Every reading is one second later than the last (so dedupe keys built from the time never coincide)."""

    def __init__(self, start):
        super().__init__(start)
        self._lock = threading.Lock()

    def now(self):
        with self._lock:
            self._now = self._now + timedelta(seconds=1)
            return self._now


def test_process_waitlists_from_many_threads_offers_exactly_once(ctx):
    from setuhaul.sweeper.waitlist_jobs import process_waitlists
    from tests.test_waitlist import full_window

    holder, h, (b, c), (eb, ec) = full_window(ctx)
    ctx.c.set(h.expires_at)
    ctx.sweep(["hold_expiry"])  # the slot is free; only the offers are left to make
    tick = TickClock(h.expires_at)
    n = 8
    barrier = threading.Barrier(n)
    errors = []

    def worker():
        try:
            barrier.wait(timeout=10)
            process_waitlists(ctx.e, tick, ctx.s, SweepReport())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    [t.start() for t in threads]
    [t.join(timeout=60) for t in threads]
    assert not errors
    assert ctx.w.count("audit_log", "action = 'WAITLIST_OFFERED' AND shipment_id IN (:b, :c)", b=b, c=c) == 1
    assert ctx.w.count("outbox", "event_type = 'WAITLIST_OFFER' AND shipment_id IN (:b, :c)", b=b, c=c) == 1
    assert ctx.w.count("waitlist_entries", "facility_id = :f AND status = 'OFFERED'", f=ctx.w.facility_id) == 1
    assert ctx.entry(eb.entry_id)["status"] == "OFFERED"
