"""Typed results of capacity operations. JSON round-trippable (stored in idempotency_keys.response).

`outcome` is one of the constants below. Refusals are results, not exceptions, so a retry with the same
idempotency key returns the same answer. Programming errors (`InvalidTransition`, `ActorNotAllowed`) are
exceptions and are never stored.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime
from typing import Any

# outcomes
HELD = "HELD"
WINDOW_TAKEN = "WINDOW_TAKEN"
NOT_FEASIBLE = "NOT_FEASIBLE"
ORDER_NOT_BOOKABLE = "ORDER_NOT_BOOKABLE"
REQUEST_PENDING = "REQUEST_PENDING"
HOLD_EXPIRED = "HOLD_EXPIRED"
NOT_EXPIRED = "NOT_EXPIRED"
RELEASED = "RELEASED"
EXPIRED = "EXPIRED"
REQUESTED = "REQUESTED"
CONFIRMED = "CONFIRMED"
REJECTED = "REJECTED"
CANCEL_PREPARED = "CANCEL_PREPARED"
CANCELLED = "CANCELLED"
ESCALATE = "ESCALATE"
# reasons: TOKEN_NOT_FOUND / TOKEN_EXPIRED / TOKEN_USED / TOKEN_ACTOR_MISMATCH / EXPLICIT_YES_REQUIRED
TOKEN_INVALID = "TOKEN_INVALID"
NOT_YOUR_BOOKING = "NOT_YOUR_BOOKING"
IN_PROGRESS = "IN_PROGRESS"
COMPLETED = "COMPLETED"
NO_SHOW = "NO_SHOW"
ALREADY_BOOKED = "ALREADY_BOOKED"
SLOT_NOT_FREE = "SLOT_NOT_FREE"
FACILITY_MISMATCH = "FACILITY_MISMATCH"
OLD_BOOKING_STARTED = "OLD_BOOKING_STARTED"
CLAIM_NOT_FOUND = "CLAIM_NOT_FOUND"
IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
INVALID_STATE = "INVALID_STATE"  # the claim is no longer in a state that allows the operation (an ordinary race)
UNDO_WINDOW_PASSED = "UNDO_WINDOW_PASSED"
OK = "OK"
RESCHEDULED = "RESCHEDULED"  # B6: priority reschedule done (moved booking + priority booking, one transaction)
NOT_ELIGIBLE = "NOT_ELIGIBLE"  # B6: a priority-reschedule rule refuses (reasons = codes); nothing changed
REASON_REQUIRED = "REASON_REQUIRED"  # B6: at gate / under notice: a written reason is needed

# ---------------------------------------------------------------------------------------------------------
# Idempotency storage: is this answer FINAL for the request (stored, replayed on retry with the same key) or
# TRANSIENT (can change with time or other people's actions; never stored, a retry runs the operation again)?
# Every outcome above must appear here; tests/test_capacity_idempotency.py enforces it.
STORE_RESULT: dict[str, bool] = {
    # successes and state changes
    HELD: True, REQUESTED: True, CONFIRMED: True, REJECTED: True, RELEASED: True, EXPIRED: True,
    HOLD_EXPIRED: True, CANCEL_PREPARED: True, CANCELLED: True, IN_PROGRESS: True, COMPLETED: True,
    NO_SHOW: True, RESCHEDULED: True,
    # final refusals
    WINDOW_TAKEN: True,        # the decision for this request; a new pick uses a new key
    NOT_FEASIBLE: True,        # decided against the data at request time
    TOKEN_INVALID: True,       # not found / used / expired / wrong actor / no explicit yes
    INVALID_STATE: True,       # the claim had already moved on (release twice, confirm after cancel, ...)
    CLAIM_NOT_FOUND: True,
    UNDO_WINDOW_PASSED: True,  # time only moves forward
    # transient answers: would be wrong to replay
    NOT_EXPIRED: False,        # becomes EXPIRED once the clock passes expires_at
    REQUEST_PENDING: False,    # ops may confirm or reject meanwhile
    ORDER_NOT_BOOKABLE: False, # the order may be fixed / reinstated
    SLOT_NOT_FREE: False,      # the slot may free up
    ESCALATE: False,           # an open escalation exists; a retry re-raises idempotently by dedupe key
    NOT_YOUR_BOOKING: False,   # the driver assignment may change
    ALREADY_BOOKED: False,     # the booking may end
    FACILITY_MISMATCH: False,  # planning may fix the destination
    OLD_BOOKING_STARTED: False,
    IDEMPOTENCY_KEY_REUSED: False,  # not an answer to the request at all
    NOT_ELIGIBLE: False,       # B6: depends on bookings, priorities and the day; a retry re-evaluates
    REASON_REQUIRED: False,    # B6: ops adds the reason and retries
    OK: False,              # read-only search
}


def is_final(outcome: str) -> bool:
    return STORE_RESULT[outcome]


def _enc(value: Any) -> Any:
    if isinstance(value, datetime):
        return {"__dt__": value.isoformat()}
    if isinstance(value, (list, tuple)):
        return [_enc(v) for v in value]
    if isinstance(value, dict):
        return {k: _enc(v) for k, v in value.items()}
    return value


def _dec(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"__dt__"}:
            return datetime.fromisoformat(value["__dt__"])
        return {k: _dec(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_dec(v) for v in value]
    return value


@dataclass(frozen=True)
class WindowOption:
    """A bookable window: >=1 free feasible slot. warnings / needs_manual_approval are those of the slot a
    hold would pin first (lowest dock code)."""
    facility_id: str
    window_start: datetime
    window_end: datetime
    free_slots: int
    warnings: tuple[str, ...] = ()
    needs_manual_approval: bool = False
    slot_count: int = 1  # base slots in the run (window_start .. window_end)
    dock_id: str | None = None  # set only by the ranking helpers (which dock this run is on); not serialised when None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if d.get("dock_id") is None:
            d.pop("dock_id", None)
        return _enc(d)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "WindowOption":
        d = _dec(dict(d))
        d["warnings"] = tuple(d.get("warnings", ()))
        return cls(**d)


@dataclass(frozen=True)
class CapacityResult:
    outcome: str
    shipment_id: str | None = None
    claim_id: str | None = None
    appointment_id: str | None = None
    slot_id: str | None = None
    dock_id: str | None = None
    dock_code: str | None = None
    facility_id: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    expires_at: datetime | None = None
    status: str | None = None  # claim status after the operation
    slot_count: int = 1  # base slots of the booking's run (window_start .. window_end, one dock)
    slot_ids: tuple[str, ...] = ()  # the run's slots in time order (slot_id is the first)
    reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    needs_manual_approval: bool = False
    alternatives: tuple[WindowOption, ...] = ()
    escalation_id: str | None = None
    token: str | None = None
    token_expires_at: datetime | None = None
    impact: dict[str, Any] | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        d = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "alternatives"}
        d["alternatives"] = [a.to_dict() for a in self.alternatives]
        return _enc(d)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CapacityResult":
        d = _dec(dict(d))
        d["alternatives"] = tuple(WindowOption.from_dict(a) for a in d.get("alternatives", []))
        d["reasons"] = tuple(d.get("reasons", ()))
        d["warnings"] = tuple(d.get("warnings", ()))
        d["slot_ids"] = tuple(d.get("slot_ids", ()))
        return cls(**d)

    def as_replay(self) -> "CapacityResult":
        return replace(self, replayed=True)


@dataclass(frozen=True)
class SearchResult:
    outcome: str  # OK | ORDER_NOT_BOOKABLE
    shipment_id: str
    options: tuple[WindowOption, ...] = ()
    reasons: tuple[str, ...] = ()
    eta_point: datetime | None = None
    eta_confidence: str | None = None
