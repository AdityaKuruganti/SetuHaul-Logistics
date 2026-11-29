"""Frozen fact records plus READ-ONLY loaders. Nothing here writes to the database.

Shipment fields that migration 0003 made nullable (driver, vehicle, load details) are Optional so a
planning order that is not yet dispatched can be evaluated (the engine returns a hard reason).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Sequence

import logging

from sqlalchemy import Connection, text

log = logging.getLogger(__name__)

KNOWN_RULE_TYPES = frozenset({
    "CHECKIN_EARLY_LIMIT_MIN", "NO_SHOW_GRACE_MIN", "REEFER_DOCK_REQUIRED",
    "HEAVY_DOCK_REQUIRED_KG", "LAST_NEW_START_TIME",
})


class ShipmentNotFound(LookupError):
    pass


class FacilityNotFound(LookupError):
    pass


@dataclass(frozen=True)
class ShipmentFacts:
    shipment_id: str
    destination_facility_id: str
    carrier_id: str | None
    driver_id: str | None
    vehicle_id: str | None
    load_weight_kg: int | None
    required_dock_type: str | None
    temperature_control_required: bool | None
    expected_unload_min: int | None
    priority_code: str
    planned_departure_ts: datetime | None
    actual_departure_ts: datetime | None
    original_eta_ts: datetime | None
    latest_eta_ts: datetime | None
    current_status: str


@dataclass(frozen=True)
class VehicleFacts:
    vehicle_id: str
    capacity_kg: int
    refrigeration_capable: bool
    active_flag: bool


@dataclass(frozen=True)
class DockFacts:
    dock_id: str
    facility_id: str
    dock_code: str
    dock_type: str
    supports_refrigerated: bool
    max_vehicle_weight_kg: int
    dock_status: str


@dataclass(frozen=True)
class SlotFacts:
    slot_id: str
    facility_id: str
    dock_id: str
    slot_start_ts: datetime
    slot_end_ts: datetime
    slot_status: str


@dataclass(frozen=True)
class FacilityFacts:
    facility_id: str
    timezone: str
    open_time: time
    close_time: time
    active_flag: bool = True


@dataclass(frozen=True)
class RuleFacts:
    rule_id: str
    facility_id: str
    rule_type: str
    rule_value: str
    effective_from: date | None
    effective_to: date | None
    active_flag: bool


@dataclass(frozen=True)
class DockEventFacts:
    dock_event_id: str
    dock_id: str
    event_type: str
    event_start_ts: datetime
    event_end_ts: datetime | None
    created_at: datetime | None = None


@dataclass(frozen=True)
class EtaUpdateFacts:
    eta_update_id: str
    shipment_id: str
    source_type: str
    declared_eta_ts: datetime
    confidence_code: str
    created_at: datetime


@dataclass(frozen=True)
class FactsBundle:
    """Everything check_slot needs for one shipment at one facility (docks keyed by dock_id)."""
    shipment: ShipmentFacts
    vehicle: VehicleFacts | None
    facility: FacilityFacts
    rules: tuple[RuleFacts, ...]
    docks: dict[str, DockFacts]
    dock_events: tuple[DockEventFacts, ...]
    eta_updates: tuple[EtaUpdateFacts, ...]


_SHIPMENT_SQL = """
SELECT shipment_id, destination_facility_id, carrier_id, driver_id, vehicle_id, load_weight_kg,
       required_dock_type, temperature_control_required, expected_unload_min, priority_code,
       planned_departure_ts, actual_departure_ts, original_eta_ts, latest_eta_ts, current_status
