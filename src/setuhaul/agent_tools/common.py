"""Shared helpers of the agent tools: option ids, idempotency keys, ownership, driver-safe views.

Everything here is plain code (no LLM). Reads use short read-only connections; writes go through the B2 / B4 / B5
services, which own their transactions and locks.
"""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from opentelemetry import trace
from pydantic import BaseModel
from sqlalchemy import Connection, text

from setuhaul.agent_tools.context import ToolContext
from setuhaul.agent_tools.schemas import BookingView, EtaView, OptionOut
from setuhaul.capacity.results import WindowOption
from setuhaul.config import Settings

NOT_YOUR_SHIPMENT = "NOT_YOUR_SHIPMENT"
NEEDS_SHIPMENT_CHOICE = "NEEDS_SHIPMENT_CHOICE"
SHIPMENT_MISMATCH = "SHIPMENT_MISMATCH"  # the LLM named a load other than the one the thread is bound to
NO_OPEN_SHIPMENT = "NO_OPEN_SHIPMENT"
CLOSED_STATUSES = ("COMPLETED", "CANCELLED")
ACTIVE_CLAIMS = ("HELD", "REQUESTED", "CONFIRMED", "IN_PROGRESS")
DOCK_VISIBLE = ("CONFIRMED", "IN_PROGRESS", "COMPLETED")  # the dock is told to a driver only once ops confirmed


# ------------------------------------------------------------------------------------------ ids and keys
def encode_option_id(facility_id: str, window_start: datetime, dock_id: str | None = None) -> str:
    """Opaque option id: facility + run start (UTC) + dock (optional: an id without a dock lets the hold pick the first
    free dock). Not a secret; the tool re-validates it against the driver's load."""
    parts = [facility_id, window_start.astimezone(timezone.utc).isoformat()]
    if dock_id:
        parts.append(dock_id)
    blob = json.dumps(parts, separators=(",", ":"))
    return "OPT-" + base64.urlsafe_b64encode(blob.encode()).decode().rstrip("=")


def decode_option_id(option_id: str) -> tuple[str, datetime, str | None] | None:
    """(facility_id, start, dock_id or None for an old 2-part id), or None when malformed."""
    try:
        raw = option_id[4:] if option_id.startswith("OPT-") else None
        if raw is None:
            return None
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode())
        if not isinstance(data, list) or len(data) not in (2, 3):
            return None
        facility_id, ts = data[0], data[1]
        dock_id = data[2] if len(data) == 3 else None
        start = datetime.fromisoformat(ts)
        if not isinstance(facility_id, str) or start.tzinfo is None or not (dock_id is None or isinstance(dock_id, str)):
            return None
        return facility_id, start, dock_id
    except Exception:  # any malformed id is simply "not an option"
        return None


def canonical_args(args: BaseModel | dict[str, Any]) -> str:
    data = args.model_dump(mode="json") if isinstance(args, BaseModel) else args
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def idempotency_key(ctx: ToolContext, tool: str, args: BaseModel | dict[str, Any]) -> str:
    digest = hashlib.sha256(canonical_args(args).encode()).hexdigest()[:16]
    return f"chat:{ctx.message_id}:{tool}:{digest}"


# ------------------------------------------------------------------------------------------ time
def local(dt: datetime | None, tz: ZoneInfo) -> datetime | None:
    return None if dt is None else dt.astimezone(tz)


# ------------------------------------------------------------------------------------------ shipments
@dataclass(frozen=True)
class Shipment:
    shipment_id: str
    order_reference: str | None
    driver_id: str | None
    status: str
    facility_id: str
    facility_name: str | None
    tz: ZoneInfo
    updated_at: datetime
    original_eta_ts: datetime | None


@dataclass(frozen=True)
class Resolved:
    shipment: Shipment | None = None
    outcome: str | None = None  # a failure outcome when shipment is None
    reasons: tuple[str, ...] = ()


_SHIP_SQL = """
SELECT s.shipment_id, s.order_reference, s.driver_id, s.current_status, s.destination_facility_id, s.updated_at,
       s.original_eta_ts, f.facility_name, COALESCE(f.timezone, 'Asia/Kolkata') AS tzname
FROM shipments s LEFT JOIN facilities f ON f.facility_id = s.destination_facility_id
WHERE """


def _ship(row) -> Shipment:
    return Shipment(row["shipment_id"], row["order_reference"], row["driver_id"], row["current_status"],
                    row["destination_facility_id"], row["facility_name"], ZoneInfo(row["tzname"]),
                    row["updated_at"], row["original_eta_ts"])


