"""`system_invariants(conn)`: read-only audit. An empty list means the system is consistent.

It wraps the double-booking invariants (capacity/invariants.py) and adds audits that read the finished state:
the priority policy (moves per day, PRIORITY_DEFAULTED never moved), escalations without a hand-off record,
internal events in the outbox (B11 never enqueues them, so any row of an internal type is a violation), and (after a relay run) outbox rows that are not terminal.
No capacity decision is made here; it only reads. Thresholds come from Settings.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection, text

from setuhaul.capacity.invariants import violations as capacity_violations
from setuhaul.config import Settings, get_settings
from setuhaul.notify.routing import ROUTED_EVENTS

INTERNAL_EVENT_TYPES = ("BOOKING_RELEASED_FOR_MOVE",)  # never sent to drivers / customers (Q12); any outbox row of such a type, or of a type not in the routing table, is a violation

_MOVES_PER_DAY = """
SELECT a.shipment_id, (a.occurred_at AT TIME ZONE f.timezone)::date AS local_day, count(*) AS moves
FROM audit_log a JOIN shipments s ON s.shipment_id = a.shipment_id
JOIN facilities f ON f.facility_id = s.destination_facility_id
WHERE a.action = 'PRIORITY_RESCHEDULE'
GROUP BY 1, 2 HAVING count(*) > :max_moves"""

_DEFAULTED_MOVED = """
SELECT DISTINCT a.shipment_id FROM audit_log a
JOIN order_checks oc ON oc.shipment_id = a.shipment_id AND oc.is_current AND oc.priority_defaulted
WHERE a.action = 'PRIORITY_RESCHEDULE'"""

_NO_HANDOFF = """
SELECT escalation_id, trigger_code FROM escalations
WHERE handoff IS NULL OR handoff = '{}'::jsonb OR COALESCE(handoff ->> 'summary_code', '') = ''"""

_INTERNAL_FANNED_OUT = """
SELECT id, event_type, status FROM outbox WHERE event_type = ANY(:types) OR NOT (event_type = ANY(:routed))"""

_OUTBOX_NOT_TERMINAL = """
SELECT id, event_type, status FROM outbox WHERE status IN ('PENDING', 'FAILED')"""


@dataclass(frozen=True)
class Violation:
    code: str
    rows: list[dict[str, Any]] = field(default_factory=list)

    def __str__(self) -> str:
        return f"{self.code}: {self.rows[:5]}{' ...' if len(self.rows) > 5 else ''}"


def _rows(conn: Connection, sql: str, **params) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]


def system_invariants(conn: Connection, settings: Settings | None = None, *, relay_ran: bool = False) -> list[Violation]:
    """`relay_ran=True` also requires every outbox row to be terminal (DELIVERED / DEAD), for use after a B11 relay run."""
    settings = settings or get_settings()
    out = [Violation(name, rows) for name, rows in capacity_violations(conn).items()]
    checks = [
        ("priority_moves_per_day_exceeded", _MOVES_PER_DAY, {"max_moves": settings.max_moves_per_booking_per_day}),
        ("priority_defaulted_booking_moved", _DEFAULTED_MOVED, {}),
        ("escalation_without_handoff_record", _NO_HANDOFF, {}),
        ("internal_event_fanned_out", _INTERNAL_FANNED_OUT, {"types": list(INTERNAL_EVENT_TYPES), "routed": sorted(ROUTED_EVENTS)}),
    ]
    if relay_ran:
        checks.append(("outbox_row_not_terminal_after_relay", _OUTBOX_NOT_TERMINAL, {}))
    for code, sql, params in checks:
        rows = _rows(conn, sql, **params)
        if rows:
            out.append(Violation(code, rows))
    return out


def format_violations(found: list[Violation]) -> str:
    return "OK: no invariant violations" if not found else "\n".join(str(v) for v in found)
