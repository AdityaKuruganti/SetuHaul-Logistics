"""Effectiveness metrics (architecture 13c). Every function takes a window [start, end) and an optional facility and
returns plain numbers / dicts. Each docstring states the formula and the data source. Rates are fractions (0..1)
unless the name says "per_100"; a metric with an empty denominator returns None, never 0.

Facility scope: the shipment's destination facility (or the event's facility for gate and dock events).
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, text

from setuhaul.capacity import invariants
from setuhaul.config import Settings, get_settings
from setuhaul.costs import rollup as R
from setuhaul.traces import fulfilment as F


def _ratio(a, b):
    return None if not b else a / b


def _closed_exceptions(conn, settings, start, end, facility_id):
    cases = F.build_cases(conn, settings, case_type="DRIVER_EXCEPTION")
    fac = _shipment_facilities(conn)
    return [c for c in cases if c["ended_at"] is not None and start <= c["ended_at"] < end
            and (facility_id is None or fac.get(c["shipment_id"]) == facility_id)]


def _shipment_facilities(conn) -> dict[str, str]:
    return dict(conn.execute(text("SELECT shipment_id, destination_facility_id FROM shipments")).all())


def automation_rate(conn: Connection, start: datetime, end: datetime, facility_id: str | None = None,
                    settings: Settings | None = None) -> dict:
    """Driver exceptions resolved without an escalation / driver exceptions resolved.
    Source: fulfilment DRIVER_EXCEPTION cases that ended in the window; an escalation counts against a case when one
    was opened for its shipment between the case start and end."""
    settings = settings or get_settings()
    cases = _closed_exceptions(conn, settings, start, end, facility_id)
    escalated = 0
    for c in cases:
        n = conn.execute(text("SELECT count(*) FROM escalations WHERE shipment_id = :s AND opened_at >= :a "
                              "AND opened_at <= :b"), {"s": c["shipment_id"], "a": c["started_at"], "b": c["ended_at"]}).scalar_one()
        escalated += 1 if n else 0
    return {"resolved": len(cases), "without_escalation": len(cases) - escalated,
            "rate": _ratio(len(cases) - escalated, len(cases))}


def escalation_rate(conn: Connection, start: datetime, end: datetime, facility_id: str | None = None) -> dict:
    """Escalations per 100 orders, by trigger code. Escalations opened in the window / orders active in the window
    (usage or audit rows; see costs.rollup.active_orders). Source: escalations, audit_log, usage_events."""
    rows = conn.execute(text(
        """SELECT e.trigger_code, count(*) AS n FROM escalations e LEFT JOIN shipments s USING (shipment_id)
           WHERE e.opened_at >= :s AND e.opened_at < :e
             AND (CAST(:f AS text) IS NULL OR s.destination_facility_id = :f) GROUP BY 1 ORDER BY 1"""),
        {"s": start, "e": end, "f": facility_id}).all()
    orders = _active_orders(conn, start, end, facility_id)
    total = sum(n for _, n in rows)
    return {"escalations": total, "orders": len(orders), "per_100_orders": _ratio(Decimal(total) * 100, len(orders)),
            "by_trigger": {t: n for t, n in rows}}


def _active_orders(conn, start, end, facility_id) -> list[str]:
    ids = R.active_orders(conn, start, end)
    if facility_id is None or not ids:
        return ids
    fac = _shipment_facilities(conn)
    return [i for i in ids if fac.get(i) == facility_id]


def ops_minutes_per_order(conn: Connection, start: datetime, end: datetime, facility_id: str | None = None,
                          settings: Settings | None = None) -> dict:
    """Sum of OPS_MINUTES usage / orders active in the window. Source: usage_events (queue items, takeovers)."""
    rows = [u for u in R.load_priced_usage(conn, settings, start=start, end=end, facility_id=facility_id)
            if u.unit == R.OPS_MINUTES]
    minutes = sum((u.quantity for u in rows), Decimal(0))
    orders = _active_orders(conn, start, end, facility_id)
    return {"ops_minutes": minutes, "orders": len(orders), "per_order": _ratio(minutes, len(orders))}


def time_to_confirm(conn: Connection, start: datetime, end: datetime, facility_id: str | None = None,
                    settings: Settings | None = None) -> dict:
    """Booking request -> ops decision, in minutes, for requests decided in the window; `over_threshold` counts those
    over `time_to_confirm_threshold_min`. Source: fulfilment BOOKING_REQUEST cases (capacity_claims)."""
    settings = settings or get_settings()
    fac = _shipment_facilities(conn)
    mins = [c["total_seconds"] / 60 for c in F.build_cases(conn, settings, case_type="BOOKING_REQUEST")
            if c["ended_at"] is not None and start <= c["ended_at"] < end
            and (facility_id is None or fac.get(c["shipment_id"]) == facility_id)]
    return {"count": len(mins), "p50_min": F.percentile(mins, 0.5), "p95_min": F.percentile(mins, 0.95),
            "over_threshold": sum(1 for m in mins if m > settings.time_to_confirm_threshold_min),
            "threshold_min": settings.time_to_confirm_threshold_min}


def llm_cost_per_resolved_exception(conn: Connection, start: datetime, end: datetime, facility_id: str | None = None,
                                    settings: Settings | None = None) -> dict:
    """LLM cost (priced LLM_* usage in the window) / driver exceptions resolved in the window. Unpriced LLM rows are
    reported, not counted as 0. Source: usage_events x price_book; fulfilment DRIVER_EXCEPTION cases."""
    settings = settings or get_settings()
    rows = [u for u in R.load_priced_usage(conn, settings, start=start, end=end, facility_id=facility_id) if R.is_llm(u)]
    cost = sum((u.cost for u in rows if u.cost is not None), Decimal(0))
    resolved = len(_closed_exceptions(conn, settings, start, end, facility_id))
    return {"llm_cost": cost, "resolved": resolved, "per_resolved": _ratio(cost, resolved),
            "unpriced_rows": sum(1 for u in rows if u.status == R.UNPRICED)}


def guard_block_rate(conn: Connection, start: datetime, end: datetime, settings: Settings | None = None) -> dict:
    """Guard blocks per 100 graph runs. Source: trace_spans: runs = component `graph`, operation `run`; blocks = spans
    of the `guard_components` (tool_guard / output_guard) with outcome or guard_outcome BLOCKED."""
    settings = settings or get_settings()
    runs = conn.execute(text("SELECT count(*) FROM trace_spans WHERE component = 'graph' AND operation = 'run' "
                             "AND started_at >= :s AND started_at < :e"), {"s": start, "e": end}).scalar_one()
    blocks = conn.execute(text(
        """SELECT count(*) FROM trace_spans WHERE component = ANY(:g) AND started_at >= :s AND started_at < :e
           AND (attributes->>'outcome' = 'BLOCKED' OR attributes->>'guard_outcome' = 'BLOCKED')"""),
        {"g": settings.guard_components, "s": start, "e": end}).scalar_one()
    return {"graph_runs": runs, "blocks": blocks, "per_100_runs": _ratio(Decimal(blocks) * 100, runs)}


def safety_violations(conn: Connection, settings: Settings | None = None) -> dict:
    """Double bookings and priority-policy violations. Must be 0.
    Double bookings: the capacity invariant queries (any invariant violated). Priority policy: (a) a booking moved
    for another load whose order check says PRIORITY_DEFAULTED; (b) a booking moved more than
    `max_moves_per_booking_per_day` times in one local day. Source: capacity.invariants, audit_log, order_checks."""
    settings = settings or get_settings()
    found = invariants.violations(conn)
    moved_defaulted = conn.execute(text(
        """SELECT DISTINCT a.shipment_id FROM audit_log a JOIN order_checks oc
             ON oc.shipment_id = a.shipment_id AND oc.is_current
           WHERE a.action = 'CLAIM_CANCELLED_PRIORITY_RESCHEDULE' AND oc.priority_defaulted""")).scalars().all()
    too_many = conn.execute(text(
        """SELECT a.shipment_id FROM audit_log a JOIN shipments s USING (shipment_id)
           JOIN facilities f ON f.facility_id = s.destination_facility_id
           WHERE a.action = 'CLAIM_CANCELLED_PRIORITY_RESCHEDULE'
           GROUP BY a.shipment_id, (a.occurred_at AT TIME ZONE f.timezone)::date
           HAVING count(*) > :mx"""), {"mx": settings.max_moves_per_booking_per_day}).scalars().all()
    return {"double_bookings": sum(len(v) for v in found.values()), "invariants_violated": sorted(found),
            "priority_policy_violations": len(set(moved_defaulted)) + len(set(too_many)),
            "moved_while_priority_defaulted": sorted(set(moved_defaulted)), "moved_too_often": sorted(set(too_many))}


def on_time_arrival(conn: Connection, start: datetime, end: datetime, facility_id: str | None = None,
                    settings: Settings | None = None) -> dict:
    """Gate-in no later than the confirmed window start + `on_time_grace_min` (early counts as on time) / gate-ins of
    booked trucks in the window. Source: facility_events GATE_IN (not undone, `NOT is_unbooked`) x the shipment's
    confirmed / in-progress / completed booking."""
    settings = settings or get_settings()
    rows = conn.execute(text(
        """SELECT e.shipment_id, e.event_ts, c.window_start FROM facility_events e
           JOIN capacity_claims c ON c.shipment_id = e.shipment_id AND c.run_index = 0 AND c.facility_id = e.facility_id
                AND c.status IN ('CONFIRMED','IN_PROGRESS','COMPLETED')
           WHERE e.event_type = 'GATE_IN' AND e.undone_at IS NULL AND NOT e.is_unbooked
             AND e.event_ts >= :s AND e.event_ts < :e AND (CAST(:f AS text) IS NULL OR e.facility_id = :f)"""),
        {"s": start, "e": end, "f": facility_id}).all()
    from datetime import timedelta
    grace = timedelta(minutes=settings.on_time_grace_min)
    on_time = sum(1 for _, ts, ws in rows if ts <= ws + grace)
    return {"arrivals": len(rows), "on_time": on_time, "rate": _ratio(on_time, len(rows))}


def detention_minutes(conn: Connection, start: datetime, end: datetime, facility_id: str | None = None,
                      settings: Settings | None = None) -> dict:
    """Yard wait beyond `yard_wait_alert_min`: sum of max(0, first DOCK_IN - first GATE_IN - threshold) minutes, for
    gate-ins in the window. Source: facility_events (not undone, `NOT is_unbooked` on the gate-in)."""
    settings = settings or get_settings()
    rows = conn.execute(text(
        """SELECT g.shipment_id, EXTRACT(EPOCH FROM (d.ts - g.ts)) / 60 AS wait_min FROM
             (SELECT shipment_id, min(event_ts) ts FROM facility_events WHERE event_type = 'GATE_IN'
                AND undone_at IS NULL AND NOT is_unbooked AND event_ts >= :s AND event_ts < :e
                AND (CAST(:f AS text) IS NULL OR facility_id = :f) GROUP BY shipment_id) g
           JOIN LATERAL (SELECT min(event_ts) ts FROM facility_events x WHERE x.shipment_id = g.shipment_id
                AND x.event_type = 'DOCK_IN' AND x.undone_at IS NULL AND x.event_ts >= g.ts) d ON d.ts IS NOT NULL"""),
        {"s": start, "e": end, "f": facility_id}).all()
    over = [max(Decimal(0), Decimal(str(w)) - settings.yard_wait_alert_min) for _, w in rows]
    return {"trucks": len(rows), "detention_minutes": sum(over, Decimal(0)),
            "trucks_over_threshold": sum(1 for o in over if o > 0), "threshold_min": settings.yard_wait_alert_min}


def driver_staff_gaps_and_late_entries(conn: Connection, start: datetime, end: datetime,
                                       facility_id: str | None = None, settings: Settings | None = None) -> dict:
    """Per facility: late entries (facility_events.is_late_entry) and driver-vs-staff gaps (a driver report whose
    time differs from the staff record of the same step by more than `driver_staff_gap_min`).
    Source: facility_events, driver_facility_reports (GATE_IN->GATE_IN, DOCK_IN->DOCK_IN, DELIVERED->UNLOAD_END)."""
    settings = settings or get_settings()
    late = conn.execute(text(
        """SELECT facility_id, count(*) FROM facility_events WHERE is_late_entry AND undone_at IS NULL
           AND event_ts >= :s AND event_ts < :e AND (CAST(:f AS text) IS NULL OR facility_id = :f)
           GROUP BY 1 ORDER BY 1"""), {"s": start, "e": end, "f": facility_id}).all()
    gaps = conn.execute(text(
        """SELECT r.facility_id, count(*) FROM driver_facility_reports r JOIN LATERAL (
             SELECT e.event_ts FROM facility_events e WHERE e.shipment_id = r.shipment_id AND e.facility_id = r.facility_id
               AND e.undone_at IS NULL
               AND e.event_type = CASE r.report_type WHEN 'DELIVERED' THEN 'UNLOAD_END' ELSE r.report_type END
             ORDER BY abs(EXTRACT(EPOCH FROM (r.reported_ts - e.event_ts))) LIMIT 1) e ON true
           WHERE r.reported_ts >= :s AND r.reported_ts < :e AND (CAST(:f AS text) IS NULL OR r.facility_id = :f)
             AND abs(EXTRACT(EPOCH FROM (r.reported_ts - e.event_ts))) / 60 > :gap GROUP BY 1 ORDER BY 1"""),
        {"s": start, "e": end, "f": facility_id, "gap": settings.driver_staff_gap_min}).all()
    return {"late_entries": {f: n for f, n in late}, "driver_staff_gaps": {f: n for f, n in gaps}}


def notification_failure_rate(conn: Connection, start: datetime, end: datetime) -> dict:
    """Failed / sent notification messages, by channel. Source: usage_events NOTIFICATION_MESSAGE (one per message
    sent, including failed ones, with attributes.status = FAILED for a failure)."""
    rows = conn.execute(text(
        """SELECT coalesce(channel, 'none'), count(*), count(*) FILTER (WHERE attributes->>'status' = 'FAILED')
           FROM usage_events WHERE unit = 'NOTIFICATION_MESSAGE' AND occurred_at >= :s AND occurred_at < :e
           GROUP BY 1 ORDER BY 1"""), {"s": start, "e": end}).all()
    by_channel = {c: {"sent": n, "failed": f, "rate": _ratio(f, n)} for c, n, f in rows}
    sent, failed = sum(n for _, n, _ in rows), sum(f for _, _, f in rows)
    return {"sent": sent, "failed": failed, "rate": _ratio(failed, sent), "by_channel": by_channel}


def all_metrics(conn: Connection, start: datetime, end: datetime, facility_id: str | None = None,
                settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    return {
        "automation": automation_rate(conn, start, end, facility_id, settings),
        "escalations": escalation_rate(conn, start, end, facility_id),
        "ops_minutes": ops_minutes_per_order(conn, start, end, facility_id, settings),
        "time_to_confirm": time_to_confirm(conn, start, end, facility_id, settings),
        "llm_cost_per_resolved_exception": llm_cost_per_resolved_exception(conn, start, end, facility_id, settings),
        "guard_blocks": guard_block_rate(conn, start, end, settings),
        "safety": safety_violations(conn, settings),
        "on_time": on_time_arrival(conn, start, end, facility_id, settings),
        "detention": detention_minutes(conn, start, end, facility_id, settings),
        "recording": driver_staff_gaps_and_late_entries(conn, start, end, facility_id, settings),
        "notification_failures": notification_failure_rate(conn, start, end),
    }