def load_shipment(conn: Connection, shipment_id: str) -> Shipment | None:
    row = conn.execute(text(_SHIP_SQL + "s.shipment_id = :s"), {"s": shipment_id}).mappings().first()
    return _ship(row) if row else None


def open_shipments(conn: Connection, driver_id: str) -> list[Shipment]:
    rows = conn.execute(
        text(_SHIP_SQL + "s.driver_id = :d AND s.current_status NOT IN ('COMPLETED','CANCELLED') "
                         "ORDER BY s.shipment_id"), {"d": driver_id}).mappings().all()
    return [_ship(r) for r in rows]


def _tag_span(shipment_id: str) -> None:
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attribute("shipment_id", shipment_id)


def resolve_shipment(conn: Connection, ctx: ToolContext, shipment_id: str | None) -> Resolved:
    """The ownership gate. Order: the shipment the LLM named, else the one the thread is bound to, else the driver's
    only open load. A shipment of another driver (or an unknown one) is NOT_YOUR_SHIPMENT: nothing leaks."""
    if ctx.shipment_id and shipment_id and shipment_id != ctx.shipment_id:
        return Resolved(outcome=SHIPMENT_MISMATCH, reasons=(SHIPMENT_MISMATCH,))
    sid = shipment_id or ctx.shipment_id
    if sid:
        ship = load_shipment(conn, sid)
        if ship is None or ship.driver_id != ctx.driver_id:
            return Resolved(outcome=NOT_YOUR_SHIPMENT, reasons=(NOT_YOUR_SHIPMENT,))
        _tag_span(ship.shipment_id)
        return Resolved(ship)
    opened = open_shipments(conn, ctx.driver_id)
    if not opened:
        return Resolved(outcome=NO_OPEN_SHIPMENT, reasons=(NO_OPEN_SHIPMENT,))
    if len(opened) > 1:
        return Resolved(outcome=NEEDS_SHIPMENT_CHOICE, reasons=(NEEDS_SHIPMENT_CHOICE,))
    _tag_span(opened[0].shipment_id)
    return Resolved(opened[0])


def facility_tz(engine_or_conn, facility_id: str | None) -> ZoneInfo:
    name = None
    if facility_id:
        if hasattr(engine_or_conn, "connect"):
            with engine_or_conn.connect() as c:
                name = c.execute(text("SELECT timezone FROM facilities WHERE facility_id = :f"), {"f": facility_id}).scalar_one_or_none()
        else:
            name = engine_or_conn.execute(text("SELECT timezone FROM facilities WHERE facility_id = :f"), {"f": facility_id}).scalar_one_or_none()
    return ZoneInfo(name or "Asia/Kolkata")


# ------------------------------------------------------------------------------------------ booking view
_BOOKING_SQL = """
SELECT p.claim_id::text AS claim_id, p.status, p.expires_at, d.dock_code,
       (SELECT min(r.window_start) FROM capacity_claims r WHERE r.booking_ref = p.booking_ref) AS ws,
       (SELECT max(r.window_end) FROM capacity_claims r WHERE r.booking_ref = p.booking_ref) AS we,
       (SELECT count(*) FROM capacity_claims r WHERE r.booking_ref = p.booking_ref) AS n
FROM capacity_claims p
JOIN appointment_slots s ON s.slot_id = p.slot_id
JOIN docks d ON d.dock_id = s.dock_id
WHERE p.shipment_id = :s AND p.run_index = 0 AND p.status = ANY(:st)
ORDER BY p.created_at DESC, p.claim_id"""


def _view(row, tz: ZoneInfo, settings: Settings) -> BookingView:
    status = row["status"]
    arrive_by = None
    if status in ("HELD", "REQUESTED", "CONFIRMED"):
        arrive_by = local(row["ws"] - timedelta(minutes=settings.arrive_by_buffer_min), tz)
    return BookingView(
        state=status, claim_id=row["claim_id"], window_start=local(row["ws"], tz), window_end=local(row["we"], tz),
        slot_count=int(row["n"]), arrive_by=arrive_by,
        expires_at=local(row["expires_at"], tz) if status == "HELD" else None,
        dock_code=row["dock_code"] if status in DOCK_VISIBLE else None)


def booking_views(conn: Connection, shipment: Shipment, settings: Settings) -> list[BookingView]:
    """Active bookings of the load, newest first (a rebook in progress shows the pending one first)."""
    rows = conn.execute(text(_BOOKING_SQL), {"s": shipment.shipment_id, "st": list(ACTIVE_CLAIMS)}).mappings().all()
    return [_view(r, shipment.tz, settings) for r in rows]


