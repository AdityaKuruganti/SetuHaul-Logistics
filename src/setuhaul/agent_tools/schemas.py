"""Input and output models of the 15 agent tools.

Inputs are exactly what the LLM may fill: strict (`extra="forbid"`), enums, bounded strings, timezone-aware datetimes.
There is deliberately NO field for driver id, explicit yes, cancel token or idempotency key: those come from code
(`ToolContext`). Outputs carry an `outcome` code and driver-safe fields only.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

UUID_RE = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
OPTION_ID_RE = r"^OPT-[A-Za-z0-9_-]{8,400}$"  # base64url of [facility, start, dock]; old 2-part ids still match
CODE_RE = r"^[A-Z][A-Z0-9_]{2,47}$"
TOKEN_RE = r"^[A-Za-z_][A-Za-z0-9_.:+\-]{0,63}$"  # leading letter/underscore: no all-digit (phone-like) values


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ShipmentInput(ToolInput):
    shipment_id: str | None = Field(
        default=None, max_length=40, pattern=r"^[A-Za-z0-9_\-]+$",
        description="Which of the driver's loads. Leave out when the driver has only one open load.")


# ------------------------------------------------------------------------------------------------ inputs
class GetDriverContextIn(ToolInput):
    pass


class GetBookingStatusIn(ShipmentInput):
    pass


class ConfirmPickupIn(ShipmentInput):
    departure_ts: AwareDatetime | None = Field(default=None, description="When the truck left; ISO time with offset. Default: now.")
    reported_order_reference: str | None = Field(default=None, max_length=64, description="Order reference the driver read out.")


class RecordEtaUpdateIn(ShipmentInput):
    declared_eta_ts: AwareDatetime | None = Field(default=None, description="New arrival time, ISO with offset.")
    delay_minutes: int | None = Field(default=None, ge=1, le=10000, description="Minutes late against the ORIGINAL planned ETA.")
    confidence: Literal["LOW", "MEDIUM", "HIGH"] = "MEDIUM"
    delay_reason_code: Literal["TRAFFIC", "BREAKDOWN", "WEATHER", "LATE_DEPARTURE", "LOADING_DELAY", "ROUTE_ISSUE", "OTHER"] | None = None
    note: str | None = Field(default=None, max_length=1000, description="Short note from the driver.")

    @model_validator(mode="after")
    def _exactly_one(self) -> "RecordEtaUpdateIn":
        if (self.declared_eta_ts is None) == (self.delay_minutes is None):
            raise ValueError("give exactly one of declared_eta_ts or delay_minutes")
        return self


class CheckBookingRiskIn(ShipmentInput):
    pass


class SearchWindowOptionsIn(ShipmentInput):
    after: AwareDatetime | None = Field(default=None, description="Earliest start wanted. Default: now.")
    before: AwareDatetime | None = Field(default=None, description="Latest start wanted.")


class HoldWindowIn(ShipmentInput):
    option_id: str = Field(pattern=OPTION_ID_RE, description="An option_id returned by search_window_options.")


class RequestBookingIn(ShipmentInput):
    claim_id: str | None = Field(default=None, pattern=UUID_RE, description="The held booking. Default: this load's hold.")


class ReleaseHoldIn(ShipmentInput):
    claim_id: str | None = Field(default=None, pattern=UUID_RE)


class PrepareCancelIn(ShipmentInput):
    claim_id: str | None = Field(default=None, pattern=UUID_RE)


class CancelBookingIn(ToolInput):
    """No arguments: the pending cancel token and the driver's YES come from code."""


class JoinWaitlistIn(ShipmentInput):
    option_id: str = Field(pattern=OPTION_ID_RE, description="The window to wait for (facility + start).")


class AcceptOfferIn(ShipmentInput):
    entry_id: int | None = Field(default=None, ge=1, description="Waiting-list entry. Default: this load's open offer.")


class ReportFacilityStatusIn(ShipmentInput):
    status: Literal["GATE_IN", "DOCK_IN", "DELIVERED"]
    dock_code: str | None = Field(default=None, max_length=16, pattern=r"^[A-Za-z0-9_\-]+$")
    reported_time: AwareDatetime | None = Field(default=None, description="When it happened, if the driver says so. Default: now.")


class EscalateToOpsIn(ShipmentInput):
    trigger_code: Literal["E4", "E5", "E6", "E7", "E10", "AGENT_UNRESOLVED"]
    summary_code: str = Field(pattern=CODE_RE, description="A short UPPER_SNAKE code naming the problem.")
    facts: dict[str, str | int | bool] = Field(default_factory=dict, max_length=12)
    options_tried: list[str] = Field(default_factory=list, max_length=20)


# ------------------------------------------------------------------------------------------------ outputs
class FieldError(BaseModel):
    field: str
    code: str


class ToolOutput(BaseModel):
    """Base of every output. `outcome` is the code the graph and the LLM act on."""
    outcome: str
    reasons: list[str] = Field(default_factory=list)
    field_errors: list[FieldError] = Field(default_factory=list)
    replayed: bool = False


