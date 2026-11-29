"""B5 sweeper runner: two sweepers in parallel never duplicate work; tracing of sweeper items; failures stay local."""
from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text

from setuhaul.sweeper import run_forever, run_once
from setuhaul.tracing import configure_tracing
from tests.sweeper_fixtures import *  # noqa: F401,F403
from tests.sweeper_fixtures import DRIVER_OF, ist, key
from tests.test_waitlist import join


def build_scenario(ctx):
    """Every kind of due work at 09:15: an expired hold with two waiting drivers, an overdue request, a booking
    whose truck is not at the gate, a booking that is a no-show (08:00 + 30 min grace)."""
    holder, b, c, req, absent, gone = ctx.w.shipments(6)
    held = ctx.hold(holder, 11)
    eb, ec = join(ctx, b, 11), join(ctx, c, 11)
    requested = ctx.requested(req, 13)
    ctx.booked(absent, 9)
    no_show = ctx.booked(gone, 8)
    ctx.at(9, 15)
    return dict(holder=holder, held=held, b=b, c=c, eb=eb, ec=ec, req=req, requested=requested, absent=absent,
                gone=gone, no_show=no_show)


@pytest.mark.parametrize("round_", range(3))
def test_two_sweepers_in_parallel_do_everything_exactly_once(ctx, round_):
    sc = build_scenario(ctx)
    barrier = threading.Barrier(2)
    reports, errors = [], []

    def sweeper():
        try:
            barrier.wait(timeout=10)
            reports.append(run_once(ctx.e, ctx.c, ctx.s).for_shipments(f"SHP-W{ctx.w.n}-"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=sweeper) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(timeout=60) for t in threads]
    assert not errors and len(reports) == 2 and not any(r.errors for r in reports)
    assert sum(r.get("hold_expiry.EXPIRED") for r in reports) == 1
    assert sum(r.get("no_show.NO_SHOW") for r in reports) == 1
    assert ctx.claim_status(sc["held"].claim_id) == "EXPIRED" and ctx.claim_status(sc["no_show"]) == "NO_SHOW"
    assert ctx.claim_status(sc["requested"]) == "REQUESTED"
    assert ctx.outbox("SLOT_FREED", sc["holder"]) == 0 and ctx.outbox("NO_SHOW", sc["gone"]) == 1
    assert ctx.w.count("escalations", "shipment_id = :s AND trigger_code = 'E8'", s=sc["req"]) == 1
    assert len(ctx.alerts("NOT_AT_GATE", sc["absent"], open_only=True)) == 1
    assert ctx.outbox("OPS_ALERT_RAISED", sc["absent"]) == 0  # Q12
    assert ctx.outbox("WAITLIST_OFFER", sc["b"]) == 1
    assert ctx.w.count("waitlist_entries", "facility_id = :f AND status = 'OFFERED'", f=ctx.w.facility_id) == 1
    assert ctx.entry(sc["eb"].entry_id)["status"] == "OFFERED" and ctx.entry(sc["ec"].entry_id)["status"] == "WAITING"
    # after one settling sweep (a skipped-because-locked item may need it) nothing is left to do for this world
    ctx.sweep()
    assert ctx.sweep().total == 0


def test_sweeper_items_are_root_spans_with_kind_job_outcome_and_shipment(ctx):
    exporter = InMemorySpanExporter()
    configure_tracing(exporter)
    try:
        (sid,) = ctx.w.shipments()
        h = ctx.hold(sid)
        exporter.clear()
        ctx.c.set(h.expires_at)
        run_once(ctx.e, ctx.c, ctx.s, jobs=["hold_expiry"])
        spans = exporter.get_finished_spans()
        item = next(s for s in spans if s.name == "sweeper.hold_expiry" and s.attributes["shipment_id"] == sid)
        assert item.parent is None  # its own root, even though run_once opened a job span
        assert item.attributes["kind"] == "sweeper" and item.attributes["job"] == "hold_expiry"
        assert item.attributes["outcome"] == "EXPIRED"
        children = [s for s in spans if s.context.trace_id == item.context.trace_id and s is not item]
        assert any(s.name == "capacity.expire_hold" and s.attributes["shipment_id"] == sid for s in children)
        job = next(s for s in spans if s.name == "sweeper.job")
        assert job.context.trace_id != item.context.trace_id
        for s in spans:  # no text or personal data: only short codes, ids and numbers
            assert all(isinstance(v, (str, int, float, bool)) for v in s.attributes.values())
    finally:
        configure_tracing(None)


