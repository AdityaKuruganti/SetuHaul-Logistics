"""Order import from the planning feed and the carrier feed (read-only towards upstream).

Each order / assignment is applied in its own SAVEPOINT inside the caller's connection, so one bad
row never blocks the others. The caller owns the outer transaction and commits it. audit_log and
outbox rows are written in the same savepoint as the change they describe.

Rules worth knowing (see also dev-artifacts/briefs/B2-brief.md):
* A row with a missing order_reference, or one already owned by another shipment_id, writes no
  shipment; it goes to order_import_rejections and raises E1 (deduped per feed + shipment + reason).
* An unknown destination facility cannot be stored (FK), so it is rejected the same way
  (DESTINATION_UNKNOWN). An inactive destination is stored and fails the order check.
* Optional feed fields that are absent (None) mean "no information": the stored value is kept.
* Status only moves forward: PLANNED -> ASSIGNED (driver + truck present) -> (pickup service) IN_TRANSIT.
  Data and assignment edits are applied only while the shipment is PLANNED / ASSIGNED; a differing
  row for a later-stage shipment is rejected (SHIPMENT_NOT_EDITABLE), an identical row is a no-op.
* Priority: a value in the feed is stored and clears PRIORITY_DEFAULTED. If it is absent, a new
  shipment gets NORMAL + PRIORITY_DEFAULTED; an existing shipment keeps its last value and flag
  (only a shipment that never had a real value stays defaulted).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from pydantic import AwareDatetime, BaseModel
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError

from setuhaul.clock import Clock
from setuhaul.db import constraint_name, is_unique_violation, sqlstate
from setuhaul.escalations import raise_escalation
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.orders.checks import normalize_order_reference, resolve_check_escalations, run_checks
from setuhaul.seed.loader import _slug
from setuhaul.tracing import start_span

EDITABLE_STATUSES = ("PLANNED", "ASSIGNED")
TERMINAL_STATUSES = ("COMPLETED", "CANCELLED")
PLANNING = "PLANNING"
CARRIER = "CARRIER"


class PlanningOrder(BaseModel):
    shipment_id: str
    order_reference: str | None = None
    origin_name: str
    origin_city: str
    destination_facility_id: str
    customer_name: str
    product_category: str
    load_weight_kg: int | None = None
    pallet_count: int | None = None
    required_dock_type: str | None = None
    temperature_control_required: bool | None = None
    priority_code: str | None = None
    planned_departure_ts: AwareDatetime
    original_eta_ts: AwareDatetime
    expected_unload_min: int | None = None
    cancelled: bool = False


class CarrierAssignment(BaseModel):
    shipment_id: str
    carrier_id: str
    driver_id: str
    vehicle_id: str
    departed_at: AwareDatetime | None = None
    reported_order_reference: str | None = None


class CarrierDriver(BaseModel):
    driver_id: str
    carrier_id: str
    driver_name: str
    phone: str
    licence_number: str
    home_base_city: str | None = None
    driver_status: str = "ACTIVE"


class CarrierVehicle(BaseModel):
    vehicle_id: str
    carrier_id: str
    vehicle_type_code: str
    registration_number: str
    capacity_kg: int
    refrigeration_capable: bool = False
    active_flag: bool = True


@dataclass
class ImportSummary:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    cancelled: int = 0
    rejected: int = 0
    pickups: int = 0
    rechecked: int = 0
    shipment_ids: list[str] = field(default_factory=list)


# Planning-owned columns on shipments (feed field -> column of the same name).
PLANNING_FIELDS = (
    "order_reference", "origin_name", "origin_city", "destination_facility_id", "customer_name",
    "product_category", "load_weight_kg", "pallet_count", "required_dock_type",
    "temperature_control_required", "priority_code", "planned_departure_ts", "original_eta_ts",
    "expected_unload_min",
)


class _Rejected(Exception):
    def __init__(self, reason: str, detail: dict[str, Any] | None = None):
        self.reason = reason
        self.detail = detail or {}


def _row_payload(model: BaseModel, **extra: Any) -> dict[str, Any]:
    return {"row": json.loads(model.model_dump_json()), **extra}


def _reject(conn: Connection, clock: Clock, *, feed: str, shipment_id: str | None,
            order_reference: str | None, reason: str, payload: dict[str, Any],
            subject: str | None = None) -> None:
    """Record the rejection once per identical payload and raise E1 (deduped)."""
    payload_json = json.dumps(payload, sort_keys=True)
    exists = conn.execute(
        text("SELECT 1 FROM order_import_rejections WHERE feed = :f AND shipment_id IS NOT DISTINCT FROM :s "
             "AND reason = :r AND payload = CAST(:p AS jsonb) LIMIT 1"),
        {"f": feed, "s": shipment_id, "r": reason, "p": payload_json},
    ).first()
    if exists is None:
        conn.execute(
            text("INSERT INTO order_import_rejections (received_at, feed, shipment_id, order_reference, reason, payload) "
                 "VALUES (:now, :f, :s, :o, :r, CAST(:p AS jsonb))"),
            {"now": clock.now(), "f": feed, "s": shipment_id, "o": order_reference, "r": reason, "p": payload_json},
        )
        write_audit(conn, clock, action="ORDER_IMPORT_REJECTED", entity_type="order_import", entity_id=feed,
                    shipment_id=shipment_id, reason=reason, actor_ref=f"{feed.lower()}-import")
    raise_escalation(
        conn, clock, trigger_code="E1", trigger_detail=f"ORDER_IMPORT_REJECTED:{reason}", shipment_id=shipment_id,
        dedupe_key=f"E1:IMPORT:{feed}:{shipment_id or subject}:{reason}",
        handoff={"summary_code": reason,
                 "facts": {"feed": feed, "shipment_id": shipment_id, "order_reference": order_reference,
                           "subject": subject},
                 "options_tried": []},
    )


def _upsert_customer(conn: Connection, clock: Clock, name: str) -> None:
    conn.execute(
        text("INSERT INTO customer_accounts (customer_account_id, customer_name, created_at) "
             "VALUES (:id, :name, :now) ON CONFLICT (customer_name) DO NOTHING"),
        {"id": f"CUST-{_slug(name)}", "name": name, "now": clock.now()},
    )


def _shipment(conn: Connection, shipment_id: str, lock: bool = False) -> dict[str, Any] | None:
    row = conn.execute(
        text(f"SELECT * FROM shipments WHERE shipment_id = :s{' FOR UPDATE' if lock else ''}"),
        {"s": shipment_id},
    ).mappings().first()
    return dict(row) if row else None


ORDER_REF_UNIQUE_NAMES = ("ux_shipments_order_reference_norm", "shipments_order_reference_key")


def _db_reject_reason(exc: DBAPIError) -> _Rejected:
    """Map a constraint error to a rejection. Only a clash on the order reference is a duplicate order id.
    A unique violation on shipments_pkey is a bug (rows are serialised per shipment), never a bad value."""
    if any(is_unique_violation(exc, name) for name in ORDER_REF_UNIQUE_NAMES):
        return _Rejected("ORDER_ID_DUPLICATE", {"constraint": constraint_name(exc)})
    if is_unique_violation(exc, "shipments_pkey"):
        raise exc
    return _Rejected("FIELD_VALUE_REJECTED", {"sqlstate": sqlstate(exc), "constraint": constraint_name(exc)})


def _lock_shipment_key(conn: Connection, shipment_id: str) -> None:
    """Serialise concurrent imports of the same shipment (held until the outer transaction ends)."""
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:s))"), {"s": f"shipment:{shipment_id}"})


def import_planning(conn: Connection, clock: Clock, orders: Iterable[PlanningOrder]) -> ImportSummary:
    summary = ImportSummary()
    for order in orders:
        with start_span("orders.import_planning", shipment_id=order.shipment_id):
            try:
                with conn.begin_nested():
                    _apply_order(conn, clock, order, summary)
            except _Rejected as rej:
                summary.rejected += 1
                _reject_in_savepoint(conn, clock, PLANNING, order.shipment_id, order.order_reference,
                                     rej.reason, _row_payload(order, **rej.detail))
            except DBAPIError as exc:
                if (sqlstate(exc) or "")[:2] != "23":
                    raise
                rej = _db_reject_reason(exc)
                summary.rejected += 1
                _reject_in_savepoint(conn, clock, PLANNING, order.shipment_id, order.order_reference,
                                     rej.reason, _row_payload(order, **rej.detail))
    return summary


def _reject_in_savepoint(conn: Connection, clock: Clock, feed: str, shipment_id: str | None,
                         order_reference: str | None, reason: str, payload: dict[str, Any],
                         subject: str | None = None) -> None:
    with conn.begin_nested():
        _reject(conn, clock, feed=feed, shipment_id=shipment_id, order_reference=order_reference,
                reason=reason, payload=payload, subject=subject)


def _apply_order(conn: Connection, clock: Clock, order: PlanningOrder, summary: ImportSummary) -> None:
    _lock_shipment_key(conn, order.shipment_id)
    norm_ref = normalize_order_reference(order.order_reference)
    if norm_ref is None:
        raise _Rejected("ORDER_ID_MISSING")
    clash = conn.execute(
        text("SELECT shipment_id FROM shipments WHERE upper(btrim(order_reference)) = :r AND shipment_id <> :s LIMIT 1"),
        {"r": norm_ref, "s": order.shipment_id},
    ).scalar_one_or_none()
    if clash is not None:
        raise _Rejected("ORDER_ID_DUPLICATE", {"owned_by": clash})
    exists = conn.execute(
        text("SELECT 1 FROM facilities WHERE facility_id = :f"), {"f": order.destination_facility_id}
    ).first()
    if exists is None:
        raise _Rejected("DESTINATION_UNKNOWN")

    now = clock.now()
    feed_values = {name: getattr(order, name) for name in PLANNING_FIELDS}
    feed_values["order_reference"] = order.order_reference.strip()
    sid = order.shipment_id
    current = _shipment(conn, sid, lock=True)
    summary.shipment_ids.append(sid)

    if current is None:
        values = dict(feed_values)
        defaulted = order.priority_code is None
        values["priority_code"] = order.priority_code or "NORMAL"
        status = "CANCELLED" if order.cancelled else "PLANNED"
        _upsert_customer(conn, clock, order.customer_name)
        # An explicit planning import of a deleted id is a deliberate re-create: the tombstone goes.
        conn.execute(text("DELETE FROM deleted_shipments WHERE shipment_id = :s"), {"s": sid})
        cols = list(values) + ["current_status", "created_at", "updated_at", "shipment_id"]
        conn.execute(
            text(f"INSERT INTO shipments ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})"),
            {**values, "current_status": status, "created_at": now, "updated_at": now, "shipment_id": sid},
        )
        write_audit(conn, clock, action="ORDER_CREATED", entity_type="shipment", entity_id=sid, shipment_id=sid,
                    actor_ref="planning-import", after={"current_status": status, "priority_defaulted": defaulted})
        write_outbox(conn, clock, event_type="ORDER_CREATED", aggregate_type="shipment", aggregate_id=sid,
                     shipment_id=sid, payload={"current_status": status}, dedupe_key=f"ORDER_CREATED:{sid}")
        summary.created += 1
        if order.cancelled:
            _record_cancel(conn, clock, sid, "PLANNED", summary)
        run_checks(conn, clock, sid, priority_defaulted=defaulted)
        return

    # Existing shipment. Absent optional values keep the stored value.
    changes = {k: v for k, v in feed_values.items() if v is not None and current[k] != v}
    if "order_reference" in changes and normalize_order_reference(current["order_reference"]) == norm_ref:
        del changes["order_reference"]  # case / whitespace only: not an update, keep the stored value
    cancel_now = order.cancelled and current["current_status"] != "CANCELLED"
    status = current["current_status"]
    # Planning owns priority: a real value is accepted in any non-terminal status. Everything else is
    # locked once the shipment is past ASSIGNED.
    locked_out = {k: v for k, v in changes.items() if k != "priority_code"}
    if status not in EDITABLE_STATUSES:
        if status in TERMINAL_STATUSES:
            locked_out = dict(changes)
        for k in locked_out:
            changes.pop(k, None)
    blocked = (bool(locked_out) or cancel_now) and status not in EDITABLE_STATUSES
    if blocked:
        cancel_now = False

    if changes:
        _upsert_customer(conn, clock, order.customer_name)
        sets = ", ".join(f"{k} = :{k}" for k in changes)
        conn.execute(text(f"UPDATE shipments SET {sets}, updated_at = :now WHERE shipment_id = :s"),
                     {**changes, "now": now, "s": sid})
        write_audit(conn, clock, action="ORDER_UPDATED", entity_type="shipment", entity_id=sid, shipment_id=sid,
                    actor_ref="planning-import",
                    before={k: current[k] for k in changes}, after=changes)
        write_outbox(conn, clock, event_type="ORDER_UPDATED", aggregate_type="shipment", aggregate_id=sid,
                     shipment_id=sid, payload={"fields": sorted(changes)})
        summary.updated += 1
    if blocked:
        _reject(conn, clock, feed=PLANNING, shipment_id=sid, order_reference=order.order_reference,
                reason="SHIPMENT_NOT_EDITABLE",
                payload=_row_payload(order, current_status=status, fields=sorted(locked_out), cancel=order.cancelled))
        summary.rejected += 1
    if cancel_now:
        conn.execute(text("UPDATE shipments SET current_status = 'CANCELLED', updated_at = :now WHERE shipment_id = :s"),
                     {"now": now, "s": sid})
        _record_cancel(conn, clock, sid, current["current_status"], summary)
        resolve_check_escalations(conn, clock, sid, reason="ORDER_CANCELLED")
    if not changes and not cancel_now and not blocked:
        summary.unchanged += 1

    # priority: real value clears the flag; absent -> inherit the stored flag.
    run_checks(conn, clock, sid, priority_defaulted=False if order.priority_code is not None else None)


def _record_cancel(conn: Connection, clock: Clock, sid: str, previous_status: str, summary: ImportSummary) -> None:
    write_audit(conn, clock, action="ORDER_CANCELLED", entity_type="shipment", entity_id=sid, shipment_id=sid,
                actor_ref="planning-import", before={"current_status": previous_status},
                after={"current_status": "CANCELLED"})
    write_outbox(conn, clock, event_type="ORDER_CANCELLED", aggregate_type="shipment", aggregate_id=sid,
                 shipment_id=sid, payload={"previous_status": previous_status}, dedupe_key=f"ORDER_CANCELLED:{sid}")
    summary.cancelled += 1


# ---------------------------------------------------------------- carrier feed

def import_carrier(conn: Connection, clock: Clock, assignments: Iterable[CarrierAssignment], *,
                   drivers: Iterable[CarrierDriver] = (), vehicles: Iterable[CarrierVehicle] = ()) -> ImportSummary:
    """Upsert drivers / vehicles (optional sections), then apply assignments and departures."""
    summary = ImportSummary()
    changed_drivers: set[str] = set()
    changed_vehicles: set[str] = set()
    for drv in drivers:
        _guarded(conn, clock, summary, drv.driver_id, None, _row_payload(drv),
                 lambda d=drv: _upsert_driver(conn, d, changed_drivers))
    for veh in vehicles:
        _guarded(conn, clock, summary, veh.vehicle_id, None, _row_payload(veh),
                 lambda v=veh: _upsert_vehicle(conn, v, changed_vehicles))
    for asg in assignments:
        with start_span("orders.import_carrier", shipment_id=asg.shipment_id):
            _guarded(conn, clock, summary, asg.shipment_id, None, _row_payload(asg),
                     lambda a=asg: _apply_assignment(conn, clock, a, summary), shipment_id=asg.shipment_id)
    if changed_drivers or changed_vehicles:
        _recheck_for_changed(conn, clock, changed_drivers, changed_vehicles, summary)
    return summary


def _guarded(conn, clock, summary, key, order_reference, payload, fn, shipment_id: str | None = None) -> None:
    try:
        with conn.begin_nested():
            fn()
    except _Rejected as rej:
        summary.rejected += 1
        _reject_in_savepoint(conn, clock, CARRIER, shipment_id, order_reference, rej.reason,
                             {**payload, **rej.detail}, subject=key)
    except DBAPIError as exc:
        if (sqlstate(exc) or "")[:2] != "23":
            raise
        rej = _db_reject_reason(exc)
        summary.rejected += 1
        _reject_in_savepoint(conn, clock, CARRIER, shipment_id, order_reference, rej.reason,
                             {**payload, **rej.detail, "key": key}, subject=key)


def _upsert_driver(conn: Connection, d: CarrierDriver, changed: set[str]) -> None:
    row = conn.execute(
        text(
            """
            INSERT INTO drivers (driver_id, carrier_id, driver_name, phone, licence_number, home_base_city, driver_status)
            VALUES (:driver_id, :carrier_id, :driver_name, :phone, :licence_number, :home_base_city, :driver_status)
            ON CONFLICT (driver_id) DO UPDATE SET carrier_id = EXCLUDED.carrier_id,
                driver_name = EXCLUDED.driver_name, phone = EXCLUDED.phone,
                licence_number = EXCLUDED.licence_number, home_base_city = EXCLUDED.home_base_city,
                driver_status = EXCLUDED.driver_status
            WHERE (drivers.carrier_id, drivers.driver_name, drivers.phone, drivers.licence_number,
                   drivers.home_base_city, drivers.driver_status)
                  IS DISTINCT FROM (EXCLUDED.carrier_id, EXCLUDED.driver_name, EXCLUDED.phone,
                                    EXCLUDED.licence_number, EXCLUDED.home_base_city, EXCLUDED.driver_status)
            RETURNING driver_id
            """
        ),
        d.model_dump(),
    ).first()
    if row is not None:
        changed.add(d.driver_id)


def _upsert_vehicle(conn: Connection, v: CarrierVehicle, changed: set[str]) -> None:
    row = conn.execute(
        text(
            """
            INSERT INTO vehicles (vehicle_id, carrier_id, vehicle_type_code, registration_number, capacity_kg,
                                  refrigeration_capable, active_flag)
            VALUES (:vehicle_id, :carrier_id, :vehicle_type_code, :registration_number, :capacity_kg,
                    :refrigeration_capable, :active_flag)
            ON CONFLICT (vehicle_id) DO UPDATE SET carrier_id = EXCLUDED.carrier_id,
                vehicle_type_code = EXCLUDED.vehicle_type_code, registration_number = EXCLUDED.registration_number,
                capacity_kg = EXCLUDED.capacity_kg, refrigeration_capable = EXCLUDED.refrigeration_capable,
                active_flag = EXCLUDED.active_flag
            WHERE (vehicles.carrier_id, vehicles.vehicle_type_code, vehicles.registration_number,
                   vehicles.capacity_kg, vehicles.refrigeration_capable, vehicles.active_flag)
                  IS DISTINCT FROM (EXCLUDED.carrier_id, EXCLUDED.vehicle_type_code, EXCLUDED.registration_number,
                                    EXCLUDED.capacity_kg, EXCLUDED.refrigeration_capable, EXCLUDED.active_flag)
            RETURNING vehicle_id
            """
        ),
        v.model_dump(),
    ).first()
    if row is not None:
        changed.add(v.vehicle_id)


def _apply_assignment(conn: Connection, clock: Clock, a: CarrierAssignment, summary: ImportSummary) -> None:
    from setuhaul.pickups.service import record_pickup

    sid = a.shipment_id
    _lock_shipment_key(conn, sid)
    current = _shipment(conn, sid, lock=True)
    if current is None:
        raise _Rejected("SHIPMENT_UNKNOWN")
    for table, col, value in (("carriers", "carrier_id", a.carrier_id), ("drivers", "driver_id", a.driver_id),
                              ("vehicles", "vehicle_id", a.vehicle_id)):
        if conn.execute(text(f"SELECT 1 FROM {table} WHERE {col} = :v"), {"v": value}).first() is None:
            raise _Rejected("ASSIGNMENT_REFERENCE_UNKNOWN", {"missing": col})
    summary.shipment_ids.append(sid)

    new = {"carrier_id": a.carrier_id, "driver_id": a.driver_id, "vehicle_id": a.vehicle_id}
    changes = {k: v for k, v in new.items() if current[k] != v}
    if changes and current["current_status"] not in EDITABLE_STATUSES:
        raise _Rejected("SHIPMENT_NOT_EDITABLE", {"current_status": current["current_status"]})
    now = clock.now()
    if changes:
        status = "ASSIGNED" if current["current_status"] == "PLANNED" else current["current_status"]
        conn.execute(
            text("UPDATE shipments SET carrier_id = :carrier_id, driver_id = :driver_id, vehicle_id = :vehicle_id, "
                 "current_status = :status, updated_at = :now WHERE shipment_id = :s"),
            {**new, "status": status, "now": now, "s": sid},
        )
        write_audit(conn, clock, action="ORDER_UPDATED", entity_type="shipment", entity_id=sid, shipment_id=sid,
                    actor_ref="carrier-import",
                    before={**{k: current[k] for k in changes}, "current_status": current["current_status"]},
                    after={**changes, "current_status": status})
        write_outbox(conn, clock, event_type="ORDER_UPDATED", aggregate_type="shipment", aggregate_id=sid,
                     shipment_id=sid, payload={"fields": sorted(changes), "current_status": status})
        summary.updated += 1
    else:
        summary.unchanged += 1
    run_checks(conn, clock, sid)
    if a.departed_at is not None:
        result = record_pickup(
            conn, clock, shipment_id=sid, source="CARRIER_FEED", departure_ts=a.departed_at,
            reported_order_reference=a.reported_order_reference, recorded_by="carrier-feed",
            idempotency_key=f"carrier-feed:{sid}:{a.departed_at.astimezone(timezone.utc).isoformat()}",
        )
        if not result.replayed:
            summary.pickups += 1


def _recheck_for_changed(conn: Connection, clock: Clock, drivers: set[str], vehicles: set[str],
                         summary: ImportSummary) -> None:
    """A driver or truck record changed: re-run the checks of every open order that uses it."""
    ids = conn.execute(
        text("SELECT shipment_id FROM shipments WHERE current_status NOT IN ('COMPLETED','CANCELLED') "
             "AND (driver_id = ANY(:d) OR vehicle_id = ANY(:v)) ORDER BY shipment_id FOR UPDATE"),
        {"d": list(drivers), "v": list(vehicles)},
    ).scalars().all()
    for sid in ids:
        with start_span("orders.recheck", shipment_id=sid):
            with conn.begin_nested():
                run_checks(conn, clock, sid)
        summary.rechecked += 1


def load_feed_file(path) -> dict[str, Any]:
    """Read a JSON feed file ({'orders': [...]} or {'assignments': [...], 'drivers': [...], ...})."""
    from pathlib import Path

    return json.loads(Path(path).read_text(encoding="utf-8"))


def parse_planning(data: dict[str, Any]) -> list[PlanningOrder]:
    return [PlanningOrder(**row) for row in data.get("orders", [])]


def parse_carrier(data: dict[str, Any]) -> tuple[list[CarrierAssignment], list[CarrierDriver], list[CarrierVehicle]]:
    return (
        [CarrierAssignment(**r) for r in data.get("assignments", [])],
        [CarrierDriver(**r) for r in data.get("drivers", [])],
        [CarrierVehicle(**r) for r in data.get("vehicles", [])],
    )


__all__ = [
    "PlanningOrder", "CarrierAssignment", "CarrierDriver", "CarrierVehicle", "ImportSummary",
    "import_planning", "import_carrier", "load_feed_file", "parse_planning", "parse_carrier",
]
