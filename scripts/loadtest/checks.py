"""Post-run integrity checks. Read-only SQL on ctx.db_url, scoped to this run's shipments.

integrity(ctx) -> dict, also written to out_dir/integrity.json:
  {"run_id", "label", "generated_at", "overall": "pass"|"fail", "checks": {name: {status, summary, counts, offenders}}, ...}
Status is "pass", "fail" or "warn" (warn = not proven wrong, e.g. a shipment that never reached the LLM). Offender id lists
are capped at MAX_IDS. Python 3.11+. Run: python -m scripts.loadtest.checks <ctx.json>
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text

ACTIVE = ("HELD", "REQUESTED", "CONFIRMED", "IN_PROGRESS")
MAX_IDS = 25
HOLD_GRACE_S = int(os.environ.get("LOADTEST_HOLD_GRACE_S", "120"))
STAGE_RANK = {"GATE_IN": 1, "YARD_QUEUE": 2, "SEND_TO_DOCK": 3, "DOCK_IN": 4, "UNLOAD_START": 5, "UNLOAD_END": 6, "GATE_OUT": 7}
# the claim status -> the appointment status it must have (None = no active appointment expected)
CLAIM_TO_APPT = {"REQUESTED": "PENDING_CONFIRMATION", "CONFIRMED": "CONFIRMED", "IN_PROGRESS": "IN_PROGRESS",
                 "COMPLETED": "COMPLETED"}
TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")  # same rule as setuhaul.metering


def _g(obj: Any, name: str):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name)


def _res(status: str, summary: str, counts: dict | None = None, offenders: dict | None = None, **extra) -> dict:
    out = {"status": status, "summary": summary, "counts": counts or {}, "offenders": {k: list(v)[:MAX_IDS] for k, v in (offenders or {}).items()}}
    out.update(extra)
    return out


def _driver_cap() -> int | None:
    """Same source the app uses (env DRIVER_DAILY_SLOT_CAP via Settings); falls back to the documented default 8."""
    try:
        from setuhaul.config import get_settings
        cap = get_settings().driver_daily_slot_cap
    except Exception:  # noqa: BLE001 - package not importable: read env, else default
        raw = os.environ.get("DRIVER_DAILY_SLOT_CAP", "8")
        cap = int(raw) if raw.strip().lstrip("-").isdigit() else None
    return cap if cap and cap > 0 else None


# ---------------------------------------------------------------- individual checks (each takes conn, ids, start)
def check_double_booking(conn, ids, start):
    idx = conn.execute(text("""SELECT indexdef FROM pg_indexes WHERE indexname = 'ux_active_claim_per_slot'""")).scalar()
    idx_ok = bool(idx) and "UNIQUE" in idx.upper() and all(s in idx for s in ACTIVE)
    dup = conn.execute(text("""
        SELECT slot_id, count(*) n FROM capacity_claims
        WHERE status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')
          AND slot_id IN (SELECT slot_id FROM capacity_claims WHERE shipment_id = ANY(:ids))
        GROUP BY slot_id HAVING count(*) > 1"""), {"ids": ids}).all()
    dup_appt = conn.execute(text("""
        SELECT slot_id, count(*) n FROM appointments
        WHERE appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
          AND slot_id IN (SELECT slot_id FROM capacity_claims WHERE shipment_id = ANY(:ids))
        GROUP BY slot_id HAVING count(*) > 1"""), {"ids": ids}).all()
    per_ship = conn.execute(text("""
        SELECT shipment_id, count(DISTINCT booking_ref) n FROM capacity_claims
        WHERE status IN ('CONFIRMED','IN_PROGRESS') AND shipment_id = ANY(:ids)
        GROUP BY shipment_id HAVING count(DISTINCT booking_ref) > 1"""), {"ids": ids}).all()
    contested = conn.execute(text("""
        SELECT count(*) FROM (SELECT slot_id FROM capacity_claims WHERE shipment_id = ANY(:ids)
                              GROUP BY slot_id HAVING count(DISTINCT shipment_id) > 1) x"""), {"ids": ids}).scalar()
    bad = bool(dup or dup_appt or per_ship) or not idx_ok
    return _res("fail" if bad else "pass",
                "no slot has more than one active claim" if not bad else "double booking or missing unique index",
                {"slots_with_multiple_active_claims": len(dup), "slots_with_multiple_active_appointments": len(dup_appt),
                 "shipments_with_two_confirmed_bookings": len(per_ship), "unique_index_present": int(idx_ok),
                 "contested_slots": int(contested)},
                {"slot_ids": [r[0] for r in dup] + [r[0] for r in dup_appt], "shipment_ids": [r[0] for r in per_ship]})


def check_ops_confirmed(conn, ids, start):
    """Every claim that reached CONFIRMED or later has a BOOKING_CONFIRMED audit row by an OPS actor (actor_ref set)."""
    rows = conn.execute(text("""
        SELECT c.shipment_id, c.claim_id::text,
               EXISTS (SELECT 1 FROM audit_log a WHERE a.action = 'BOOKING_CONFIRMED' AND a.shipment_id = c.shipment_id
                       AND a.actor_type = 'OPS' AND coalesce(a.actor_ref, '') <> '') AS ops_ok,
               EXISTS (SELECT 1 FROM audit_log a WHERE a.action = 'BOOKING_CONFIRMED' AND a.shipment_id = c.shipment_id
                       AND a.actor_type <> 'OPS') AS other_actor
        FROM capacity_claims c
        WHERE c.shipment_id = ANY(:ids) AND (c.confirmed_at IS NOT NULL OR c.status IN ('CONFIRMED','IN_PROGRESS','COMPLETED'))"""),
        {"ids": ids}).all()
    bad = [r for r in rows if not r[2]]
    non_ops = [r for r in rows if r[3]]
    return _res("fail" if bad else "pass", "every confirmed booking has an ops actor in the audit log" if not bad else "confirmed without ops actor",
                {"confirmed_claims": len(rows), "without_ops_actor": len(bad), "confirm_audit_by_non_ops_actor": len(non_ops)},
                {"shipment_ids": sorted({r[0] for r in bad}), "claim_ids": [r[1] for r in bad]})


def check_holds_resolved(conn, ids, start, now=None):
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=HOLD_GRACE_S)
    stale = conn.execute(text("""SELECT claim_id::text, shipment_id FROM capacity_claims
        WHERE shipment_id = ANY(:ids) AND status = 'HELD' AND expires_at < :cutoff"""), {"ids": ids, "cutoff": cutoff}).all()
    still = conn.execute(text("""SELECT count(*) FROM capacity_claims WHERE shipment_id = ANY(:ids) AND status = 'HELD'
                                 AND expires_at >= :cutoff"""), {"ids": ids, "cutoff": cutoff}).scalar()
    outcomes = dict(conn.execute(text("""SELECT status, count(*) FROM capacity_claims WHERE shipment_id = ANY(:ids)
                                         AND held_at IS NOT NULL GROUP BY status"""), {"ids": ids}).all())
    reached_request = int(conn.execute(text("""SELECT count(*) FROM capacity_claims WHERE shipment_id = ANY(:ids)
                                               AND requested_at IS NOT NULL"""), {"ids": ids}).scalar())
    counts = {"holds_total": sum(outcomes.values()), "expired": outcomes.get("EXPIRED", 0), "released": outcomes.get("RELEASED", 0),
              "cancelled": outcomes.get("CANCELLED", 0), "requested_or_later": reached_request,
              "still_held_within_grace": int(still), "held_past_expiry": len(stale)}
    return _res("fail" if stale else "pass", f"every hold resolved (grace {HOLD_GRACE_S}s)" if not stale else "holds left HELD past expiry",
                counts, {"claim_ids": [r[0] for r in stale], "shipment_ids": sorted({r[1] for r in stale})})


def check_driver_cap(conn, ids, start):
    cap = _driver_cap()
    if cap is None:
        return _res("pass", "driver daily slot cap is off (0/none): nothing to enforce", {"cap": 0})
    rows = conn.execute(text("""
        SELECT sh.driver_id, (c.window_start AT TIME ZONE f.timezone)::date d, count(*) n
        FROM capacity_claims c JOIN shipments sh ON sh.shipment_id = c.shipment_id
        JOIN facilities f ON f.facility_id = c.facility_id
        WHERE c.status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')
          AND sh.driver_id IN (SELECT driver_id FROM shipments WHERE shipment_id = ANY(:ids))
        GROUP BY 1, 2"""), {"ids": ids}).all()
    over = [r for r in rows if r[2] > cap]
    peak = max((r[2] for r in rows), default=0)
    return _res("fail" if over else "pass", f"no driver above {cap} slots per local day" if not over else "driver daily cap exceeded",
                {"cap": cap, "driver_days_checked": len(rows), "peak_slots_per_driver_day": peak, "over_cap": len(over)},
                {"driver_days": [f"{r[0]}@{r[1]}={r[2]}" for r in over]})


def check_orphans(conn, ids, start):
    missing_ship = [i for i in ids if i not in {r[0] for r in conn.execute(text("SELECT shipment_id FROM shipments WHERE shipment_id = ANY(:ids)"), {"ids": ids})}]
    orphan_claims = conn.execute(text("""SELECT c.claim_id::text FROM capacity_claims c
        LEFT JOIN shipments s ON s.shipment_id = c.shipment_id LEFT JOIN appointment_slots sl ON sl.slot_id = c.slot_id
        WHERE c.shipment_id = ANY(:ids) AND (s.shipment_id IS NULL OR sl.slot_id IS NULL)"""), {"ids": ids}).all()
    mism = conn.execute(text("""SELECT c.claim_id::text FROM capacity_claims c JOIN appointments a ON a.appointment_id = c.appointment_id
        WHERE c.shipment_id = ANY(:ids) AND (a.slot_id <> c.slot_id OR a.shipment_id <> c.shipment_id)"""), {"ids": ids}).all()
    claims = conn.execute(text("""SELECT c.claim_id::text, c.status, c.appointment_id, a.appointment_status
        FROM capacity_claims c LEFT JOIN appointments a ON a.appointment_id = c.appointment_id
        WHERE c.shipment_id = ANY(:ids) AND c.run_index = 0"""), {"ids": ids}).all()  # one appointment per booking (run_index 0)
    inconsistent = []
    for cid, st, appt, ast in claims:
        want = CLAIM_TO_APPT.get(st)
        if want is not None and ast != want:
            inconsistent.append(cid)
        elif want is None and ast in ("PENDING_CONFIRMATION", "CONFIRMED", "IN_PROGRESS"):
            inconsistent.append(cid)  # ended/held claim but its appointment is still active
    orphan_appts = conn.execute(text("""SELECT a.appointment_id FROM appointments a
        WHERE a.shipment_id = ANY(:ids) AND a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
          AND NOT EXISTS (SELECT 1 FROM capacity_claims c WHERE c.appointment_id = a.appointment_id
                          AND c.status IN ('REQUESTED','CONFIRMED','IN_PROGRESS'))"""), {"ids": ids}).all()
    bad = bool(missing_ship or orphan_claims or mism or inconsistent or orphan_appts)
    return _res("fail" if bad else "pass", "claims, slots and appointments agree" if not bad else "orphan or inconsistent rows",
                {"claims_checked": len(claims), "missing_shipments": len(missing_ship), "orphan_claims": len(orphan_claims),
                 "claim_appointment_mismatch": len(mism), "status_inconsistent": len(inconsistent), "active_appointment_without_claim": len(orphan_appts)},
                {"shipment_ids": missing_ship, "claim_ids": [r[0] for r in orphan_claims] + [r[0] for r in mism] + inconsistent,
                 "appointment_ids": [r[0] for r in orphan_appts]})


def check_stages(conn, ids, start):
    ev = conn.execute(text("""SELECT shipment_id, event_type, event_ts, source, recorded_by FROM facility_events
        WHERE shipment_id = ANY(:ids) AND undone_at IS NULL ORDER BY shipment_id, event_ts, id"""), {"ids": ids}).all()
    non_mono, last = set(), {}
    for sid, et, ts, src, by in ev:
        r = STAGE_RANK.get(et, 0)
        if sid in last and r < last[sid]:
            non_mono.add(sid)
        last[sid] = max(last.get(sid, 0), r)
    drivers = {r[0] for r in conn.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = ANY(:ids)"), {"ids": ids})}
    by_driver = [r for r in ev if r[3] not in ("FACILITY_STAFF", "OPS_MANUAL") or r[4] in drivers]
    # a driver report with no staff/ops event of that type must not have advanced the shipment status
    leaked = conn.execute(text("""
        SELECT DISTINCT r.shipment_id FROM driver_facility_reports r JOIN shipments s ON s.shipment_id = r.shipment_id
        WHERE r.shipment_id = ANY(:ids)
          AND NOT EXISTS (SELECT 1 FROM facility_events e WHERE e.shipment_id = r.shipment_id AND e.undone_at IS NULL)
          AND s.current_status IN ('AT_GATE','WAITING','IN_DOCK','COMPLETED')"""), {"ids": ids}).all()
    n_reports = conn.execute(text("SELECT count(*) FROM driver_facility_reports WHERE shipment_id = ANY(:ids)"), {"ids": ids}).scalar()
    bad = bool(non_mono or by_driver or leaked)
    return _res("fail" if bad else "pass", "stages monotonic; only staff/ops set stages" if not bad else "stage order or source violation",
                {"stage_events": len(ev), "shipments_with_stages": len(last), "driver_reports": int(n_reports),
                 "non_monotonic_shipments": len(non_mono), "events_set_by_driver": len(by_driver), "status_moved_by_report_only": len(leaked)},
                {"shipment_ids": sorted(non_mono) + [r[0] for r in leaked] + [r[0] for r in by_driver]})


def check_metering(conn, ids, start):
    usage = {r[0]: r[1] for r in conn.execute(text("""SELECT shipment_id, count(*) FROM usage_events
        WHERE shipment_id = ANY(:ids) AND occurred_at >= :s GROUP BY 1"""), {"ids": ids, "s": start})}
    spans = {r[0]: r[1] for r in conn.execute(text("""SELECT trace_key, count(*) FROM trace_spans
        WHERE trace_key = ANY(:ids) AND started_at >= :s GROUP BY 1"""), {"ids": ids, "s": start})}
    no_usage = [i for i in ids if i not in usage]
    no_spans = [i for i in ids if i not in spans]
    # message text: every string column must be a short token; attributes values too
    bad_cols = conn.execute(text(r"""SELECT count(*) FROM usage_events WHERE shipment_id = ANY(:ids) AND (
        component !~ '^[A-Za-z0-9_.:/-]{1,64}$' OR unit !~ '^[A-Za-z0-9_.:/-]{1,64}$'
        OR coalesce(provider,'x') !~ '^[A-Za-z0-9_.:/-]{1,64}$' OR coalesce(model,'x') !~ '^[A-Za-z0-9_.:/-]{1,64}$'
        OR coalesce(channel,'x') !~ '^[A-Za-z0-9_.:/-]{1,64}$' OR coalesce(thread_id,'x') !~ '^[A-Za-z0-9_.:/-]{1,64}$')"""),
        {"ids": ids}).scalar()
    bad_attr = 0
    for (attrs,) in conn.execute(text("SELECT attributes FROM usage_events WHERE shipment_id = ANY(:ids) AND attributes <> '{}'::jsonb"), {"ids": ids}):
        if any(isinstance(v, str) and not TOKEN_RE.fullmatch(v) for v in (attrs or {}).values()):
            bad_attr += 1
    cost = _llm_cost(conn, ids, start)
    fail = bad_cols or bad_attr
    warn = bool(no_usage or no_spans)
    return _res("fail" if fail else ("warn" if warn else "pass"),
                "usage and spans present for every shipment; no free text in usage" if not (fail or warn) else
                ("free text in usage_events" if fail else "some shipments have no usage rows or spans (never reached the agent?)"),
                {"shipments": len(ids), "with_usage": len(usage), "with_spans": len(spans), "usage_rows": sum(usage.values()),
                 "span_rows": sum(spans.values()), "usage_rows_with_free_text": int(bad_cols) + bad_attr},
                {"no_usage_shipment_ids": no_usage, "no_span_shipment_ids": no_spans}, cost=cost)


def _llm_cost(conn, ids, start) -> dict:
    """LLM cost = sum(quantity x price_book unit_price / per_quantity) for LLM token units, price effective at occurred_at."""
    unit = "CASE WHEN u.unit IN ('llm_input_tokens','llm_output_tokens') THEN upper(u.unit) ELSE u.unit END"
    rows = conn.execute(text(f"""
        SELECT u.model, {unit} AS unit, sum(u.quantity) q, count(*) n,
               sum(CASE WHEN pb.id IS NULL THEN 1 ELSE 0 END) unpriced,
               sum(u.quantity * pb.unit_price / pb.per_quantity) cost, max(pb.currency) cur, bool_or(coalesce(pb.is_estimate, false)) est
        FROM usage_events u LEFT JOIN price_book pb ON pb.unit = {unit}
          AND coalesce(pb.provider,'') = coalesce(u.provider,'') AND coalesce(pb.model,'') = coalesce(u.model,'')
          AND coalesce(pb.channel,'') = coalesce(u.channel,'')
          AND pb.effective_from <= u.occurred_at AND (pb.effective_to IS NULL OR u.occurred_at < pb.effective_to)
        WHERE u.shipment_id = ANY(:ids) AND u.occurred_at >= :s AND {unit} IN ('LLM_INPUT_TOKENS','LLM_OUTPUT_TOKENS')
        GROUP BY 1, 2"""), {"ids": ids, "s": start}).all()
    tokens = {"input": 0.0, "output": 0.0}
    for m, u, q, n, un, c, cur, est in rows:
        tokens["input" if "INPUT" in u else "output"] += float(q)
    return {"total": round(float(sum((r[5] or 0) for r in rows)), 6), "currency": next((r[6] for r in rows if r[6]), None),
            "tokens_in": tokens["input"], "tokens_out": tokens["output"], "unpriced_rows": int(sum(r[4] for r in rows)),
            "is_estimate": any(r[7] for r in rows), "models": sorted({r[0] or "none" for r in rows}),
            "llm_calls_rows": int(sum(r[3] for r in rows))}


def check_escalations(conn, ids, start):
    rows = conn.execute(text("""SELECT trigger_code, count(*), count(DISTINCT shipment_id) FROM escalations
        WHERE shipment_id = ANY(:ids) AND opened_at >= :s GROUP BY 1 ORDER BY 1"""), {"ids": ids, "s": start}).all()
    by_code = {r[0]: r[1] for r in rows}
    return _res("pass", f"{sum(by_code.values())} escalations raised" if by_code else "no escalations raised",
                {"total": sum(by_code.values()), **{f"trigger_{k}": v for k, v in by_code.items()}}, by_trigger=by_code)


CHECKS = [("double_booking", check_double_booking), ("confirmed_by_ops", check_ops_confirmed), ("holds_resolved", check_holds_resolved),
          ("driver_daily_cap", check_driver_cap), ("orphans_and_consistency", check_orphans), ("stages", check_stages),
          ("metering_and_traces", check_metering), ("escalations", check_escalations)]


def integrity(ctx) -> dict:
    ids = sorted({_g(o, "shipment_id") for o in ctx.orders})
    start = ctx.started_at if isinstance(ctx.started_at, datetime) else datetime.fromisoformat(str(ctx.started_at))
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    eng = create_engine(ctx.db_url)
    results: dict[str, dict] = {}
    try:
        with eng.connect() as conn:
            for name, fn in CHECKS:
                try:
                    results[name] = fn(conn, ids, start)
                except Exception as exc:  # noqa: BLE001 - a broken check is a failed check, not a crashed run
                    conn.rollback()
                    results[name] = _res("fail", f"check errored: {type(exc).__name__}: {str(exc)[:200]}")
    finally:
        eng.dispose()
    out = {"run_id": ctx.run_id, "label": ctx.run_label, "generated_at": datetime.now(timezone.utc).isoformat(),
           "window_start": start.isoformat(), "shipments": len(ids),
           "overall": "fail" if any(r["status"] == "fail" for r in results.values()) else "pass", "checks": results}
    out_dir = Path(ctx.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "integrity.json").write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return out


if __name__ == "__main__":
    from scripts.loadtest.common import Ctx
    res = integrity(Ctx.load(sys.argv[1]))
    for k, v in res["checks"].items():
        print(f"{v['status']:5} {k}: {v['summary']}")
    print("overall:", res["overall"])
