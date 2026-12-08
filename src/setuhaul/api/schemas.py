"""Response models of the /api/v1 contract (B16). They describe what the existing read models and services already
return; every field is optional unless it is always present, and unknown extra keys are kept, so a model can never
turn a good answer into a 500. The OpenAPI file in `contracts/` is generated from these, so field names here are the
names the front end uses."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class Model(BaseModel):
    model_config = ConfigDict(extra="allow")


Row = dict[str, Any]


# ------------------------------------------------------------------------------------------------ errors and results

class Problem(Model):
    """`application/problem+json`: every transport error under /api/v1 (401, 403, 404, 422, 429, 500 ...)."""
    type: str = "about:blank"
    title: str
    status: int
    outcome: str
    reasons: list[str] = []
    request_id: str = ""


class CommandResult(Model):
    """A typed service answer. 200 on success; a refusal keeps the same body with a 403 / 404 / 409 / 422 status
    (outcome says which: WINDOW_TAKEN, NOT_FEASIBLE, OUT_OF_ORDER, ...). `detail` carries one-time values
    (the handover code in `detail.code`, only in the first answer)."""
    outcome: str
    entity_id: str | None = None
    shipment_id: str | None = None
    reasons: list[str] = []
    detail: Any = None
    replayed: bool = False


class SimpleOutcome(Model):
    outcome: str


# ------------------------------------------------------------------------------------------------ config

class ConfigOut(Model):
    """Public, no secrets and no personal data."""
    console_poll_seconds: int
    driver_poll_seconds: int
    portal_refresh_s: int
    max_driver_message_chars: int
    driver_reply_busy: str
    driver_reply_failed: str
    api_docs_enabled: bool
    trace_cost_roles: list[str]
    default_timezone: str
    messages: dict[str, str]
    enums: dict[str, Any]


# ------------------------------------------------------------------------------------------------ auth / facilities

class Me(Model):
    user_id: int
    username: str
    display_name: str | None = None
    role: str
    facility_id: str | None = None
    csrf_token: str


class Facility(Model):
    facility_id: str
    facility_name: str
    timezone: str


# ------------------------------------------------------------------------------------------------ board

class BoardCheck(Model):
    result: str | None = None
    reasons: list[str] = []
    priority_defaulted: bool = False


class BoardPickup(Model):
    planned_ts: datetime | None = None
    actual_ts: datetime | None = None
    source: str | None = None


class BoardBooking(Model):
    claim_id: str
    status: str
    facility_id: str | None = None
    dock_code: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    slot_count: int | None = None
    slot_ids: list[str] = []


class BoardRow(Model):
    shipment_id: str
    order_reference: str | None = None
    customer_name: str | None = None
    facility_id: str | None = None
    stage: str | None = None
    priority_code: str | None = None
    check: BoardCheck | None = None
    driver_name: str | None = None
    truck_registration: str | None = None
    pickup: BoardPickup | None = None
    eta: dict[str, Any] | None = None
    booking: BoardBooking | None = None
    booking_status: str | None = None
    alerts: list[str] = []
    tracking_id: str | None = None  # OPS / OPS_LEAD only; null for STAFF, none issued, or legacy (hash only)
    tracking_legacy: bool = False  # active id issued before ciphertext existed: "regenerate to view"


# ------------------------------------------------------------------------------------------------ approvals

class SlotOption(Model):
    start_slot_id: str
    slot_ids: list[str] = []
    dock_id: str | None = None
    dock_code: str | None = None
    facility_id: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    slot_count: int | None = None
    warnings: list[str] = []
    needs_manual_approval: bool = False
    fit_tier: Any = None
    score: Any = None


class SlotOptionList(Model):
    """Lazy per-item options (BOOK_FIRST_SLOT) or alternatives (REQUESTED_BOOKING) for the approvals screen."""
    options: list[SlotOption] = []


class BookFirstItem(Model):
    kind: str = "BOOK_FIRST_SLOT"
    shipment_id: str
    order_reference: str | None = None
    facility_id: str | None = None
    customer_name: str | None = None
    priority_code: str | None = None
    priority_defaulted: bool | None = None
    expected_unload_min: int | None = None
    current_status: str | None = None
    driver_name: str | None = None
    truck_registration: str | None = None
    checked_at: datetime | None = None
    waiting_min: float | None = None
    overdue: bool = False
    options: list[SlotOption] = []


class RequestItem(Model):
    kind: str = "REQUESTED_BOOKING"
    shipment_id: str
    claim_id: str
    order_reference: str | None = None
    customer_name: str | None = None
    priority_code: str | None = None
    facility_id: str | None = None
    dock_code: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    slot_ids: list[str] = []
    slot_count: int | None = None
    requested_at: datetime | None = None
    waiting_min: float | None = None
    overdue: bool = False
    overdue_escalation_id: str | None = None
    alternatives: list[SlotOption] = []


class ApprovalQueue(Model):
    book_first: list[BookFirstItem] = []
    requests: list[RequestItem] = []


# ------------------------------------------------------------------------------------------------ timeline

class TimelineSlot(Model):
    slot_id: str
    start: datetime
    end: datetime
    state: str
    shipment_id: str | None = None
    booking_ref: str | None = None
    block_reason: str | None = None


class TimelineBar(Model):
    booking_ref: str
    claim_id: str
    shipment_id: str | None = None
    priority_code: str | None = None
    status: str | None = None
    state: str | None = None
    dock_id: str | None = None
    slot_ids: list[str] = []
    start: datetime
    end: datetime


class TimelineDock(Model):
    dock_id: str
    dock_code: str | None = None
    dock_type: str | None = None
    dock_status: str | None = None
    max_vehicle_weight_kg: Any = None
    slots: list[TimelineSlot] = []
    bars: list[TimelineBar] = []
    events: list[Row] = []
    dock_events_feed: list[Row] = []
    alerts: list[Row] = []


class Timeline(Model):
    facility_id: str
    day: date
    timezone: str
    day_start: datetime
    day_end: datetime
    docks: list[TimelineDock] = []
    alerts: list[Row] = []
    unfit_alerts: list[Row] = []
    schedule: dict[str, Any] | None = None
    priority_proposals: list[Row] = []


class PriorityProposal(Model):
    """Move candidates for one priority load (from `scheduling.propose_priority_moves`)."""
    outcome: str | None = None
    priority_shipment_id: str | None = None
    facility_id: str | None = None
    reasons: list[str] = []
    free_window_available: bool | None = None
    first_free_window_start: datetime | None = None
    candidates: list[Row] = []
    excluded: list[Row] = []


# ------------------------------------------------------------------------------------------------ gate and docks

class GateCard(Model):
    shipment_id: str
    order_reference: str | None = None
    truck_registration: str | None = None
    driver_name: str | None = None
    facility_id: str | None = None
    booked_dock_id: str | None = None
    booked_dock_code: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    claim_id: str | None = None
    claim_status: str | None = None
    expected_unload_min: int | None = None
    next_step: str | None = None
    sent_dock_id: str | None = None
    actual_dock_id: str | None = None
    times: list[Row] = []
    driver_reports: list[Row] = []
    undo_available: bool = False
    last_step: str | None = None
    last_recorded_by: str | None = None
    history: list[Row] = []
    gap_flag: bool = False
    eta: Any = None
    arrive_by: datetime | None = None
    minutes_to_window: float | None = None
    wait_min: float | None = None
    unload_elapsed_min: float | None = None
    unload_expected_min: int | None = None
    overrun: bool | None = None
    since_min: float | None = None
    uncarded: bool = False


class Gate(Model):
    facility_id: str
    now: datetime
    local_day: date
    expected: list[GateCard] = []
    in_yard: list[GateCard] = []
    at_dock: list[GateCard] = []
    leaving: list[GateCard] = []
    closed_today: int = 0
    unexpected_trucks: list[Row] = []
    alerts: list[Row] = []


class TruckHit(Model):
    shipment_id: str
    order_reference: str | None = None
    current_status: str | None = None
    destination_facility_id: str | None = None
    registration_number: str | None = None
    driver_name: str | None = None


class DockRef(Model):
    dock_id: str
    dock_code: str | None = None


class GateCardView(Model):
    """One truck's card plus the facility's active docks (for the 'other dock' choice). A truck found by search that
    has no card yet comes back with `card.uncarded = true` and `next_step = GATE_IN`."""
    card: GateCard
    docks: list[DockRef] = []


class FacilityPanelView(Model):
    """One shipment's facility steps for the shipment page panel "Delivery and truck exit": the card (official steps in
    `times` / `history`, driver reports beside them, `next_step`), the facility's docks and time zone, and
    `blocked_reason` (NO_BOOKING, SHIPMENT_CANCELLED) when no step can be recorded."""
    card: GateCard
    docks: list[DockRef] = []
    facility_id: str | None = None
    timezone: str | None = None
    blocked_reason: str | None = None
    last_event_ts: datetime | None = None


# ------------------------------------------------------------------------------------------------ escalations

class Escalation(Model):
    escalation_id: str
    shipment_id: str | None = None
    thread_id: str | None = None
    driver_id: str | None = None
    trigger_code: str | None = None
    trigger_detail: Any = None
    handoff: dict[str, Any] | None = None
    status: str | None = None
    opened_at: datetime | None = None
    assigned_to: str | None = None
    order_reference: str | None = None
    destination_facility_id: str | None = None
    age_min: float | None = None
    queue: str = "ESCALATION"


class ThreadMessage(Model):
    sender_type: str | None = None
    message_text: str | None = None
    message_ts: datetime | None = None


class EscalationThread(Model):
    thread_id: str
    takeover: bool = False
    taken_by: str | None = None
    messages: list[ThreadMessage] = []


class EscalationView(Model):
    """`threads` is keyed by escalation_id; an escalation without a chat thread has no entry."""
    queue: list[Escalation] = []
    threads: dict[str, EscalationThread] = {}


# ------------------------------------------------------------------------------------------------ shipment page

class ShipmentHeader(Model):
    shipment_id: str
    order_reference: str | None = None
    customer_name: str | None = None
    current_status: str | None = None
    priority_code: str | None = None
    driver_name: str | None = None
    registration_number: str | None = None
    facility_name: str | None = None
    timezone: str | None = None


class HandoverCodeInfo(Model):
    issued_at: datetime | None = None
    failed_attempts: int | None = None


class TrackingInfo(Model):
    created_at: datetime | None = None
    created_by: str | None = None


class ShipmentView(Model):
    """The ops shipment page. The handover code and the tracking id themselves are never here, only when they were
    issued (they are stored hashed)."""
    ship: ShipmentHeader
    booking: BoardBooking | None = None  # the shipment's open booking (run of base slots), if any
    handover_code: HandoverCodeInfo | None = None
    tracking: TrackingInfo | None = None
    tracking_expires_at: datetime | None = None


class SecretView(Model):
    """The current handover code (`/handover-code`) or tracking id (`/tracking-id`) for ops. `value` is plain text:
    never cached (Cache-Control: no-store), OPS / OPS_LEAD only. `viewable` false = issued before values were kept
    viewable (regenerate to see it)."""
    shipment_id: str
    active: bool
    value: str | None = None
    viewable: bool = False
    generated_by: str | None = None
    generated_at: datetime | None = None


class TrackingIdIssued(Model):
    outcome: str
    shipment_id: str | None = None
    tracking_id: str | None = None  # shown once; null on a replay of the same Idempotency-Key
    replayed: bool = False


# ------------------------------------------------------------------------------------------------ traces and costs
# Money is a string (Decimal), never a float. The models document the main keys; rows are open objects.

class TraceRequestList(Model):
    requests: list[Row] = []
    slow_ms: int | None = None


class CaseList(Model):
    cases: list[Row] = []
    stats: dict[str, Any] | None = None


class CostSummary(Model):
    window: dict[str, Any] | None = None
    currencies: Any = None
    kpis: dict[str, Any] | None = None
    cost_by_component: dict[str, Any] | None = None
    most_expensive_orders: list[Row] = []
    infra_allocated: dict[str, Any] | None = None
    data_quality: Any = None


class OrderCost(Model):
    shipment_id: str
    usage: list[Row] = []
    aws_share: dict[str, Any] | None = None  # the order's allocated AWS infrastructure share
    by_component: dict[str, Any] | None = None
    total_cost: str | None = None
    total_estimated_cost: str | None = None
    unpriced_rows: int | None = None
    requests: list[Row] = []
    request_total_ms: Any = None


class PriceRow(Model):
    id: int | None = None
    unit: str
    provider: str | None = None
    model: str | None = None
    channel: str | None = None
    unit_price: str
    per_quantity: str
    currency: str
    effective_from: datetime
    effective_to: datetime | None = None
    current: bool = False  # true when this version is in force now
    is_estimate: bool = False  # an assumed rate, not a published price or an actual bill
    note: str | None = None


class PriceList(Model):
    prices: list[PriceRow] = []


class PriceAdded(Model):
    outcome: str
    price_id: int


class InfraBillSaved(Model):
    outcome: str
    price_id: int
    month: str


class Customer(Model):
    customer_account_id: str
    customer_name: str


class CustomerList(Model):
    customers: list[Customer] = []


# ------------------------------------------------------------------------------------------------ driver

class DriverSignedIn(Model):
    outcome: str
    csrf_token: str | None = None
    shipment_id: str | None = None


class DriverMe(Model):
    shipment_id: str
    csrf_token: str


class ChatMessage(Model):
    id: str | int
    sender: str  # DRIVER | AGENT | OPERATIONS | SYSTEM | WAREHOUSE
    who: str  # display label ("You", "SetuHaul ops", ...)
    mine: bool  # true for the driver's own messages
    text: str
    ts: datetime


class DriverCard(Model):
    """The booking card. `words` is the plain-language state; the front end says "confirmed" only for state
    CONFIRMED / IN_PROGRESS (shared/js/status.js)."""
    state: str
    words: str
    shipment_id: str
    order_reference: str | None = None
    destination: str | None = None
    window: str | None = None
    arrive_by: str | None = None
    expires: str | None = None
    dock: str | None = None
    shipment_status: str | None = None


class QuickActionOut(Model):
    key: str
    label: str
    text: str


class OptionButtonOut(QuickActionOut):
    n: int = 0  # the number shown in the reply (1..N, in the order the tools returned the windows)


class DriverChat(Model):
    thread_id: str | None = None
    takeover: bool = False
    messages: list[ChatMessage] = []
    card: DriverCard | None = None
    actions: list[QuickActionOut] = []
    option_buttons: list[OptionButtonOut] = []


class DriverMessageResult(Model):
    outcome: str
    reply: str | None = None
    graph_outcome: str | None = None
    message_id: str | None = None
    thread_id: str | None = None
    detail: Any = None


class ThreadMessages(Model):
    thread_id: str
    messages: list[ChatMessage] = []


# ------------------------------------------------------------------------------------------------ customer portal

class Strict(BaseModel):
    """Customer-facing models drop every key that is not declared (a field added upstream cannot leak)."""
    model_config = ConfigDict(extra="ignore")


class JourneyMilestone(Strict):
    key: str | None = None
    title: str | None = None
    state: str | None = None
    time: Any = None
    detail: Any = None


class JourneyWindow(Strict):
    label: str | None = None
    facility: Any = None


class JourneyChange(Strict):
    when: Any = None
    text: str | None = None
    new_window: Any = None
    facility: Any = None


class Journey(Strict):
    """What a customer may see: only the allow-listed keys of `portal.read.ALLOWED`. Never driver, truck, priority,
    chat, escalations, notes, audit, staff or other orders. `window` is present only for a CONFIRMED booking."""
    tracking_id: str | None = None  # echo of the id the caller supplied (normalised), nothing else
    order_reference: str | None = None
    headline: str | None = None
    state: str | None = None
    delayed: bool | None = None
    window: JourneyWindow | None = None
    expected: Any = None
    missed_note: Any = None
    window_changes: list[JourneyChange] = []
    milestones: list[JourneyMilestone] = []
    complete: bool | None = None
    cancelled: bool | None = None
    on_hold: bool | None = None
    facility: Any = None
    updated_at: Any = None


class Health(Model):
    status: str


# ------------------------------------------------------------------------------------------------ B16 typed trace views
# Rows stay open objects (span attributes vary); the documented keys are typed. Money is a string.

class TraceRoot(Model):
    trace_id: str | None = None
    span_id: str | None = None
    kind: str | None = None
    operation: str | None = None
    status: str | None = None
    duration_ms: float | None = None
    trace_key: str | None = None
    thread_id: str | None = None
    started_at: datetime | None = None


class RequestDetail(Model):
    request_id: str
    root: TraceRoot
    traceparent: str | None = None
    spans: list[Row] = []
    time_split_ms: dict[str, float] = {}
    total_ms: float | None = None
    cost: str | None = None
    unpriced_rows: int | None = None


class ChatToolCall(Model):
    tool: str | None = None
    outcome: str | None = None
    duration_ms: float | None = None


class ChatGuardBlock(Model):
    guard: str | None = None
    reason: str | None = None
    outcome: str | None = None


class ChatLlmCall(Model):
    provider: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: float | None = None
    retries: int | None = None
    guardrail_intervened: bool | None = None


class ChatRun(Model):
    request_id: str
    graph_path: list[str] = []
    tool_calls: list[ChatToolCall] = []
    guard_blocks: list[ChatGuardBlock] = []
    llm_calls: list[ChatLlmCall] = []
    total_ms: float | None = None
    cost: str | None = None


class OrderTrace(Model):
    shipment_id: str
    requests: list[Row] = []
    total_cost: str | None = None
    total_ms: float | None = None
    cases: list[Row] = []


class PanelRoute(Model):
    route: str
    requests: int
    p50_ms: float | None = None
    p95_ms: float | None = None
    error_rate: float


class PanelRequest(Model):
    request_id: str | None = None
    route: str
    duration_ms: float
    status: str | None = None
    error_type: str | None = None
    started_at: datetime | None = None


class ErrorLatencyPanel(Model):
    routes: list[PanelRoute] = []
    slowest: list[PanelRequest] = []
    recent_errors: list[PanelRequest] = []


class CostMetrics(Model):
    automation: Any = None
    escalations: Any = None
    ops_minutes: Any = None
    time_to_confirm: Any = None
    llm_cost_per_resolved_exception: Any = None
    guard_blocks: Any = None
    safety: Any = None
    on_time: Any = None
    detention: Any = None
    recording: Any = None
    notification_failures: Any = None


class ImportSummaryOut(Model):
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    cancelled: int = 0
    rejected: int = 0
    pickups: int = 0
    rechecked: int = 0
    shipment_ids: list[str] = []
