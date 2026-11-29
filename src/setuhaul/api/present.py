"""Pure presentation data shared by the api (`GET /api/v1/config`) and the legacy pages: the single map from a result
code to the sentence a person reads. No logic, no I/O, no personal data."""
from __future__ import annotations

MESSAGES = {
    "CONFIRMED": "Booking confirmed.", "REJECTED": "Request rejected.", "RESCHEDULED": "Priority reschedule done.",
    "RECORDED": "Step recorded.", "UNDONE": "Step undone.", "OK": "Done.",
    "UNEXPECTED_TRUCK": "Unexpected truck recorded. Ops has been alerted (E11); no booking was created.",
    "OUT_OF_ORDER": "That is not the next step for this truck.",
    "LATE_REASON_REQUIRED": "A late entry needs a reason.",
    "LATE_TIME_INVALID": "The time must be after the previous step and not in the future.",
    "WRONG_DOCK_REASON_REQUIRED": "A dock other than the booked one needs a reason.",
    "INVALID_DOCK": "That dock does not belong to this facility.",
    "UNDO_WINDOW_PASSED": "The undo window has passed. Use a late entry or ask ops.",
    "UNDO_NOT_ALLOWED": "Only the person who recorded the step, or ops, can undo it.",
    "NO_BOOKING": "This truck has no confirmed booking. Use Unexpected truck on the Gate and docks screen.",
    "TARGET_ALREADY_DONE": "That step is already recorded.",
    "SHIPMENT_CANCELLED": "This shipment is cancelled.",
    "CATCH_UP_OPS_ONLY": "Only ops can catch up missing steps.",
    "NOTHING_TO_UNDO": "Nothing to undo.", "NOT_YOUR_FACILITY": "That truck belongs to another facility.",
    "WINDOW_TAKEN": "Someone else took that slot.", "SLOT_NOT_FREE": "That slot is no longer free.",
    "ALREADY_BOOKED": "This order already has a booking.", "NOT_FEASIBLE": "That slot does not work for this load.",
    "ORDER_NOT_BOOKABLE": "This order cannot be booked.", "INVALID_STATE": "The booking has already changed.",
    "FACILITY_MISMATCH": "The slot is at a different facility than the order's destination. Escalated (E7).",
    "NOT_ELIGIBLE": "A priority-move rule refuses this move.",
    "REASON_REQUIRED": "A written reason is needed for this move.",
    "ALREADY_ACTIVE": "One is already active. Use Regenerate (with a reason) to replace it.",
    "ALREADY_ISSUED": "A tracking id was already issued for this shipment",
    "ALREADY_TAKEN": "Another person already took this item.", "NOT_FOUND": "Not found.",
    "IDEMPOTENCY_KEY_REUSED": "This form was already used for a different request. Reload the page.",
    "INVALID_REQUEST": "Please check the form.",
}

# B16: codes that only the JSON api produces (sign-in, sessions, transport refusals).
MESSAGES.update({
    "UNAUTHENTICATED": "Please sign in to continue.",
    "INVALID_CREDENTIALS": "Wrong username or password.",
    "TOO_MANY_ATTEMPTS": "Too many failed attempts. Wait a while and try again.",
    "CSRF_FAILED": "Your session check failed. Reload the page and try again.",
    "ORIGIN_REFUSED": "This request came from a page that is not allowed.",
    "FORBIDDEN": "Your role cannot do this.",
    "IDEMPOTENCY_KEY_REQUIRED": "Reload the page and try again.",
    "TOO_MANY_LOOKUPS": "Too many lookups. Please wait a minute and try again.",
    "PRICE_OVERLAP": "A price version already covers that time.",
    "INTERNAL_ERROR": "Something went wrong. Quote the request id when you report it.",
})

# B16: value lists the pages use for filters and labels (served by `GET /api/v1/config`; no logic).
STEP_LABELS = {"GATE_IN": "Gate in", "SEND_TO_DOCK": "Send to dock", "DOCK_IN": "Dock in", "UNLOAD_START": "Start unload",
               "UNLOAD_END": "Unload done", "GATE_OUT": "Gate out"}
BOARD_STATUSES = ("PLANNED", "ASSIGNED", "IN_TRANSIT", "AT_GATE", "IN_DOCK", "COMPLETED", "CANCELLED", "NOT_BOOKED",
                  "REQUESTED", "CONFIRMED")
BOARD_ALERTS = ("VALID_NOT_BOOKED", "BOOKING_UNFIT", "NOT_AT_GATE", "LONG_YARD_WAIT", "UNLOAD_OVERRUN", "GATE_OUT_MISSING",
                "DRIVER_REPORT_NOT_RECORDED", "DRIVER_STAFF_TIME_GAP", "PICKUP_OVERDUE")
ESCALATION_TRIGGERS = tuple(f"E{i}" for i in range(1, 12))
RESOLUTION_CODES = ("RESOLVED", "BOOKED", "SENT_TO_PLANNING", "DRIVER_CONTACTED", "NO_ACTION_NEEDED", "DUPLICATE")
TRACE_KINDS = ("http", "chat", "sweeper", "relay", "import")
CASE_TYPES = ("DRIVER_EXCEPTION", "BOOKING_REQUEST", "ESCALATION", "ORDER", "PICKUP")
