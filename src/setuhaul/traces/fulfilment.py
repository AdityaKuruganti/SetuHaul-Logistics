"""Fulfilment cases: one business request from start to done, across many HTTP / chat requests and human waiting.

Built read-only from `audit_log`, `capacity_claims`, `escalations`, `pickup_events`, `facility_events`, the outbox and
`trace_spans` (no extra table). Five types:

| type             | starts                                   | ends                                           |
|------------------|------------------------------------------|------------------------------------------------|
| DRIVER_EXCEPTION | first `exception_start_actions` audit row| first `exception_end_actions` audit row after  |
| BOOKING_REQUEST  | claim `requested_at`                     | ops confirm (`confirmed_at`) or reject         |
| ESCALATION       | `opened_at`                              | `resolved_at`                                  |
| ORDER            | shipment `created_at`                    | unload end, or the cancel                      |
| PICKUP           | planned departure                        | pickup recorded (`recorded_at`)                |

Each case: `total_seconds` (None while open; `age_seconds` instead), a `steps` timeline (every step has the seconds
since the previous one, and a `waiting` flag when the time was a human wait) and the `request_ids` of the roots that
touched the case's shipment while it ran (links to the trace explorer). Durations are exact differences of stored
timestamps. Percentiles are linear-interpolated.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Connection, text

from setuhaul.config import Settings, get_settings

CASE_TYPES = ("DRIVER_EXCEPTION", "BOOKING_REQUEST", "ESCALATION", "ORDER", "PICKUP")
WAITING_STEPS = frozenset({"ops_decision", "ops_resolution", "waiting_for_ops", "unloading_wait"})


def _secs(a: datetime, b: datetime) -> float:
    return round((b - a).total_seconds(), 3)


def make_steps(points: list[tuple[str, datetime]]) -> list[dict[str, Any]]:
    """[(step, at)] -> timeline with the seconds since the previous step (0 for the first)."""
    points = sorted(points, key=lambda p: p[1])
    steps, prev = [], None
    for name, at in points:
        steps.append({"step": name, "at": at, "seconds_since_previous": 0.0 if prev is None else _secs(prev, at),
                      "waiting": name in WAITING_STEPS})
        prev = at
    return steps


def _case(case_type: str, key: str, shipment_id: str | None, started: datetime, ended: datetime | None,
          outcome: str | None, points: list[tuple[str, datetime]], now: datetime | None) -> dict[str, Any]:
    return {"case_type": case_type, "case_key": key, "shipment_id": shipment_id, "started_at": started,
            "ended_at": ended, "outcome": outcome,
            "total_seconds": _secs(started, ended) if ended else None,
            "age_seconds": None if ended or now is None else _secs(started, now),
            "steps": make_steps(points), "request_ids": []}


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    pos = (len(v) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (pos - lo), 3)


# ------------------------------------------------------------------------------------------------ builders

def _driver_exceptions(conn: Connection, s: Settings, now) -> list[dict]:
    rows = conn.execute(text(
        """SELECT shipment_id, action, occurred_at FROM audit_log
           WHERE shipment_id IS NOT NULL AND action = ANY(:acts) ORDER BY shipment_id, occurred_at, id"""),
        {"acts": list({*s.exception_start_actions, *s.exception_end_actions})}).mappings().all()
    cases, open_case = [], {}
    for r in rows:
        sid = r["shipment_id"]
        if sid in open_case and r["action"] in s.exception_end_actions:
            start, points = open_case.pop(sid)
            points.append((r["action"], r["occurred_at"]))
            case = _case("DRIVER_EXCEPTION", f"{sid}@{start.isoformat()}", sid, start, r["occurred_at"], r["action"],
                         points, now)
            case["steps"][-1]["waiting"] = False
            _mark_wait(case)
            cases.append(case)
        elif sid not in open_case and r["action"] in s.exception_start_actions:
            open_case[sid] = (r["occurred_at"], [("driver_reported", r["occurred_at"])])
    for sid, (start, points) in open_case.items():
        case = _case("DRIVER_EXCEPTION", f"{sid}@{start.isoformat()}", sid, start, None, None, points, now)
        cases.append(case)
    return cases


def _mark_wait(case: dict) -> None:
    """The last step of a closed case is the end of a human wait when it was an ops action."""
    if len(case["steps"]) > 1 and case["steps"][-1]["step"] in ("BOOKING_CONFIRMED", "BOOKING_MOVED", "ESCALATION_RESOLVED"):
        case["steps"][-1]["waiting"] = True


def _booking_requests(conn: Connection, now) -> list[dict]:
    rows = conn.execute(text(
        """SELECT c.claim_id::text AS claim_id, c.shipment_id, c.status, c.requested_at, c.confirmed_at, c.ended_at,
                  o.delivered_at
           FROM capacity_claims c
           LEFT JOIN outbox o ON o.dedupe_key = 'BOOKING_CONFIRMED:' || c.claim_id::text AND o.delivered_at IS NOT NULL
           WHERE c.requested_at IS NOT NULL AND c.run_index = 0 ORDER BY c.requested_at""")).mappings().all()
    cases = []
    for r in rows:
        points = [("requested", r["requested_at"])]
        end, outcome = None, None
        if r["confirmed_at"] is not None:
            end, outcome = r["confirmed_at"], "CONFIRMED"
        elif r["status"] == "REJECTED" and r["ended_at"] is not None:
            end, outcome = r["ended_at"], "REJECTED"
        if end:
            points.append(("ops_decision", end))
        if r["delivered_at"] is not None and end is not None and r["delivered_at"] >= end:
            points.append(("driver_notified", r["delivered_at"]))
        cases.append(_case("BOOKING_REQUEST", r["claim_id"], r["shipment_id"], r["requested_at"], end, outcome, points, now))
    return cases


def _escalations(conn: Connection, now) -> list[dict]:
    rows = conn.execute(text(
        """SELECT e.escalation_id, e.shipment_id, e.opened_at, e.resolved_at, e.resolution,
                  (SELECT min(a.occurred_at) FROM audit_log a WHERE a.entity_type = 'escalation'
                    AND a.entity_id = e.escalation_id AND a.action = 'ESCALATION_TAKEN') AS taken_at
           FROM escalations e ORDER BY e.opened_at""")).mappings().all()
    cases = []
    for r in rows:
        points = [("raised", r["opened_at"])]
        if r["taken_at"] is not None:
            points.append(("taken_by_ops", r["taken_at"]))
        if r["resolved_at"] is not None:
            points.append(("ops_resolution", r["resolved_at"]))
        cases.append(_case("ESCALATION", r["escalation_id"], r["shipment_id"], r["opened_at"], r["resolved_at"],
                           r["resolution"], points, now))
    return cases


def _orders(conn: Connection, now) -> list[dict]:
    rows = conn.execute(text(
        """SELECT s.shipment_id, s.created_at, s.current_status, s.updated_at,
                  (SELECT min(event_ts) FROM facility_events e WHERE e.shipment_id = s.shipment_id
                     AND e.event_type = 'UNLOAD_END' AND e.undone_at IS NULL) AS unload_end,
                  (SELECT min(event_ts) FROM facility_events e WHERE e.shipment_id = s.shipment_id
                     AND e.event_type = 'GATE_IN' AND e.undone_at IS NULL AND NOT e.is_unbooked) AS gate_in,
                  (SELECT min(occurred_at) FROM audit_log a WHERE a.shipment_id = s.shipment_id
                     AND a.action = 'BOOKING_CONFIRMED') AS booked_at,
                  (SELECT min(recorded_at) FROM pickup_events p WHERE p.shipment_id = s.shipment_id) AS picked_at,
                  (SELECT min(occurred_at) FROM audit_log a WHERE a.shipment_id = s.shipment_id
                     AND a.action = 'ORDER_CANCELLED') AS cancelled_at
           FROM shipments s ORDER BY s.created_at""")).mappings().all()
    cases = []
    for r in rows:
        points = [("created", r["created_at"])]
        for name, col in (("booked", "booked_at"), ("picked_up", "picked_at"), ("gate_in", "gate_in")):
            if r[col] is not None and r[col] >= r["created_at"]:
                points.append((name, r[col]))
        end, outcome = None, None
        if r["unload_end"] is not None:
            end, outcome = r["unload_end"], "DELIVERED"
        elif r["current_status"] == "CANCELLED":
            end, outcome = (r["cancelled_at"] or r["updated_at"]), "CANCELLED"
        if end is not None:
            end = max(end, r["created_at"])
            points.append(("delivered" if outcome == "DELIVERED" else "cancelled", end))
        cases.append(_case("ORDER", r["shipment_id"], r["shipment_id"], r["created_at"], end, outcome, points, now))
    return cases


def _pickups(conn: Connection, now) -> list[dict]:
    rows = conn.execute(text(
        """SELECT s.shipment_id, s.planned_departure_ts,
                  (SELECT min(recorded_at) FROM pickup_events p WHERE p.shipment_id = s.shipment_id) AS recorded_at
           FROM shipments s WHERE s.current_status <> 'CANCELLED' ORDER BY s.planned_departure_ts""")).mappings().all()
    cases = []
    for r in rows:
        points = [("planned_departure", r["planned_departure_ts"])]
        end = r["recorded_at"]
        if end is not None:
            points.append(("pickup_recorded", end))
        cases.append(_case("PICKUP", r["shipment_id"], r["shipment_id"], r["planned_departure_ts"], end,
                           "RECORDED" if end else None, points, now))
    return cases


def build_cases(conn: Connection, settings: Settings | None = None, *, case_type: str | None = None,
                start: datetime | None = None, end: datetime | None = None, shipment_id: str | None = None,
                now: datetime | None = None, with_requests: bool = False) -> list[dict]:
    """Cases (optionally one type / one shipment) whose START is in [start, end)."""
    settings = settings or get_settings()
    builders = {
        "DRIVER_EXCEPTION": lambda: _driver_exceptions(conn, settings, now),
        "BOOKING_REQUEST": lambda: _booking_requests(conn, now),
        "ESCALATION": lambda: _escalations(conn, now),
        "ORDER": lambda: _orders(conn, now),
        "PICKUP": lambda: _pickups(conn, now),
    }
    if case_type is not None and case_type not in builders:
        raise ValueError(f"unknown case type {case_type!r}")
    out: list[dict] = []
    for name, fn in builders.items():
        if case_type in (None, name):
            out.extend(fn())
    out = [c for c in out if (shipment_id is None or c["shipment_id"] == shipment_id)
           and (start is None or c["started_at"] >= start) and (end is None or c["started_at"] < end)]
    if with_requests:
        for c in out:
            c["request_ids"] = request_ids_for(conn, c["shipment_id"], c["started_at"], c["ended_at"])
    return sorted(out, key=lambda c: c["started_at"])


def request_ids_for(conn: Connection, shipment_id: str | None, start: datetime, end: datetime | None) -> list[str]:
    if not shipment_id:
        return []
    return list(conn.execute(text(
        """SELECT request_id FROM trace_spans WHERE is_root AND trace_key = :k AND request_id IS NOT NULL
             AND started_at >= :s AND (CAST(:e AS timestamptz) IS NULL OR started_at <= :e) ORDER BY started_at"""),
        {"k": shipment_id, "s": start, "e": end}).scalars())


def case_stats(cases: list[dict], *, ageing_min: int, top: int = 5) -> dict[str, Any]:
    """p50 / p95 of closed cases per type, open cases ageing past `ageing_min`, the slowest closed cases."""
    stats: dict[str, Any] = {}
    for t in CASE_TYPES:
        mine = [c for c in cases if c["case_type"] == t]
        closed = [c["total_seconds"] for c in mine if c["total_seconds"] is not None]
        ageing = [c for c in mine if c["total_seconds"] is None and (c["age_seconds"] or 0) >= ageing_min * 60]
        stats[t] = {"closed": len(closed), "open": len(mine) - len(closed), "p50_seconds": percentile(closed, 0.5),
                    "p95_seconds": percentile(closed, 0.95), "ageing_open": len(ageing)}
    slowest = sorted((c for c in cases if c["total_seconds"] is not None), key=lambda c: -c["total_seconds"])[:top]
    stats["slowest"] = [{"case_type": c["case_type"], "case_key": c["case_key"], "shipment_id": c["shipment_id"],
                         "total_seconds": c["total_seconds"]} for c in slowest]
    return stats
