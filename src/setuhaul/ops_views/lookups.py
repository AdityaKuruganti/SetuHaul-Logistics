"""Small read models for pickers (B16): facilities, customers, and the ops shipment page header. Read-only."""
from __future__ import annotations

from typing import Any

from sqlalchemy import Connection, text

from setuhaul.config import Settings
from setuhaul.ops_views.common import active_bookings
from setuhaul.portal import tracking


def list_facilities(conn: Connection, *, role: str, user_facility_id: str | None) -> list[dict[str, Any]]:
    """Active facilities by name. STAFF only ever see their own."""
    rows = [dict(r) for r in conn.execute(text(
        "SELECT facility_id, facility_name, timezone FROM facilities WHERE active_flag ORDER BY facility_name")).mappings()]
    return [r for r in rows if r["facility_id"] == user_facility_id] if role == "STAFF" else rows


def list_customers(conn: Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(text(
        "SELECT customer_account_id, customer_name FROM customer_accounts WHERE active_flag "
        "ORDER BY customer_name")).mappings()]


def shipment_view(conn: Connection, shipment_id: str, settings: Settings) -> dict[str, Any] | None:
    """The ops shipment page: header, when a handover code / tracking id was issued (never the values), None when the
    shipment is unknown."""
    ship = conn.execute(text(
        "SELECT s.shipment_id, s.order_reference, s.customer_name, s.current_status, s.priority_code, d.driver_name, "
        "v.registration_number, f.facility_name, f.timezone FROM shipments s "
        "LEFT JOIN drivers d ON d.driver_id = s.driver_id LEFT JOIN vehicles v ON v.vehicle_id = s.vehicle_id "
        "LEFT JOIN facilities f ON f.facility_id = s.destination_facility_id WHERE s.shipment_id = :s"),
        {"s": shipment_id}).mappings().first()
    if ship is None:
        return None
    code = conn.execute(text(
        "SELECT issued_at, failed_attempts FROM shipment_access_codes WHERE shipment_id = :s AND revoked_at IS NULL"),
        {"s": shipment_id}).mappings().first()
    trk = tracking.active_info(conn, shipment_id)
    bks = active_bookings(conn, shipment_ids=[shipment_id])
    bk = bks[0] if bks else None
    booking = None if bk is None else {
        "claim_id": bk["claim_id"], "status": bk["status"], "facility_id": bk["facility_id"], "dock_code": bk["dock_code"],
        "window_start": bk["window_start"], "window_end": bk["window_end"], "slot_count": bk["slot_count"],
        "slot_ids": list(bk["slot_ids"])}
    return {"ship": dict(ship), "booking": booking, "handover_code": dict(code) if code else None, "tracking": trk,
            "tracking_expires_at": tracking.expires_at(conn, shipment_id, settings) if trk else None}