class BookingView(BaseModel):
    """Driver view of a load's current booking. `dock_code` only once CONFIRMED (or later); times in facility time."""
    state: str  # NONE | HELD | REQUESTED | CONFIRMED | IN_PROGRESS | COMPLETED | CANCELLED
    claim_id: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    slot_count: int | None = None
    arrive_by: datetime | None = None
    expires_at: datetime | None = None  # holds only
    dock_code: str | None = None


class EtaView(BaseModel):
    point: datetime
    earliest: datetime
    latest: datetime
    confidence: str
    source: str


class WaitlistView(BaseModel):
    entry_id: int
    status: str  # WAITING | OFFERED
    position: int | None = None
    window_start: datetime
    window_end: datetime
    offer_expires_at: datetime | None = None


class ShipmentSummary(BaseModel):
    shipment_id: str
    order_reference: str | None = None
    destination_facility_id: str
    destination_name: str | None = None
    status: str
    recently_cancelled: bool = False
    booking: BookingView


class GetDriverContextOut(ToolOutput):
    shipments: list[ShipmentSummary] = Field(default_factory=list)
    needs_shipment_choice: bool = False


class GetBookingStatusOut(ToolOutput):
    shipment_id: str | None = None
    order_reference: str | None = None
    shipment_status: str | None = None
    booking: BookingView | None = None
    latest_eta: EtaView | None = None
    waitlist: WaitlistView | None = None
    pending_cancel_expires_at: datetime | None = None


class ConfirmPickupOut(ToolOutput):
    shipment_id: str | None = None
    escalation_id: str | None = None


class RecordEtaUpdateOut(ToolOutput):
    shipment_id: str | None = None
    effective_eta: EtaView | None = None
    booking_risk: str | None = None  # OK | AT_RISK | NO_BOOKING
    risk_reasons: list[str] = Field(default_factory=list)


class CheckBookingRiskOut(ToolOutput):
    shipment_id: str | None = None
    booking_risk: str | None = None
    latest_eta: EtaView | None = None
    booking: BookingView | None = None


class OptionOut(BaseModel):
    option_id: str  # opaque; encodes facility + window start + dock
    facility_id: str
    window_start: datetime  # local time of the facility
    window_end: datetime
    slot_count: int
    rank: int | None = None
    dock: str | None = None  # dock code, e.g. "D5"
    date: str | None = None  # local date of the start, YYYY-MM-DD
    slot_minutes: int | None = None
    run_minutes: int | None = None
    reasons: list[str] = Field(default_factory=list)  # short plain reasons for the ranking
    warnings: list[str] = Field(default_factory=list)
    needs_manual_approval: bool = False


class SearchWindowOptionsOut(ToolOutput):
    shipment_id: str | None = None
    options: list[OptionOut] = Field(default_factory=list)
    best_option_id: str | None = None  # rank 1
    eta_point: datetime | None = None


class ImpactView(BaseModel):
    status: str
    window_start: datetime
    window_end: datetime
    slot_count: int
    load_left_without_slot: bool


class BookingActionOut(ToolOutput):
    """Shared shape of the booking-changing tools. Never has a dock: ops confirms first."""
    shipment_id: str | None = None
    claim_id: str | None = None
    status: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    slot_count: int | None = None
    expires_at: datetime | None = None
    warnings: list[str] = Field(default_factory=list)
    needs_manual_approval: bool = False
    alternatives: list[OptionOut] = Field(default_factory=list)
    escalation_id: str | None = None


class HoldWindowOut(BookingActionOut):
    pass


class RequestBookingOut(BookingActionOut):
    pass


class ReleaseHoldOut(BookingActionOut):
    pass


class PrepareCancelOut(BookingActionOut):
    token: str | None = None  # hidden from the LLM view; the graph keeps it in state
    token_expires_at: datetime | None = None
    impact: ImpactView | None = None


class CancelBookingOut(BookingActionOut):
    pass


class JoinWaitlistOut(ToolOutput):
    shipment_id: str | None = None
    entry_id: int | None = None
    position: int | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None


class AcceptOfferOut(BookingActionOut):
    entry_id: int | None = None


class ReportFacilityStatusOut(ToolOutput):
    shipment_id: str | None = None
    report_id: int | None = None
    report_type: str | None = None
    noted_at: datetime | None = None  # the driver's time, facility time zone
    dock_code: str | None = None


class EscalateToOpsOut(ToolOutput):
    shipment_id: str | None = None
    escalation_id: str | None = None


def error_payload(exc_errors: list[dict[str, Any]]) -> list[FieldError]:
    """pydantic errors -> field + code only (never echo the supplied value)."""
    out = []
    for e in exc_errors:
        loc = ".".join(str(p) for p in e.get("loc", ())) or "_"
        out.append(FieldError(field=loc, code=str(e.get("type", "invalid"))))
    return out
