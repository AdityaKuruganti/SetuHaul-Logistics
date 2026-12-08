"""Approval queue and escalation queue (B7 read models). Read-only.

Approval queue = decisions ops can take with one command: book the first slot for a valid order without a
booking, or confirm / reject / assign a dock / reroute a REQUESTED booking. Escalation queue = cases a human has
to handle (E1..E11) with their hand-off record. Booking requests are NEVER escalations.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Connection, text

from setuhaul.capacity.queries import UNBOOKABLE_SHIPMENT_STATUSES
from setuhaul.capacity.results import WindowOption
from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.facts import load_facts
from setuhaul.ops_views.common import active_bookings, rows
from setuhaul.scheduling.ranking import free_feasible_runs, overlap_into_next, rank_pairs
from setuhaul.tracing import start_span


def age_min(start: datetime | None, now: datetime) -> float | None:
    return None if start is None else max(0.0, round((now - start).total_seconds() / 60, 1))


def slot_options(conn: Connection, shipment_id: str, now: datetime, settings: Settings, *,
                 exclude_slots: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """B6-ranked free feasible runs for one shipment, each with the `start_slot_id` an ops command needs. Reads only."""
    bundle = load_facts(conn, shipment_id)
    eta = estimate_eta(bundle.shipment, bundle.eta_updates, now, settings)
    found = free_feasible_runs(conn, bundle, eta, now, settings, after=now, exclude_slots=exclude_slots)
    by_start, pairs, over = {}, [], {}
    for run, res in found:
        w = WindowOption(facility_id=bundle.facility.facility_id, window_start=run[0].slot_start_ts,
                         window_end=run[-1].slot_end_ts, free_slots=1, warnings=tuple(res.warnings),
                         needs_manual_approval=res.needs_manual_approval, slot_count=len(run))
        by_start[w.window_start] = (run, res)
        pairs.append((bundle.shipment, w))
        over[(shipment_id, w.facility_id, w.window_start)] = overlap_into_next(conn, run, bundle.shipment, settings)
    docks = bundle.docks
    out = []
    for r in rank_pairs(pairs, settings, overlap_min=over):
        run, _res = by_start[r.window.window_start]
        out.append({
            "start_slot_id": run[0].slot_id, "slot_ids": [x.slot_id for x in run], "dock_id": run[0].dock_id,
            "dock_code": docks[run[0].dock_id].dock_code if run[0].dock_id in docks else None,
            "facility_id": r.window.facility_id, "window_start": r.window.window_start,
            "window_end": r.window.window_end, "slot_count": r.window.slot_count, "warnings": list(r.warnings),
            "needs_manual_approval": r.window.needs_manual_approval, "fit_tier": r.fit_tier, "score": r.score})
    return out


def request_alternatives(conn: Connection, claim_id: str, now: datetime,
                         settings: Settings) -> list[dict[str, Any]] | None:
    """Other free feasible runs for ONE REQUESTED booking (its own slots excluded); None if no such request. Reads only."""
    got = rows(conn, "SELECT c.shipment_id, array_agg(x.slot_id) AS slot_ids FROM capacity_claims c "
                     "JOIN capacity_claims x ON x.booking_ref = c.booking_ref "
                     "WHERE c.claim_id::text = :c AND c.run_index = 0 AND c.status = 'REQUESTED' "
                     "GROUP BY c.shipment_id", c=claim_id)
    if not got:
        return None
    return slot_options(conn, got[0]["shipment_id"], now, settings, exclude_slots=frozenset(got[0]["slot_ids"]))


def approval_queue(conn: Connection, now: datetime, settings: Settings, *, facility_id: str | None = None,
                   with_options: bool = True) -> dict[str, list[dict[str, Any]]]:
    """{"book_first": [...], "requests": [...]}, oldest first, each with an overdue flag (request_overdue_min)."""
    overdue = timedelta(minutes=settings.request_overdue_min)
    with start_span("ops_views.approval_queue"):
        unbooked = rows(conn, f"""
            SELECT s.shipment_id, s.order_reference, s.destination_facility_id AS facility_id, s.customer_name,
                   s.priority_code, s.expected_unload_min, s.current_status, oc.checked_at, oc.priority_defaulted,
                   dr.driver_name, v.registration_number AS truck_registration
            FROM shipments s
            JOIN order_checks oc ON oc.shipment_id = s.shipment_id AND oc.is_current AND oc.result = 'VALID'
            LEFT JOIN drivers dr ON dr.driver_id = s.driver_id
            LEFT JOIN vehicles v ON v.vehicle_id = s.vehicle_id
            WHERE s.current_status NOT IN {tuple(UNBOOKABLE_SHIPMENT_STATUSES)!r}
              AND NOT EXISTS (SELECT 1 FROM capacity_claims c WHERE c.shipment_id = s.shipment_id
                              AND c.status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS'))
              AND (CAST(:f AS text) IS NULL OR s.destination_facility_id = :f)
            ORDER BY oc.checked_at, s.shipment_id""", f=facility_id)
        book_first = []
        for u in unbooked:
            waiting = age_min(u["checked_at"], now)
            book_first.append({
                **u, "kind": "BOOK_FIRST_SLOT", "waiting_min": waiting,
                "overdue": bool(u["checked_at"] and now - u["checked_at"] >= overdue),
                "options": slot_options(conn, u["shipment_id"], now, settings) if with_options else []})
        requests = []
        pending = active_bookings(conn, facility_id=facility_id, statuses=("REQUESTED",))
        pids = [b["shipment_id"] for b in pending]
        ships = {r["shipment_id"]: r for r in rows(
            conn, "SELECT shipment_id, order_reference, priority_code, customer_name FROM shipments "
                  "WHERE shipment_id = ANY(:i)", i=pids)}
        e8 = {}
        for r in rows(conn, "SELECT shipment_id, escalation_id FROM escalations WHERE shipment_id = ANY(:i) "
                            "AND trigger_code = 'E8' AND status <> 'RESOLVED' ORDER BY opened_at DESC", i=pids):
            e8[r["shipment_id"]] = r["escalation_id"]  # earliest wins (rows come newest first)
        for b in pending:
            sid = b["shipment_id"]
            ship = {k: v for k, v in ships[sid].items() if k != "shipment_id"}
            requested_at = b["requested_at"] or b["created_at"]
            requests.append({
                **ship, "kind": "REQUESTED_BOOKING", "shipment_id": sid, "claim_id": b["claim_id"],
                "facility_id": b["facility_id"], "dock_code": b["dock_code"], "window_start": b["window_start"],
                "window_end": b["window_end"], "slot_ids": list(b["slot_ids"]), "slot_count": b["slot_count"],
                "requested_at": requested_at, "waiting_min": age_min(requested_at, now),
                "overdue": now - requested_at >= overdue, "overdue_escalation_id": e8.get(sid),
                "alternatives": slot_options(conn, sid, now, settings, exclude_slots=frozenset(b["slot_ids"]))
                if with_options else []})
        requests.sort(key=lambda r: (r["requested_at"], r["claim_id"]))
        return {"book_first": book_first, "requests": requests}


def escalation_queue(conn: Connection, now: datetime, *, facility_id: str | None = None,
                     trigger_code: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    """OPEN / IN_PROGRESS escalations, oldest first, with the hand-off record, trigger and age."""
    out = []
    for e in rows(conn, """
            SELECT e.escalation_id, e.shipment_id, e.thread_id, e.driver_id, e.trigger_code, e.trigger_detail,
                   e.handoff, e.status, e.opened_at, e.assigned_to, s.order_reference, s.destination_facility_id
            FROM escalations e LEFT JOIN shipments s ON s.shipment_id = e.shipment_id
            WHERE e.status IN ('OPEN','IN_PROGRESS')
              AND (CAST(:t AS text) IS NULL OR e.trigger_code = :t)
              AND (CAST(:st AS text) IS NULL OR e.status = :st)
              AND (CAST(:f AS text) IS NULL OR s.destination_facility_id = :f
                   OR (e.handoff->'facts'->>'facility_id') = :f)
            ORDER BY e.opened_at, e.escalation_id""", t=trigger_code, st=status, f=facility_id):
        out.append({**e, "age_min": age_min(e["opened_at"], now), "queue": "ESCALATION"})
    return out


def escalation_threads(conn: Connection, queue: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """escalation_id -> its chat thread (the escalation's own, else the shipment's newest) with the takeover flag and the
    last 5 messages, for the takeover panel. Escalations without a thread have no entry. Read-only."""
    out: dict[str, dict[str, Any]] = {}
    for e in queue:
        row = None
        if e.get("thread_id"):
            row = conn.execute(text(
                "SELECT t.thread_id, coalesce(c.takeover, false) AS takeover, c.taken_by FROM chat_threads t "
                "LEFT JOIN thread_controls c ON c.thread_id = t.thread_id WHERE t.thread_id = :t"),
                {"t": e["thread_id"]}).mappings().first()
        if row is None and e.get("shipment_id"):
            row = conn.execute(text(
                "SELECT t.thread_id, coalesce(c.takeover, false) AS takeover, c.taken_by FROM chat_threads t "
                "LEFT JOIN thread_controls c ON c.thread_id = t.thread_id WHERE t.shipment_id = :s "
                "ORDER BY t.opened_at DESC, t.thread_id DESC LIMIT 1"), {"s": e["shipment_id"]}).mappings().first()
        if row is None:
            continue
        msgs = conn.execute(text(
            "SELECT sender_type, message_text, message_ts FROM chat_messages WHERE thread_id = :t AND NOT is_duplicate "
            "ORDER BY message_ts DESC, chat_message_id DESC LIMIT 5"), {"t": row["thread_id"]}).mappings().all()
        out[e["escalation_id"]] = {**dict(row), "messages": [dict(m) for m in reversed(msgs)]}
    return out
