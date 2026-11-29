"""Board alerts (`ops_alerts`) raised and cleared by the sweeper. Alerts are for the ops board (B7), not
escalations, except PICKUP_OVERDUE which also raises E3 (once).

Each alert type has a generator that returns every alert that SHOULD be open right now (plain reads). `reconcile`
then raises the missing ones and clears the open ones that are no longer wanted, one item per transaction, with
audit + outbox in the same transaction. `dedupe_key` is unique, so two sweepers never raise one condition twice
(`ON CONFLICT DO NOTHING`); a cleared alert's key is renamed so the condition can raise a new alert later.
Details hold codes and numbers only.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlalchemy import Connection, Engine, text

from setuhaul import db
from setuhaul.capacity.report import TIME_REASONS, UnfitBooking
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.escalations import raise_escalation
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.sweeper.jobs import escalated_before, no_show_grace_min  # noqa: F401  (re-exported for tests)
from setuhaul.sweeper.runner import SweepReport, cap_rows, run_item
from setuhaul.sweeper.stages import NO_GATE_IN_SQL, stage_times

REPORT_STEP = {"GATE_IN": "gate_in", "DOCK_IN": "dock_in", "DELIVERED": "unload_end"}


@dataclass
class AlertSpec:
    alert_type: str
    key: str
    shipment_id: str | None
    facility_id: str
    dock_id: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    on_raise: Callable[[Connection], None] | None = None


def _minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


# ------------------------------------------------------------------------------------------------ reconcile

def _raise(engine: Engine, clock: Clock, spec: AlertSpec) -> str:
    with db.transaction(engine) as conn:
        alert_id = conn.execute(
            text("INSERT INTO ops_alerts (alert_type, shipment_id, facility_id, dock_id, raised_at, details, "
                 "dedupe_key) VALUES (:t, :s, :f, :d, :now, CAST(:det AS jsonb), :k) "
                 "ON CONFLICT (dedupe_key) DO NOTHING RETURNING alert_id"),
            {"t": spec.alert_type, "s": spec.shipment_id, "f": spec.facility_id, "d": spec.dock_id,
             "now": clock.now(), "det": json.dumps(spec.details, default=str, sort_keys=True), "k": spec.key},
        ).scalar_one_or_none()
        if alert_id is None:
            return "NOOP"  # another sweeper raised it first
        write_audit(conn, clock, action="OPS_ALERT_RAISED", entity_type="ops_alert", entity_id=str(alert_id),
                    shipment_id=spec.shipment_id, after={"alert_type": spec.alert_type, "details": spec.details})
        write_outbox(conn, clock, event_type="OPS_ALERT_RAISED", aggregate_type="ops_alert",
                     aggregate_id=str(alert_id), shipment_id=spec.shipment_id,
                     payload={"alert_type": spec.alert_type, "facility_id": spec.facility_id, "dock_id": spec.dock_id},
                     dedupe_key=f"OPS_ALERT_RAISED:{alert_id}")
        if spec.on_raise is not None:
            spec.on_raise(conn)
        return "RAISED"


def _clear(engine: Engine, clock: Clock, row: dict[str, Any]) -> str:
    with db.transaction(engine) as conn:
        done = conn.execute(
            text("UPDATE ops_alerts SET cleared_at = GREATEST(:now, raised_at), "
                 "dedupe_key = dedupe_key || '#cleared:' || alert_id::text "
                 "WHERE alert_id = :id AND cleared_at IS NULL RETURNING alert_id"),
            {"now": clock.now(), "id": row["alert_id"]}).first()
        if done is None:
            return "NOOP"
        write_audit(conn, clock, action="OPS_ALERT_CLEARED", entity_type="ops_alert", entity_id=str(row["alert_id"]),
                    shipment_id=row["shipment_id"], after={"alert_type": row["alert_type"]})
        write_outbox(conn, clock, event_type="OPS_ALERT_CLEARED", aggregate_type="ops_alert",
                     aggregate_id=str(row["alert_id"]), shipment_id=row["shipment_id"],
                     payload={"alert_type": row["alert_type"]}, dedupe_key=f"OPS_ALERT_CLEARED:{row['alert_id']}")
        return "CLEARED"


def reconcile(engine: Engine, clock: Clock, report: SweepReport, job: str, alert_types: list[str],
              specs: list[AlertSpec], *, clears: bool = True, keep: frozenset[str] = frozenset()) -> None:
    """Open alerts of `alert_types` become exactly `specs` (raise the missing, clear the unwanted). Keys in `keep`
    are never cleared (their condition could not be evaluated this time)."""
    with engine.connect() as c:
        open_rows = {r["dedupe_key"]: dict(r) for r in c.execute(
            text("SELECT alert_id, alert_type, dedupe_key, shipment_id FROM ops_alerts "
                 "WHERE alert_type = ANY(:t) AND cleared_at IS NULL"), {"t": alert_types}).mappings()}
    wanted = {s.key: s for s in specs}
    for key, spec in wanted.items():
        if key not in open_rows:
            run_item(report, f"alert.{spec.alert_type}", spec.shipment_id, lambda spec=spec: _raise(engine, clock, spec),
                     alert_type=spec.alert_type)
    if clears:
        for key, row in open_rows.items():
            if key not in wanted and key not in keep:
                run_item(report, f"alert.{row['alert_type']}", row["shipment_id"],
                         lambda row=row: _clear(engine, clock, row), alert_type=row["alert_type"])


# ------------------------------------------------------------------------------------------------ pickup overdue

def pickup_overdue(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """PLANNED / ASSIGNED, current check VALID, now >= planned_departure + pickup_overdue_min, no ACCEPTED pickup,
    no actual departure -> alert PICKUP_OVERDUE + escalation E3 (once). The alert clears when a pickup is accepted."""
    cutoff = clock.now() - timedelta(minutes=settings.pickup_overdue_min)
    with engine.connect() as c:
        rows = c.execute(
            text("""SELECT s.shipment_id, s.destination_facility_id AS facility_id, s.planned_departure_ts, s.driver_id
                    FROM shipments s JOIN order_checks oc ON oc.shipment_id = s.shipment_id AND oc.is_current
                    WHERE s.current_status IN ('PLANNED','ASSIGNED') AND oc.result = 'VALID'
                      AND s.actual_departure_ts IS NULL AND s.planned_departure_ts <= :cut
                      AND NOT EXISTS (SELECT 1 FROM pickup_events p WHERE p.shipment_id = s.shipment_id
                                      AND p.outcome = 'ACCEPTED')
                    ORDER BY s.planned_departure_ts LIMIT :n"""),
            {"cut": cutoff, "n": settings.sweeper_batch_limit + 1}).mappings().all()
    rows = cap_rows(list(rows), settings.sweeper_batch_limit, report, "pickup_overdue")
    truncated = "pickup_overdue" in report.truncated
    specs = []
    for r in rows:
        def escalate(conn: Connection, r=r) -> None:
            key = f"E3:PICKUP_OVERDUE:{r['shipment_id']}"
            if not escalated_before(conn, key):
                raise_escalation(
                    conn, clock, trigger_code="E3", trigger_detail="PICKUP_OVERDUE", shipment_id=r["shipment_id"],
                    driver_id=r["driver_id"], dedupe_key=key,
                    handoff={"summary_code": "PICKUP_OVERDUE",
                             "facts": {"planned_departure_ts": r["planned_departure_ts"].isoformat(),
                                       "overdue_after_min": settings.pickup_overdue_min}, "options_tried": []})
        specs.append(AlertSpec("PICKUP_OVERDUE", f"PICKUP_OVERDUE:{r['shipment_id']}", r["shipment_id"],
                               r["facility_id"],
                               details={"planned_departure_ts": r["planned_departure_ts"].isoformat(),
                                        "threshold_min": settings.pickup_overdue_min}, on_raise=escalate))
    reconcile(engine, clock, report, "pickup_overdue", ["PICKUP_OVERDUE"], specs, clears=not truncated)


# ------------------------------------------------------------------------------------------------ not at gate

def not_at_gate(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """CONFIRMED, now >= slot start - arrive_by_buffer_min, no official gate-in -> NOT_AT_GATE. Clears on gate-in
    or when the booking is no longer CONFIRMED (no-show, cancelled, started)."""
    now = clock.now()
    with engine.connect() as c:
        rows = c.execute(
            text("""SELECT c.claim_id::text AS claim_id, c.shipment_id, c.facility_id, c.window_start, s.dock_id
                    FROM capacity_claims c JOIN appointment_slots s ON s.slot_id = c.slot_id
                    WHERE c.status = 'CONFIRMED' AND c.run_index = 0 AND c.window_start <= :t
                      AND """ + NO_GATE_IN_SQL + """
                    ORDER BY c.window_start LIMIT :n"""),
            {"t": now + timedelta(minutes=settings.arrive_by_buffer_min), "n": settings.sweeper_batch_limit + 1}
        ).mappings().all()
    rows = cap_rows(list(rows), settings.sweeper_batch_limit, report, "not_at_gate")
    specs = [AlertSpec("NOT_AT_GATE", f"NOT_AT_GATE:{r['claim_id']}", r["shipment_id"], r["facility_id"], r["dock_id"],
                       {"claim_id": r["claim_id"], "window_start": r["window_start"].isoformat(),
                        "minutes_past_slot_start": _minutes(now - r["window_start"])})
             for r in rows]
    # a truncated list must not clear alerts that merely fell beyond the limit
    reconcile(engine, clock, report, "not_at_gate", ["NOT_AT_GATE"], specs, clears="not_at_gate" not in report.truncated)


# ------------------------------------------------------------------------------ yard wait, unload overrun, gate-out

def _stage_candidates(conn: Connection) -> dict[str, dict[str, Any]]:
    return {k: v for k, v in stage_times(conn).items()
            if v["current_status"] != "CANCELLED" and any(v[s] for s in ("gate_in", "dock_in", "unload_start", "unload_end"))}


def _booking_on_dock(conn: Connection, shipment_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        text("""SELECT c.claim_id::text AS claim_id, c.window_start, s.dock_id FROM capacity_claims c
                JOIN appointment_slots s ON s.slot_id = c.slot_id
                WHERE c.shipment_id = :s AND c.run_index = 0 AND c.status IN ('IN_PROGRESS','CONFIRMED')
                ORDER BY c.window_start DESC LIMIT 1"""), {"s": shipment_id}).mappings().first()
    return dict(row) if row else None


def yard_and_unload(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """LONG_YARD_WAIT (gate-in, no dock-in); UNLOAD_OVERRUN (+ NEXT_BOOKING_AT_RISK on the following booking of
    that dock): dock-in or unload start, no unload end, now >= start + expected_unload_min + unload_overrun_min."""
    now = clock.now()
    yard: list[AlertSpec] = []
    overrun: list[AlertSpec] = []
    at_risk: list[AlertSpec] = []
    with engine.connect() as c:
        for sid, st in _stage_candidates(c).items():
            if st["gate_out"] is not None:
                continue
            ref = st["dock_in"] or st["unload_start"]
            if st["gate_in"] and ref is None and now >= st["gate_in"] + timedelta(minutes=settings.yard_wait_alert_min):
                yard.append(AlertSpec("LONG_YARD_WAIT", f"LONG_YARD_WAIT:{sid}", sid, st["facility_id"], None,
                                      {"gate_in": st["gate_in"].isoformat(),
                                       "waited_min": _minutes(now - st["gate_in"]),
                                       "threshold_min": settings.yard_wait_alert_min}))
            if ref is not None and st["unload_end"] is None and st["expected_unload_min"]:
                limit = ref + timedelta(minutes=st["expected_unload_min"] + settings.unload_overrun_min)
                if now >= limit:
                    booking = _booking_on_dock(c, sid)
                    dock = (booking or {}).get("dock_id") or st["dock_id"]
                    over = _minutes(now - (ref + timedelta(minutes=st["expected_unload_min"])))
                    overrun.append(AlertSpec("UNLOAD_OVERRUN", f"UNLOAD_OVERRUN:{sid}", sid, st["facility_id"], dock,
                                             {"started_at": ref.isoformat(), "expected_unload_min": st["expected_unload_min"],
                                              "minutes_over": over, "threshold_min": settings.unload_overrun_min}))
                    if dock is not None:
                        start = (booking or {}).get("window_start") or ref
                        nxt = c.execute(
                            text("""SELECT c.claim_id::text AS claim_id, c.shipment_id, c.window_start FROM capacity_claims c
                                    JOIN appointment_slots s ON s.slot_id = c.slot_id
                                    WHERE s.dock_id = :d AND c.run_index = 0 AND c.shipment_id <> :sid
                                      AND c.status = 'CONFIRMED' AND c.window_start > :st
                                    ORDER BY c.window_start LIMIT 1"""),
                            {"d": dock, "sid": sid, "st": start}).mappings().first()
                        if nxt is not None:
                            at_risk.append(AlertSpec(
                                "NEXT_BOOKING_AT_RISK", f"NEXT_BOOKING_AT_RISK:{sid}:{nxt['claim_id']}",
                                nxt["shipment_id"], st["facility_id"], dock,
                                {"claim_id": nxt["claim_id"], "window_start": nxt["window_start"].isoformat(),
                                 "overrun_shipment_id": sid, "minutes_over": over}))
    reconcile(engine, clock, report, "yard_and_unload", ["LONG_YARD_WAIT"], yard)
    reconcile(engine, clock, report, "yard_and_unload", ["UNLOAD_OVERRUN"], overrun)
    reconcile(engine, clock, report, "yard_and_unload", ["NEXT_BOOKING_AT_RISK"], at_risk)


def gate_out_missing(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """Unload end recorded, no gate-out, now >= unload_end + gate_out_missing_min -> GATE_OUT_MISSING."""
    now = clock.now()
    specs = []
    with engine.connect() as c:
        for sid, st in _stage_candidates(c).items():
            if st["unload_end"] and st["gate_out"] is None and now >= st["unload_end"] + timedelta(
                    minutes=settings.gate_out_missing_min):
                specs.append(AlertSpec("GATE_OUT_MISSING", f"GATE_OUT_MISSING:{sid}", sid, st["facility_id"],
                                       st["dock_id"], {"unload_end": st["unload_end"].isoformat(),
                                                       "minutes_since": _minutes(now - st["unload_end"]),
                                                       "threshold_min": settings.gate_out_missing_min}))
    reconcile(engine, clock, report, "gate_out_missing", ["GATE_OUT_MISSING"], specs)


# ------------------------------------------------------------------------------------------------ driver reports

def driver_reports(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """A driver report is evidence only; it never moves a stage.
    DRIVER_REPORT_NOT_RECORDED: no official step after driver_report_unrecorded_min (clears when staff record it).
    DRIVER_STAFF_TIME_GAP: both exist and differ by more than driver_staff_gap_min (kept as evidence, never clears)."""
    now = clock.now()
    unrecorded: list[AlertSpec] = []
    gaps: list[AlertSpec] = []
    with engine.connect() as c:
        reports = c.execute(
            text("SELECT id, shipment_id, facility_id, report_type, reported_ts, received_at FROM driver_facility_reports "
                 "ORDER BY id")).mappings().all()
        stages = stage_times(c, sorted({r["shipment_id"] for r in reports}))
    for r in reports:
        official = stages.get(r["shipment_id"], {}).get(REPORT_STEP[r["report_type"]])
        base = {"report_id": r["id"], "report_type": r["report_type"], "reported_ts": r["reported_ts"].isoformat()}
        if official is None:
            if now >= r["received_at"] + timedelta(minutes=settings.driver_report_unrecorded_min):
                unrecorded.append(AlertSpec("DRIVER_REPORT_NOT_RECORDED", f"DRIVER_REPORT_NOT_RECORDED:{r['id']}",
                                            r["shipment_id"], r["facility_id"], None,
                                            base | {"threshold_min": settings.driver_report_unrecorded_min}))
        else:
            gap_td = abs(r["reported_ts"] - official)
            gap = _minutes(gap_td)  # display only: the comparison below is exact
            if gap_td > timedelta(minutes=settings.driver_staff_gap_min):
                gaps.append(AlertSpec("DRIVER_STAFF_TIME_GAP", f"DRIVER_STAFF_TIME_GAP:{r['id']}", r["shipment_id"],
                                      r["facility_id"], None,
                                      base | {"official_ts": official.isoformat(), "gap_min": gap,
                                              "threshold_min": settings.driver_staff_gap_min}))
    reconcile(engine, clock, report, "driver_reports", ["DRIVER_REPORT_NOT_RECORDED"], unrecorded)
    reconcile(engine, clock, report, "driver_reports", ["DRIVER_STAFF_TIME_GAP"], gaps, clears=False)


# ------------------------------------------------------------------------------------------------ booking unfit

def _fit_one(conn: Connection, booking: dict[str, Any], now: datetime, settings: Settings) -> UnfitBooking | None:
    """The check for ONE booking, so a failure of one booking can be caught on its own. The rules live in
    `capacity.report.booking_fit` (the report calls the same function)."""
    from setuhaul.capacity.report import booking_fit

    return booking_fit(conn, now, booking["booking"], settings)


def booking_unfit(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """One BOOKING_UNFIT alert per CONFIRMED / REQUESTED booking that no longer passes the current structural
    rules (same check as `capacity.report.booking_fit_report`, run per booking inside its own try: one bad booking
    is recorded as an error and keeps its current alert, it never stops the job). Seeded bookings are kept and
    flagged. The alert clears when the booking is moved, fixed or ended (it leaves the report). Runs on its own
    cadence (`booking_unfit_every_n_sweeps`)."""
    specs = []
    keep: set[str] = set()
    now = clock.now()
    with engine.connect() as c:
        bookings = [dict(r) for r in c.execute(text("""
            SELECT c.booking_ref::text AS booking, c.shipment_id, c.status, d.dock_code, s.dock_id, c.facility_id
            FROM capacity_claims c JOIN appointment_slots s ON s.slot_id = c.slot_id JOIN docks d ON d.dock_id = s.dock_id
            WHERE c.run_index = 0 AND c.status IN ('CONFIRMED','REQUESTED') ORDER BY c.shipment_id""")).mappings()]
        for b in bookings:
            try:
                u = _fit_one(c, b, now, settings)
            except Exception as exc:  # noqa: BLE001 - one bad booking must not kill the job
                report.errors.append(("booking_unfit", b["shipment_id"], type(exc).__name__))
                keep.add(f"BOOKING_UNFIT:{b['booking']}")
                continue
            if u is None:
                continue
            specs.append(AlertSpec("BOOKING_UNFIT", f"BOOKING_UNFIT:{u.claim_id}", u.shipment_id, b["facility_id"],
                                   b["dock_id"],
                                   {"claim_id": u.claim_id, "claim_status": u.status, "reasons": list(u.reasons),
                                    "run_min": u.run_min, "required_min": u.required_min,
                                    "slot_count": len(u.slot_ids)}))
    reconcile(engine, clock, report, "booking_unfit", ["BOOKING_UNFIT"], specs, keep=frozenset(keep))
