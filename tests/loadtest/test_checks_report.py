"""Unit tests for scripts/loadtest/report.py (synthetic JSONL) and checks.py (own scratch DB, never `setuhaul`)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from scripts.loadtest import checks, report

T0 = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)


def _w(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _run_dir(root: Path, name: str, label: str, *, gates=True, integrity=True) -> Path:
    d = root / name
    d.mkdir(parents=True)
    reqs = [{"t": (T0 + timedelta(seconds=i)).isoformat(), "kind": "driver.turn", "ms": 100.0 + i, "status": 200} for i in range(10)]
    reqs += [{"t": (T0 + timedelta(seconds=11)).isoformat(), "kind": "driver.turn", "ms": 5000, "status": 500},
             {"t": (T0 + timedelta(seconds=12)).isoformat(), "kind": "driver.turn", "ms": 30000, "status": "timeout"},
             {"t": (T0 + timedelta(seconds=13)).isoformat(), "kind": "ops.approve", "ms": 50, "status": 200},
             {"t": (T0 + timedelta(seconds=14)).isoformat(), "kind": "ops.approve", "ms": 40, "status": 409},
             {"t": (T0 + timedelta(seconds=15)).isoformat(), "kind": "portal.cross_probe", "ms": 20, "status": 404},
             {"t": (T0 + timedelta(seconds=16)).isoformat(), "kind": "portal.cross_probe", "ms": 20, "status": 200}]
    _w(d / "requests.jsonl", reqs)
    ev = []
    steps = ["delay_reported", "options_shown", "held", "requested", "confirmed"] + (["gate_in", "gate_out"] if gates else [])
    for sid, n in (("S1", len(steps)), ("S2", 3)):
        for i, st in enumerate(steps[:n]):
            ev.append({"t": (T0 + timedelta(seconds=10 * i)).isoformat(), "event": "milestone", "shipment_id": sid, "step": st})
    ev.append({"t": (T0 + timedelta(seconds=45)).isoformat(), "event": "portal_seen", "shipment_id": "S1"})
    ev.append({"t": T0.isoformat(), "event": "violation", "kind": "leak", "text": "SECRET MESSAGE TEXT"})
    ev.append({"t": T0.isoformat(), "event": "server_error", "kind": "driver.turn", "code": 500})
    _w(d / "events.jsonl", ev)
    _w(d / "resources.jsonl", [{"t": T0.isoformat(), "containers": [{"name": "loadstk-api-1", "cpu_pct": 55.5, "mem_mb": 300.0}],
                                "pg": {"total": 40, "active": 7, "idle_in_tx": 1, "waiting_lock": 2}, "lock_waits": [{"pid": 1}]}])
    (d / f"ctx-{label}.json").write_text(json.dumps({"run_label": label, "orders": [{"shipment_id": "S1"}], "ops_users": ["o1", "o2"],
                                                    "started_at": T0.isoformat()}))
    if integrity:
        (d / "integrity.json").write_text(json.dumps({"label": label, "overall": "pass", "checks": {
            "double_booking": {"status": "pass", "summary": "ok", "counts": {"contested_slots": 3, "slots_with_multiple_active_claims": 0}, "offenders": {}},
            "metering_and_traces": {"status": "pass", "summary": "ok", "counts": {}, "offenders": {}, "cost": {"total": 0.0123, "currency": "USD", "models": ["m1"], "tokens_in": 1000, "tokens_out": 50}},
            "escalations": {"status": "pass", "summary": "x", "counts": {}, "offenders": {}, "by_trigger": {"E3": 2}}}}))
    return d


# ---------------------------------------------------------------- report
def test_percentile_maths():
    v = [1.0, 2.0, 3.0, 4.0, 5.0]
    assert report.percentile(v, 50) == 3.0
    assert report.percentile(v, 0) == 1.0 and report.percentile(v, 100) == 5.0
    assert report.percentile(v, 90) == pytest.approx(4.6)
    assert report.percentile([7.0], 99) == 7.0
    assert report.percentile([], 50) is None


def test_classify():
    assert report.classify("driver.turn", 200) == "ok"
    assert report.classify("driver.turn", 502) == "5xx"
    assert report.classify("driver.turn", "timeout") == "timeout"
    assert report.classify("driver.turn", 404) == "4xx"
    assert report.classify("portal.cross_probe", 404) == "expected_4xx"
    assert report.classify("ops.approve", 409) == "expected_4xx"
    assert report.classify("driver.turn", None) == "error"


def test_kind_stats_and_funnel(tmp_path):
    d = _run_dir(tmp_path, "r-A", "A")
    r = report.analyse(d)
    s = r["stats"]["driver.turn"]
    assert (s["count"], s["ok"], s["5xx"], s["timeouts"]) == (12, 10, 1, 1)
    assert s["p50"] == pytest.approx(104.5, abs=1.0)
    assert s["max"] == 30000
    f = r["funnel"]
    assert f["orders"] == 2
    assert f["steps"]["confirmed"]["reached"] == 1 and f["steps"]["held"]["reached"] == 2
    assert f["steps"]["confirmed"]["median_s"] == 40.0
    assert f["steps"]["gate_out"]["reached"] == 1
    assert r["lag"] == [5.0]  # confirmed at +40s, seen at +45s
    assert r["res"]["pg"]["waiting_lock"] == 2 and r["res"]["cpu"]["loadstk-api-1"] == 55.5


def test_report_renders_both_runs_without_leaking_text(tmp_path):
    root = tmp_path / "results"
    _run_dir(root, "run-A", "A")
    _run_dir(root, "run-B", "B")
    out = report.build(root)
    md = out.read_text(encoding="utf-8")
    assert "```mermaid" in md and md.index("```mermaid") < md.index("## Headline")
    assert "Run A" in md and "Run B" in md
    assert "SECRET MESSAGE TEXT" not in md
    assert "2 won" not in md and "**1 won**, **1 lost**" in md
    assert "refused: **2 / 2**" not in md and "**1 / 2**" in md and "LEAKED" in md
    assert "0.0123 USD" in md and "E3 x2" in md
    assert "Lead notes" in md


def test_report_partial_data(tmp_path):
    root = tmp_path / "results"
    _run_dir(root, "run-A", "A", gates=False, integrity=False)  # only run A, no gate stages, no integrity
    md = report.build(root).read_text(encoding="utf-8")
    assert "## Run B" not in md and "| Run B" not in md
    assert "n/a" in md and "No integrity.json" in md
    assert "`gate_in`" in md  # funnel row exists with 0 reached
    empty = report.build(tmp_path / "nothing").read_text(encoding="utf-8")
    assert "No runs found" in empty


def test_regeneration_keeps_lead_notes(tmp_path):
    root = tmp_path / "results"
    _run_dir(root, "run-A", "A")
    p = report.build(root)
    p.write_text(p.read_text(encoding="utf-8").replace("_Not yet filled in._", "LEAD WROTE THIS"), encoding="utf-8")
    assert "LEAD WROTE THIS" in report.build(root).read_text(encoding="utf-8")


# ---------------------------------------------------------------- checks (own scratch DB)
SCRATCH = os.environ.get("LOADTEST_CHECKS_TEST_DB", "postgresql+psycopg://setuhaul:setuhaul@localhost:5543/setuhaul_checks_test")


@pytest.fixture(scope="module")
def db():
    from setuhaul.cli import drop_database, migrate, recreate_database
    from setuhaul.clock import FakeClock
    from setuhaul.seed.loader import seed
    assert make_url(SCRATCH).database.endswith("_test")
    try:
        recreate_database(SCRATCH)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"postgres on :5543 not reachable: {exc}")
    migrate(SCRATCH)
    eng = create_engine(SCRATCH)
    seed(eng, clock=FakeClock(datetime(2026, 8, 4, 8, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))))
    yield eng
    eng.dispose()
    drop_database(SCRATCH)


def _ctx(ids, tmp_path):
    return SimpleNamespace(orders=[{"shipment_id": i} for i in ids], db_url=SCRATCH, started_at=T0 - timedelta(days=400),
                           out_dir=tmp_path, run_id="t", run_label="A")


def _claim(c, ship, slot, status, **kw):
    now = datetime.now(timezone.utc)
    cols = {"shipment_id": ship, "slot_id": slot["slot_id"], "facility_id": slot["facility_id"], "window_start": slot["slot_start_ts"],
            "window_end": slot["slot_end_ts"], "status": status, "created_by_type": "DRIVER", "created_at": now, "updated_at": now,
            "held_at": now, **kw}
    c.execute(text(f"INSERT INTO capacity_claims ({','.join(cols)}) VALUES ({','.join(':' + k for k in cols)})"), cols)


def _slots(c, n):
    return [dict(r._mapping) for r in c.execute(text("SELECT * FROM appointment_slots s WHERE NOT EXISTS (SELECT 1 FROM appointments a WHERE a.slot_id = s.slot_id) ORDER BY slot_id LIMIT :n"), {"n": n})]


def _ships(c, n):
    """n cloned shipments (own ids, no appointments or claims), so seeded appointments never get in the way."""
    cols = [r[0] for r in c.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name = 'shipments'"))]
    ids = []
    for i in range(n):
        sid = f"T-SHP-{i}"
        ids.append(sid)
        if c.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s"), {"s": sid}).first():
            continue
        sel = ",".join(f"'{sid}'" if k == "shipment_id" else f"'T-ORD-{i}'" if k == "order_reference" else k for k in cols)
        c.execute(text(f"INSERT INTO shipments ({','.join(cols)}) SELECT {sel} FROM shipments ORDER BY shipment_id LIMIT 1"))
    return ids


def test_checks_catch_double_booking_and_missing_ops_actor(db, tmp_path):
    with db.begin() as c:
        c.execute(text("DELETE FROM capacity_claims"))
        s1, s2, s3 = _ships(c, 3)
        slot_a, slot_b = _slots(c, 2)
        # clean: an ops-confirmed booking with its appointment
        c.execute(text("""INSERT INTO appointments (appointment_id, shipment_id, slot_id, appointment_status, booking_source, booked_at, updated_at)
                          VALUES ('AP-T1', :s, :sl, 'CONFIRMED', 'DRIVER_CHAT', now(), now())"""), {"s": s1, "sl": slot_a["slot_id"]})
        _claim(c, s1, slot_a, "CONFIRMED", appointment_id="AP-T1", confirmed_at=datetime.now(timezone.utc))
        c.execute(text("""INSERT INTO audit_log (occurred_at, actor_type, actor_ref, action, entity_type, entity_id, shipment_id)
                          VALUES (now(), 'OPS', 'ops1', 'BOOKING_CONFIRMED', 'capacity_claim', 'x', :s)"""), {"s": s1})
    res = checks.integrity(_ctx([s1], tmp_path))
    assert res["checks"]["double_booking"]["status"] == "pass"
    assert res["checks"]["confirmed_by_ops"]["status"] == "pass"
    assert res["checks"]["orphans_and_consistency"]["status"] == "pass"
    assert (tmp_path / "integrity.json").exists()

    # deliberate violations: drop the guard index (test DB only), insert a second active claim on the slot, and a
    # CONFIRMED claim with no audit row
    with db.begin() as c:
        c.execute(text("DROP INDEX ux_active_claim_per_slot"))
        c.execute(text("DROP INDEX ux_pending_claim_per_shipment"))
        _claim(c, s2, slot_a, "HELD", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5))
        _claim(c, s3, slot_b, "CONFIRMED", confirmed_at=datetime.now(timezone.utc))
    res = checks.integrity(_ctx([s1, s2, s3], tmp_path))
    dbk = res["checks"]["double_booking"]
    assert dbk["status"] == "fail" and slot_a["slot_id"] in dbk["offenders"]["slot_ids"]
    assert dbk["counts"]["unique_index_present"] == 0
    ops = res["checks"]["confirmed_by_ops"]
    assert ops["status"] == "fail" and ops["offenders"]["shipment_ids"] == [s3]
    assert res["checks"]["orphans_and_consistency"]["status"] == "fail"  # CONFIRMED claim without appointment
    assert res["overall"] == "fail"


def test_checks_stale_hold_cap_stage_and_free_text(db, tmp_path, monkeypatch):
    with db.begin() as c:
        c.execute(text("DELETE FROM capacity_claims"))
        s1, s2 = _ships(c, 2)
        slot_a, slot_b = _slots(c, 2)
        _claim(c, s1, slot_a, "HELD", expires_at=datetime.now(timezone.utc) - timedelta(minutes=30))
        _claim(c, s2, slot_b, "EXPIRED", ended_at=datetime.now(timezone.utc))
        fac = slot_a["facility_id"]
        for et, mins in (("GATE_IN", 0), ("DOCK_IN", 10), ("YARD_QUEUE", 20)):  # YARD_QUEUE after DOCK_IN = backwards
            c.execute(text("""INSERT INTO facility_events (shipment_id, facility_id, event_type, event_ts, recorded_at, source, recorded_by)
                              VALUES (:s, :f, :e, :t, now(), 'FACILITY_STAFF', 'gate1')"""),
                      {"s": s1, "f": fac, "e": et, "t": T0 + timedelta(minutes=mins)})
        c.execute(text("""INSERT INTO usage_events (occurred_at, shipment_id, component, unit, quantity, attributes)
                          VALUES (now(), :s, 'agent', 'LLM_INPUT_TOKENS', 10, '{"node": "please call me at my home number"}')"""), {"s": s1})
    monkeypatch.setattr(checks, "_driver_cap", lambda: 1)
    res = checks.integrity(_ctx([s1, s2], tmp_path))
    c = res["checks"]
    assert c["holds_resolved"]["status"] == "fail" and c["holds_resolved"]["counts"]["held_past_expiry"] == 1
    assert c["holds_resolved"]["counts"]["expired"] == 1
    assert c["stages"]["status"] == "fail" and s1 in c["stages"]["offenders"]["shipment_ids"]
    assert c["metering_and_traces"]["status"] == "fail" and c["metering_and_traces"]["counts"]["usage_rows_with_free_text"] == 1
    assert "total" in c["metering_and_traces"]["cost"]
    assert c["driver_daily_cap"]["counts"]["cap"] == 1


def test_smoke_against_load_db():
    stack_up = report.ROOT / "docs" / "loadtest" / "results" / "STACK_UP"
    if not stack_up.exists():
        pytest.skip("no STACK_UP marker")
    from scripts.loadtest.common import DB_URL
    ctx = SimpleNamespace(orders=[{"shipment_id": "NONE"}], db_url=DB_URL, started_at=T0, out_dir=Path(os.environ.get("TEMP", ".")) / "chk_smoke",
                          run_id="smoke", run_label="A")
    res = checks.integrity(ctx)
    assert set(res["checks"]) == {n for n, _ in checks.CHECKS}
