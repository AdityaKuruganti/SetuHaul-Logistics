"""Booking state machine for capacity claims (architecture View 6, claim-backed states only).

Shown / Waitlisted / Offered are not claim states (conversation state, B5 waiting list). A claim row exists
from HELD onwards. Every status change of a claim goes through `require_transition`; an illegal one raises
`InvalidTransition` and the operation's transaction rolls back, so nothing changes.
"""
from __future__ import annotations

HELD, REQUESTED, CONFIRMED, IN_PROGRESS = "HELD", "REQUESTED", "CONFIRMED", "IN_PROGRESS"
EXPIRED, RELEASED, REJECTED, CANCELLED, COMPLETED, NO_SHOW = (
    "EXPIRED", "RELEASED", "REJECTED", "CANCELLED", "COMPLETED", "NO_SHOW")

ACTIVE_CLAIM_STATUSES = (HELD, REQUESTED, CONFIRMED, IN_PROGRESS)  # consume slot capacity
BOOKED_CLAIM_STATUSES = (CONFIRMED, IN_PROGRESS)
TERMINAL_CLAIM_STATUSES = (EXPIRED, RELEASED, REJECTED, CANCELLED, COMPLETED, NO_SHOW)

# (from, to) -> operations allowed to make that move. "[*]" is "no claim yet".
TRANSITIONS: dict[tuple[str, str], frozenset[str]] = {
    ("[*]", HELD): frozenset({"hold_window"}),
    ("[*]", CONFIRMED): frozenset({"book_initial"}),
    (HELD, REQUESTED): frozenset({"request_booking"}),
    (HELD, EXPIRED): frozenset({"expire_hold", "request_booking"}),  # request on an expired hold marks it
    (HELD, RELEASED): frozenset({"release_hold", "hold_window", "request_booking", "cancel_for_shipment",
                                  "priority_reschedule"}),
    (REQUESTED, CONFIRMED): frozenset({"confirm_booking"}),
    (REQUESTED, REJECTED): frozenset({"reject_booking"}),
    (REQUESTED, CANCELLED): frozenset({"cancel_booking", "cancel_for_shipment", "priority_reschedule",
                                       "ops_cancel_booking"}),
    (CONFIRMED, CONFIRMED): frozenset({"reassign_booking"}),  # ops moves dock / facility, same status
    (CONFIRMED, IN_PROGRESS): frozenset({"start_unloading"}),
    # confirm_booking appears here because a rebook swap cancels the OLD confirmed claim
    (CONFIRMED, CANCELLED): frozenset({"cancel_booking", "confirm_booking", "cancel_for_shipment",
                                       "priority_reschedule", "ops_cancel_booking"}),
    (CONFIRMED, NO_SHOW): frozenset({"mark_no_show"}),
    (IN_PROGRESS, COMPLETED): frozenset({"complete"}),
}

# Appointment status that accompanies each active claim status.
APPOINTMENT_STATUS_FOR_CLAIM = {
    REQUESTED: "PENDING_CONFIRMATION",
    CONFIRMED: "CONFIRMED",
    IN_PROGRESS: "IN_PROGRESS",
}


class InvalidTransition(Exception):
    def __init__(self, from_status: str, to_status: str, operation: str, claim_id: str | None = None):
        self.from_status, self.to_status, self.operation, self.claim_id = from_status, to_status, operation, claim_id
        super().__init__(f"{operation}: {from_status} -> {to_status} is not allowed (claim {claim_id})")


class ActorNotAllowed(Exception):
    def __init__(self, operation: str, actor_type: str, allowed: tuple[str, ...]):
        self.operation, self.actor_type, self.allowed = operation, actor_type, allowed
        super().__init__(f"{operation} may not be called by {actor_type}; allowed: {', '.join(allowed)}")


def is_legal(from_status: str, to_status: str, operation: str) -> bool:
    return operation in TRANSITIONS.get((from_status, to_status), frozenset())


def require_transition(from_status: str, to_status: str, operation: str, claim_id: str | None = None) -> None:
    if not is_legal(from_status, to_status, operation):
        raise InvalidTransition(from_status, to_status, operation, claim_id)


# ---------------------------------------------------------------------------------------------------------
# UNDO TRANSITIONS (B7 gate / dock "undo within undo_window_min"). Deliberately NOT part of TRANSITIONS above:
# they reverse a lifecycle step recorded by mistake, only inside the undo window, and are audited as undos.
# (from, to) -> the one operation allowed to make that move.
UNDO_TRANSITIONS: dict[tuple[str, str], str] = {
    (IN_PROGRESS, CONFIRMED): "undo_start_unloading",
    (COMPLETED, IN_PROGRESS): "undo_complete",
}


def require_undo(from_status: str, to_status: str, operation: str, claim_id: str | None = None) -> None:
    if UNDO_TRANSITIONS.get((from_status, to_status)) != operation:
        raise InvalidTransition(from_status, to_status, operation, claim_id)
