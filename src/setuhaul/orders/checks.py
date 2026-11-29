"""Order checks: pure evaluate_order() plus run_checks() that persists the result.

Hard checks (any failure -> INVALID): ORDER_ID_MISSING, ORDER_ID_DUPLICATE,
DESTINATION_UNKNOWN_OR_INACTIVE, LOAD_DETAILS_MISSING, DRIVER_MISSING_OR_INACTIVE,
TRUCK_MISSING_INACTIVE_OR_UNFIT. Priority is soft: it never makes an order INVALID; the
PRIORITY_DEFAULTED flag is stored on the check row.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection, text

from setuhaul.clock import Clock
from setuhaul.escalations import raise_escalation
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.tracing import start_span

ACTIVE_APPOINTMENT_STATUSES = ("PENDING_CONFIRMATION", "CONFIRMED", "IN_PROGRESS")
TERMINAL_STATUSES = ("COMPLETED", "CANCELLED")
LOAD_FIELDS = ("load_weight_kg", "required_dock_type", "temperature_control_required", "expected_unload_min")


@dataclass(frozen=True)
class OrderFacts:
    order_reference: str | None
    duplicate_order_reference: bool = False
    destination_exists: bool = False
    destination_active: bool = False
    load_weight_kg: int | None = None
    required_dock_type: str | None = None
    temperature_control_required: bool | None = None
    expected_unload_min: int | None = None
    driver_id: str | None = None
    driver_exists: bool = False
    driver_status: str | None = None
    vehicle_id: str | None = None
    vehicle_exists: bool = False
    vehicle_active: bool = False
    vehicle_capacity_kg: int | None = None
    vehicle_refrigeration_capable: bool = False


@dataclass(frozen=True)
class CheckResult:
    result: str  # VALID | INVALID
    failures: list[dict[str, Any]] = field(default_factory=list)

    @property
    def codes(self) -> list[str]:
        return [f["code"] for f in self.failures]


def evaluate_order(facts: OrderFacts) -> CheckResult:
    failures: list[dict[str, Any]] = []

    def fail(code: str, *detail: str) -> None:
        failures.append({"code": code, "detail": list(detail)})

    if facts.order_reference is None or not facts.order_reference.strip():
        fail("ORDER_ID_MISSING")
    elif facts.duplicate_order_reference:
        fail("ORDER_ID_DUPLICATE")

    if not facts.destination_exists:
        fail("DESTINATION_UNKNOWN_OR_INACTIVE", "UNKNOWN")
    elif not facts.destination_active:
        fail("DESTINATION_UNKNOWN_OR_INACTIVE", "INACTIVE")

    missing = [name for name in LOAD_FIELDS if getattr(facts, name) is None]
    if missing:
        fail("LOAD_DETAILS_MISSING", *missing)

    if facts.driver_id is None:
        fail("DRIVER_MISSING_OR_INACTIVE", "NOT_ASSIGNED")
    elif not facts.driver_exists:
        fail("DRIVER_MISSING_OR_INACTIVE", "UNKNOWN")
    elif facts.driver_status != "ACTIVE":
        fail("DRIVER_MISSING_OR_INACTIVE", f"STATUS_{facts.driver_status}")

    if facts.vehicle_id is None:
        fail("TRUCK_MISSING_INACTIVE_OR_UNFIT", "NOT_ASSIGNED")
    elif not facts.vehicle_exists:
        fail("TRUCK_MISSING_INACTIVE_OR_UNFIT", "UNKNOWN")
    else:
        reasons = []
        if not facts.vehicle_active:
            reasons.append("INACTIVE")
        if (facts.load_weight_kg is not None and facts.vehicle_capacity_kg is not None
                and facts.vehicle_capacity_kg < facts.load_weight_kg):
            reasons.append("CAPACITY_BELOW_LOAD")
        if facts.temperature_control_required and not facts.vehicle_refrigeration_capable:
            reasons.append("NOT_REFRIGERATED")
        if reasons:
            fail("TRUCK_MISSING_INACTIVE_OR_UNFIT", *reasons)

    return CheckResult("INVALID" if failures else "VALID", failures)


def normalize_order_reference(ref: str | None) -> str | None:
    """Order ids compare trimmed and case-insensitively (one definition for importer and checks)."""
    if ref is None:
        return None
    ref = ref.strip().upper()
    return ref or None


def e1_dedupe_key(shipment_id: str, failure_codes: list[str]) -> str:
    return f"E1:CHECK:{shipment_id}:{'+'.join(sorted(set(failure_codes)))}"


def e2_dedupe_key(shipment_id: str, failure_codes: list[str]) -> str:
    return f"E2:CHECK:{shipment_id}:{'+'.join(sorted(set(failure_codes)))}"


def gather_facts(conn: Connection, shipment_id: str) -> tuple[OrderFacts, dict[str, Any]]:
    row = conn.execute(
        text(
            """
            SELECT s.*, f.active_flag AS dest_active, (f.facility_id IS NOT NULL) AS dest_exists,
                   d.driver_status, (d.driver_id IS NOT NULL) AS driver_exists,
                   v.active_flag AS v_active, v.capacity_kg AS v_capacity,
                   v.refrigeration_capable AS v_reefer, (v.vehicle_id IS NOT NULL) AS v_exists,
                   (SELECT count(*) FROM shipments o
                     WHERE o.shipment_id <> s.shipment_id
                       AND upper(btrim(o.order_reference)) = upper(btrim(s.order_reference))) AS dup_count
            FROM shipments s
            LEFT JOIN facilities f ON f.facility_id = s.destination_facility_id
            LEFT JOIN drivers d ON d.driver_id = s.driver_id
            LEFT JOIN vehicles v ON v.vehicle_id = s.vehicle_id
            WHERE s.shipment_id = :s
            """
        ),
        {"s": shipment_id},
    ).mappings().first()
    if row is None:
        raise LookupError(f"unknown shipment {shipment_id!r}")
    facts = OrderFacts(
        order_reference=row["order_reference"],
        duplicate_order_reference=row["dup_count"] > 0,
        destination_exists=bool(row["dest_exists"]),
        destination_active=bool(row["dest_active"]),
        load_weight_kg=row["load_weight_kg"],
        required_dock_type=row["required_dock_type"],
        temperature_control_required=row["temperature_control_required"],
        expected_unload_min=row["expected_unload_min"],
        driver_id=row["driver_id"],
        driver_exists=bool(row["driver_exists"]),
        driver_status=row["driver_status"],
        vehicle_id=row["vehicle_id"],
        vehicle_exists=bool(row["v_exists"]),
        vehicle_active=bool(row["v_active"]),
        vehicle_capacity_kg=row["v_capacity"],
        vehicle_refrigeration_capable=bool(row["v_reefer"]),
    )
    return facts, dict(row)


@dataclass(frozen=True)
class CheckOutcome:
    shipment_id: str
    result: str
    failures: list[dict[str, Any]]
    priority_defaulted: bool
    changed: bool
    check_id: int | None
    escalation_id: str | None = None


def run_checks(conn: Connection, clock: Clock, shipment_id: str, *,
               priority_defaulted: bool | None = None) -> CheckOutcome:
    """Evaluate and persist. A new current row is written only when result, failures or the
    priority_defaulted flag change. priority_defaulted=None inherits the flag of the current row
    (False when the shipment has no check yet). The shipment row is locked first so concurrent
    changes to the same order cannot interleave."""
    with start_span("orders.run_checks", shipment_id=shipment_id):
        locked = conn.execute(text("SELECT current_status FROM shipments WHERE shipment_id = :s FOR UPDATE"),
                              {"s": shipment_id}).first()
        if locked is None:
            raise LookupError(f"unknown shipment {shipment_id!r}")
        terminal = locked.current_status in TERMINAL_STATUSES
        if terminal:  # nothing left to act on: close open check escalations (OPEN only, audited)
            resolve_check_escalations(conn, clock, shipment_id, reason="ORDER_TERMINAL")
        facts, ship = gather_facts(conn, shipment_id)
        current = conn.execute(
            text("SELECT id, result, failures, priority_defaulted FROM order_checks "
                 "WHERE shipment_id = :s AND is_current FOR UPDATE"),
            {"s": shipment_id},
        ).mappings().first()
        if priority_defaulted is None:
            priority_defaulted = bool(current["priority_defaulted"]) if current else False
        outcome = evaluate_order(facts)
        same_outcome = bool(current) and current["result"] == outcome.result and current["failures"] == outcome.failures
        if same_outcome and bool(current["priority_defaulted"]) == priority_defaulted:
            return CheckOutcome(shipment_id, outcome.result, outcome.failures, priority_defaulted,
                                False, current["id"])

        if current:
            conn.execute(text("UPDATE order_checks SET is_current = false WHERE id = :id"), {"id": current["id"]})
        check_id = conn.execute(
            text(
                """
                INSERT INTO order_checks (shipment_id, checked_at, result, priority_defaulted, failures, is_current)
                VALUES (:s, :now, :result, :pd, CAST(:failures AS jsonb), true) RETURNING id
                """
            ),
            {"s": shipment_id, "now": clock.now(), "result": outcome.result, "pd": priority_defaulted,
             "failures": json.dumps(outcome.failures)},
        ).scalar_one()
        summary = {"result": outcome.result, "failure_codes": outcome.codes, "priority_defaulted": priority_defaulted}
        write_audit(
            conn, clock, action="ORDER_CHECKED", entity_type="order_check", entity_id=str(check_id),
            shipment_id=shipment_id,
            before=({"result": current["result"], "priority_defaulted": current["priority_defaulted"]}
                    if current else None),
            after=summary,
        )
        write_outbox(conn, clock, event_type="ORDER_CHECKED", aggregate_type="shipment", aggregate_id=shipment_id,
                     shipment_id=shipment_id, payload=summary, dedupe_key=f"ORDER_CHECKED:{check_id}")
        if priority_defaulted and not (current and current["priority_defaulted"]):
            write_outbox(conn, clock, event_type="PRIORITY_DEFAULTED", aggregate_type="shipment",
                         aggregate_id=shipment_id, shipment_id=shipment_id,
                         payload={"priority_code": ship["priority_code"]},
                         dedupe_key=f"PRIORITY_DEFAULTED:{check_id}")

        escalation_id = None
        if not same_outcome:  # a flag-only change (priority arrived) never re-raises an escalation
            if outcome.result == "INVALID" and not terminal:
                escalation_id = _escalate(conn, clock, shipment_id, ship, outcome)
            if outcome.result == "VALID" or current is not None:
                resolve_check_escalations(conn, clock, shipment_id, keep=escalation_id,
                                          reason="ORDER_VALID" if outcome.result == "VALID" else None)
        return CheckOutcome(shipment_id, outcome.result, outcome.failures, priority_defaulted, True,
                            check_id, escalation_id)


def resolve_check_escalations(conn: Connection, clock: Clock, shipment_id: str, *, keep: str | None = None,
                              reason: str | None = None) -> list[str]:
    """Close earlier E1 / E2 *check* escalations (dedupe keys starting 'E1:CHECK:' / 'E2:CHECK:') that no
    longer describe the order: the order became VALID, its failure set changed (superseded by `keep`),
    or it reached a terminal status. Only OPEN, unassigned ones: anything IN_PROGRESS or owned by an
    assignee is left to ops. Each closure is audited, naming the superseding escalation when there is one."""
    rows = conn.execute(
        text("UPDATE escalations SET status = 'RESOLVED', resolved_at = :now, resolution = 'AUTO_RECHECK' "
             "WHERE shipment_id = :s AND status = 'OPEN' AND assigned_to IS NULL "
             "AND left(dedupe_key, 9) IN ('E1:CHECK:', 'E2:CHECK:') "
             "AND (CAST(:keep AS text) IS NULL OR escalation_id <> :keep) RETURNING escalation_id"),
        {"now": clock.now(), "s": shipment_id, "keep": keep},
    ).scalars().all()
    for escalation_id in rows:
        write_audit(conn, clock, action="ESCALATION_AUTO_RESOLVED", entity_type="escalation",
                    entity_id=escalation_id, shipment_id=shipment_id,
                    reason=f"SUPERSEDED_BY:{keep}" if keep else (reason or "AUTO_RECHECK"),
                    after={"superseded_by": keep, "reason": reason})
    return list(rows)


def _escalate(conn: Connection, clock: Clock, shipment_id: str, ship: dict, outcome: CheckResult) -> str:
    booked = conn.execute(
        text("SELECT appointment_id FROM appointments WHERE shipment_id = :s AND is_current "
             "AND appointment_status = ANY(:st) LIMIT 1"),
        {"s": shipment_id, "st": list(ACTIVE_APPOINTMENT_STATUSES)},
    ).scalar_one_or_none()
    codes = outcome.codes
    facts = {"failures": outcome.failures, "order_reference": ship["order_reference"],
             "driver_id": ship["driver_id"], "vehicle_id": ship["vehicle_id"]}
    if booked is not None and "TRUCK_MISSING_INACTIVE_OR_UNFIT" in codes:
        return raise_escalation(
            conn, clock, trigger_code="E2", trigger_detail="TRUCK_UNFIT_FOR_BOOKED_LOAD",
            shipment_id=shipment_id, driver_id=ship["driver_id"], dedupe_key=e2_dedupe_key(shipment_id, codes),
            handoff={"summary_code": "TRUCK_UNFIT_FOR_BOOKED_LOAD",
                     "facts": {**facts, "appointment_id": booked}, "options_tried": []},
        )
    return raise_escalation(
        conn, clock, trigger_code="E1", trigger_detail="ORDER_CHECK_FAILED", shipment_id=shipment_id,
        driver_id=ship["driver_id"], dedupe_key=e1_dedupe_key(shipment_id, codes),
        handoff={"summary_code": "ORDER_CHECK_FAILED", "facts": facts, "options_tried": []},
    )


def run_all_checks(engine, clock: Clock) -> dict[str, int]:
    """Run the checks for every shipment (seed). One transaction. Returns counts."""
    with engine.begin() as conn:
        ids = conn.execute(text("SELECT shipment_id FROM shipments ORDER BY shipment_id")).scalars().all()
        outcomes = [run_checks(conn, clock, sid) for sid in ids]
        valid = sum(o.result == "VALID" for o in outcomes)
        return {
            "shipments": len(ids), "VALID": valid, "INVALID": len(ids) - valid,
            "PRIORITY_DEFAULTED": sum(o.priority_defaulted for o in outcomes),
            "new_check_rows": sum(o.changed for o in outcomes),
        }
