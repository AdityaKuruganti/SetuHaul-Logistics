"""Read API of the customer portal (B13): one function, scoped by the shipment that the tracking id resolved to.

The customer-facing dict has an explicit allow-list of keys (`ALLOWED`); anything the journey builder adds that is not
listed is dropped here, so a future field cannot leak by accident. No function here takes a shipment id from a request.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Connection

from setuhaul.portal.journey import build_journey

ALLOWED = ("order_reference", "headline", "state", "delayed", "window", "expected", "missed_note", "window_changes",
           "milestones", "complete", "cancelled", "on_hold", "facility", "updated_at")
WINDOW_KEYS = ("label", "facility")
CHANGE_KEYS = ("when", "text", "new_window", "facility")
MILESTONE_KEYS = ("key", "title", "state", "time", "detail")


def order_for_tracking(conn: Connection, shipment_id: str, now: datetime) -> dict[str, Any] | None:
    j = build_journey(conn, shipment_id, now)
    if j is None:
        return None
    out = {k: j[k] for k in ALLOWED}
    if out["window"] is not None:
        out["window"] = {k: out["window"][k] for k in WINDOW_KEYS}
    out["window_changes"] = [{k: c[k] for k in CHANGE_KEYS} for c in out["window_changes"]]
    out["milestones"] = [{k: m[k] for k in MILESTONE_KEYS} for m in out["milestones"]]
    return out