def current_booking(conn: Connection, shipment: Shipment, settings: Settings) -> tuple[BookingView, list[BookingView]]:
    """(the booking to show, the other active ones). Without an active booking: a finished one (COMPLETED /
    CANCELLED / REJECTED) if the load has one, else state NONE."""
    active = booking_views(conn, shipment, settings)
    if active:
        return active[0], active[1:]
    rows = conn.execute(text(_BOOKING_SQL.replace("ORDER BY p.created_at", "ORDER BY p.updated_at DESC, p.created_at")),
                        {"s": shipment.shipment_id, "st": ["COMPLETED", "CANCELLED", "REJECTED"]}).mappings().all()
    if rows:
        return _view(rows[0], shipment.tz, settings), []
    return BookingView(state="NONE"), []


def active_claim_slots(conn: Connection, shipment_id: str, statuses: tuple[str, ...]) -> tuple[str, list[str]] | None:
    """Newest active booking of the load among `statuses`: (primary claim id, slot ids in time order)."""
    row = conn.execute(
        text("SELECT claim_id::text AS claim_id, booking_ref::text AS ref FROM capacity_claims "
             "WHERE shipment_id = :s AND run_index = 0 AND status = ANY(:st) ORDER BY created_at DESC, claim_id LIMIT 1"),
        {"s": shipment_id, "st": list(statuses)}).mappings().first()
    if row is None:
        return None
    slots = conn.execute(text("SELECT slot_id FROM capacity_claims WHERE booking_ref = CAST(:r AS uuid) ORDER BY run_index"),
                         {"r": row["ref"]}).scalars().all()
    return row["claim_id"], list(slots)


def eta_view(eta, tz: ZoneInfo) -> EtaView:
    return EtaView(point=local(eta.point, tz), earliest=local(eta.earliest, tz), latest=local(eta.latest, tz),
                   confidence=eta.confidence, source=eta.source)


def option_out(w: WindowOption, tz: ZoneInfo, warnings=None, *, dock_code: str | None = None, reasons=None,
               slot_minutes: int | None = None, rank: int | None = None) -> OptionOut:
    start = local(w.window_start, tz)
    return OptionOut(option_id=encode_option_id(w.facility_id, w.window_start, w.dock_id), facility_id=w.facility_id,
                     window_start=start, window_end=local(w.window_end, tz),
                     slot_count=w.slot_count, warnings=list(w.warnings if warnings is None else warnings),
                     needs_manual_approval=w.needs_manual_approval, rank=rank, dock=dock_code,
                     date=start.date().isoformat(), slot_minutes=slot_minutes,
                     run_minutes=(w.slot_count * slot_minutes) if slot_minutes else None,
                     reasons=list(reasons or []))


# ------------------------------------------------------------------------------------------ claim ownership
@dataclass(frozen=True)
class ClaimTarget:
    shipment: Shipment | None = None
    claim_id: str | None = None
    outcome: str | None = None
    reasons: tuple[str, ...] = ()


def resolve_claim(conn: Connection, ctx: ToolContext, shipment_id: str | None, claim_id: str | None,
                  statuses: tuple[str, ...]) -> ClaimTarget:
    """A claim the driver may act on. Explicit claim id: its load must be the driver's (unknown claim = not yours).
    No claim id: the newest active booking of the resolved load whose status is in `statuses`."""
    if claim_id:
        row = conn.execute(text("SELECT shipment_id FROM capacity_claims WHERE claim_id = CAST(:c AS uuid)"),
                           {"c": claim_id}).mappings().first()
        ship = load_shipment(conn, row["shipment_id"]) if row else None
        if ship is None or ship.driver_id != ctx.driver_id:
            return ClaimTarget(outcome=NOT_YOUR_SHIPMENT, reasons=(NOT_YOUR_SHIPMENT,))
        if (shipment_id and shipment_id != ship.shipment_id) or (ctx.shipment_id and ctx.shipment_id != ship.shipment_id):
            return ClaimTarget(outcome=SHIPMENT_MISMATCH, reasons=(SHIPMENT_MISMATCH,))
        _tag_span(ship.shipment_id)
        return ClaimTarget(ship, claim_id)
    res = resolve_shipment(conn, ctx, shipment_id)
    if res.shipment is None:
        return ClaimTarget(outcome=res.outcome, reasons=res.reasons)
    found = active_claim_slots(conn, res.shipment.shipment_id, statuses)
    if found is None:
        return ClaimTarget(res.shipment, None, "NO_BOOKING", ("NO_BOOKING",))
    return ClaimTarget(res.shipment, found[0])