def test_alert_and_waitlist_items_carry_shipment_ids_on_their_spans(ctx):
    exporter = InMemorySpanExporter()
    configure_tracing(exporter)
    try:
        (sid,) = ctx.w.shipments()
        ctx.booked(sid, 9)
        ctx.at(9, 5)
        exporter.clear()
        run_once(ctx.e, ctx.c, ctx.s, jobs=["not_at_gate"])
        item = next(s for s in exporter.get_finished_spans()
                    if s.name == "sweeper.alert.NOT_AT_GATE" and s.attributes["shipment_id"] == sid)
        assert item.parent is None and item.attributes["outcome"] == "RAISED" and item.attributes["kind"] == "sweeper"
    finally:
        configure_tracing(None)


def test_a_failing_item_is_recorded_and_the_sweep_goes_on(ctx, monkeypatch):
    a, b = ctx.w.shipments(2)
    ha, hb = ctx.hold(a, 9), ctx.hold(b, 10)
    ctx.c.set(max(ha.expires_at, hb.expires_at))
    import setuhaul.sweeper.jobs as jobs
    real = jobs.expire_hold

    def flaky(engine, clock, settings, **kw):
        if kw["claim_id"] == ha.claim_id:
            raise RuntimeError("boom")
        return real(engine, clock, settings, **kw)

    monkeypatch.setattr(jobs, "expire_hold", flaky)
    rep = run_once(ctx.e, ctx.c, ctx.s, jobs=["hold_expiry"]).for_shipments(f"SHP-W{ctx.w.n}-")
    assert rep.errors == [("hold_expiry", a, "RuntimeError")]  # error type only, never text
    assert ctx.claim_status(ha.claim_id) == "HELD" and ctx.claim_status(hb.claim_id) == "EXPIRED"
    monkeypatch.setattr(jobs, "expire_hold", real)
    assert ctx.sweep(["hold_expiry"]).get("hold_expiry.EXPIRED") == 1  # picked up on the next sweep


def test_run_forever_loops_run_once_with_the_given_interval(ctx):
    (sid,) = ctx.w.shipments()
    h = ctx.hold(sid)
    ctx.c.set(h.expires_at)
    assert run_forever(ctx.e, ctx.s, interval_s=0, clock=ctx.c, max_sweeps=2) == 2
    assert ctx.claim_status(h.claim_id) == "EXPIRED"
    assert ctx.s.sweeper_interval_s == 30  # default comes from config


def test_ops_alerts_dedupe_key_is_unique_and_cleared_key_is_reusable(ctx):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, 9)
    ctx.at(9, 5)
    ctx.sweep(["not_at_gate"])
    ctx.stage(sid, "GATE_IN", ist(9, 6))
    ctx.sweep(["not_at_gate"])
    (row,) = ctx.alerts("NOT_AT_GATE", sid)
    assert row["cleared_at"] is not None and "#cleared:" in row["dedupe_key"]
    with pytest.raises(Exception):  # a duplicate key can never be inserted
        with ctx.e.begin() as c:
            c.execute(text("INSERT INTO ops_alerts (alert_type, facility_id, raised_at, dedupe_key) "
                           "VALUES ('NOT_AT_GATE', :f, :n, :k)"),
                      {"f": ctx.w.facility_id, "n": ctx.c.now(), "k": row["dedupe_key"]} | {})
            c.execute(text("INSERT INTO ops_alerts (alert_type, facility_id, raised_at, dedupe_key) "
                           "VALUES ('NOT_AT_GATE', :f, :n, :k)"),
                      {"f": ctx.w.facility_id, "n": ctx.c.now(), "k": row["dedupe_key"]})


def test_cli_sweeper_once_runs_a_sweep(ctx):
    from setuhaul.cli import main

    (sid,) = ctx.w.shipments()
    h = ctx.hold(sid)
    with ctx.e.begin() as c:  # make the hold due in real time (the CLI uses the system clock)
        c.execute(text("UPDATE capacity_claims SET expires_at = now() - interval '1 minute' "
                       "WHERE claim_id = CAST(:c AS uuid)"), {"c": h.claim_id})
    url = ctx.e.url.render_as_string(hide_password=False)
    assert main(["sweeper", "--once", "--url", url]) == 0
    assert ctx.claim_status(h.claim_id) == "EXPIRED"


def test_run_forever_writes_the_container_heartbeat(ctx, monkeypatch, tmp_path):
    """Docker health for the sweeper (no HTTP port): the heartbeat file is touched after every finished sweep."""
    from setuhaul.sweeper import runner
    beat = tmp_path / "beat"
    monkeypatch.setattr(runner, "HEARTBEAT_FILE", str(beat))
    assert not beat.exists()
    run_forever(ctx.e, ctx.s, interval_s=0, clock=ctx.c, max_sweeps=1)
    assert beat.exists()
