"""Typed response for `GET /ops/shipments/{id}/slot-suggestions` (read-only; reserves nothing)."""
from __future__ import annotations

from datetime import date, datetime

from setuhaul.api.schemas import Model


class SlotSuggestion(Model):
    rank: int
    start_slot_id: str
    slot_ids: list[str] = []
    dock_id: str | None = None
    dock_code: str | None = None
    facility_id: str
    window_start: datetime
    window_end: datetime
    slot_count: int
    slack_min: int
    fit_tier: int
    warnings: list[str] = []
    needs_manual_approval: bool = False
    reasons: list[str] = []


class SlotSuggestions(Model):
    shipment_id: str
    feasible: bool
    options: list[SlotSuggestion] = []
    reasons: list[str] = []
    eta_point: datetime | None = None
    eta_earliest: datetime | None = None
    eta_latest: datetime | None = None
    eta_confidence: str | None = None


class PickerSlot(Model):
    slot_id: str
    start: datetime
    end: datetime


class PickerDock(Model):
    dock_id: str
    dock_code: str
    dock_type: str
    slots: list[PickerSlot] = []


class SlotPicker(Model):
    """Free OPEN slots per dock for one local day (+ 12 h tail) at the shipment's destination facility. Display data:
    the run rules (contiguous, minimum for the load, max_run_slots, dock rules) are enforced when booking."""
    shipment_id: str
    facility_id: str
    timezone: str
    day: date
    required_min: int | None = None
    max_run_slots: int
    docks: list[PickerDock] = []