FROM shipments WHERE shipment_id = :sid"""


def load_shipment(conn: Connection, shipment_id: str) -> ShipmentFacts | None:
    row = conn.execute(text(_SHIPMENT_SQL), {"sid": shipment_id}).mappings().first()
    return ShipmentFacts(**row) if row else None


def load_vehicle(conn: Connection, vehicle_id: str | None) -> VehicleFacts | None:
    if vehicle_id is None:
        return None
    row = conn.execute(
        text("SELECT vehicle_id, capacity_kg, refrigeration_capable, active_flag FROM vehicles WHERE vehicle_id = :v"),
        {"v": vehicle_id},
    ).mappings().first()
    return VehicleFacts(**row) if row else None


def load_facility(conn: Connection, facility_id: str) -> FacilityFacts | None:
    row = conn.execute(
        text("SELECT facility_id, timezone, open_time, close_time, active_flag FROM facilities WHERE facility_id = :f"),
        {"f": facility_id},
    ).mappings().first()
    return FacilityFacts(**row) if row else None


def load_rules(conn: Connection, facility_id: str) -> tuple[RuleFacts, ...]:
    rows = conn.execute(
        text("""SELECT rule_id, facility_id, rule_type, rule_value, effective_from, effective_to, active_flag
                FROM facility_rules WHERE facility_id = :f ORDER BY rule_id"""),
        {"f": facility_id},
    ).mappings().all()
    out = tuple(RuleFacts(**r) for r in rows)
    for r in out:
        if r.rule_type not in KNOWN_RULE_TYPES:
            log.warning("ignoring unknown facility rule type %s (%s)", r.rule_type, r.rule_id)
    return out


def load_docks(conn: Connection, facility_id: str) -> dict[str, DockFacts]:
    rows = conn.execute(
        text("""SELECT dock_id, facility_id, dock_code, dock_type, supports_refrigerated,
                       max_vehicle_weight_kg, dock_status
                FROM docks WHERE facility_id = :f ORDER BY dock_code"""),
        {"f": facility_id},
    ).mappings().all()
    return {r["dock_id"]: DockFacts(**r) for r in rows}


def load_dock_events(
    conn: Connection, facility_id: str, since: datetime | None = None, until: datetime | None = None,
    dock_id: str | None = None,
) -> tuple[DockEventFacts, ...]:
    """Dock events of a facility (optionally one dock). With since/until, only events overlapping
    [since, until): open-ended events (event_end_ts NULL, incl. REOPENED markers) are always kept
    when they start before `until`."""
    rows = conn.execute(
        text("""SELECT e.dock_event_id, e.dock_id, e.event_type, e.event_start_ts, e.event_end_ts, e.created_at
                FROM dock_status_events e JOIN docks d ON d.dock_id = e.dock_id
                WHERE d.facility_id = :f
                  AND (CAST(:dock AS text) IS NULL OR e.dock_id = :dock)
                  AND (CAST(:until AS timestamptz) IS NULL OR e.event_start_ts < :until)
                  AND (CAST(:since AS timestamptz) IS NULL OR e.event_end_ts IS NULL OR e.event_end_ts > :since)
                ORDER BY e.event_start_ts, e.dock_event_id"""),
        {"f": facility_id, "dock": dock_id, "since": since, "until": until},
    ).mappings().all()
    return tuple(DockEventFacts(**r) for r in rows)


def load_eta_updates(conn: Connection, shipment_id: str) -> tuple[EtaUpdateFacts, ...]:
    rows = conn.execute(
        text("""SELECT eta_update_id, shipment_id, source_type, declared_eta_ts, confidence_code, created_at
                FROM eta_updates WHERE shipment_id = :s ORDER BY created_at, eta_update_id"""),
        {"s": shipment_id},
    ).mappings().all()
    return tuple(EtaUpdateFacts(**r) for r in rows)


def load_slots(conn: Connection, facility_id: str, start: datetime, end: datetime) -> tuple[SlotFacts, ...]:
    """All slots of a facility starting in [start, end), regardless of status or bookings.
    Availability is NOT decided here (never v_slot_availability); B4 adds capacity_claims."""
    rows = conn.execute(
        text("""SELECT slot_id, facility_id, dock_id, slot_start_ts, slot_end_ts, slot_status
                FROM appointment_slots
                WHERE facility_id = :f AND slot_start_ts >= :s AND slot_start_ts < :e
                ORDER BY slot_start_ts, dock_id, slot_id"""),
        {"f": facility_id, "s": start, "e": end},
    ).mappings().all()
    return tuple(SlotFacts(**r) for r in rows)


def load_dock(conn: Connection, dock_id: str) -> DockFacts | None:
    row = conn.execute(
        text("""SELECT dock_id, facility_id, dock_code, dock_type, supports_refrigerated,
                       max_vehicle_weight_kg, dock_status FROM docks WHERE dock_id = :d"""),
        {"d": dock_id},
    ).mappings().first()
    return DockFacts(**row) if row else None


def load_slot(conn: Connection, slot_id: str) -> SlotFacts | None:
    row = conn.execute(
        text("""SELECT slot_id, facility_id, dock_id, slot_start_ts, slot_end_ts, slot_status
                FROM appointment_slots WHERE slot_id = :s"""),
        {"s": slot_id},
    ).mappings().first()
    return SlotFacts(**row) if row else None


@dataclass(frozen=True)
class FacilityContext:
    facility: FacilityFacts
    rules: tuple[RuleFacts, ...]
    docks: dict[str, DockFacts]
    dock_events: tuple[DockEventFacts, ...]


def load_facility_facts(conn: Connection, facility_id: str) -> FacilityContext:
    """Facility + rules + docks + dock events (e.g. the target of a reroute). Raises FacilityNotFound."""
    facility = load_facility(conn, facility_id)
    if facility is None:
        raise FacilityNotFound(facility_id)
    return FacilityContext(
        facility=facility,
        rules=load_rules(conn, facility_id),
        docks=load_docks(conn, facility_id),
        dock_events=load_dock_events(conn, facility_id),
    )


def load_facts(conn: Connection, shipment_id: str) -> FactsBundle:
    """Read-only. Raises ShipmentNotFound / FacilityNotFound (distinct causes)."""
    shipment = load_shipment(conn, shipment_id)
    if shipment is None:
        raise ShipmentNotFound(shipment_id)
    ctx = load_facility_facts(conn, shipment.destination_facility_id)
    return FactsBundle(
        shipment=shipment,
        vehicle=load_vehicle(conn, shipment.vehicle_id),
        facility=ctx.facility,
        rules=ctx.rules,
        docks=ctx.docks,
        dock_events=ctx.dock_events,
        eta_updates=load_eta_updates(conn, shipment_id),
    )


def sorted_by(slots: Sequence[SlotFacts]) -> list[SlotFacts]:
    return sorted(slots, key=lambda s: (s.slot_start_ts, s.dock_id, s.slot_id))
