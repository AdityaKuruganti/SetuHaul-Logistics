"""Capacity core (B4): holds, bookings, cancels. All booking rules live here.

Two layers: Engine-level operations (own transaction + idempotency) and `*_in_tx` bodies for callers that
compose steps inside their own transaction (see service.py docstring for the locking contract)."""
from setuhaul.capacity.invariants import violations
from setuhaul.capacity.queries import search_windows
from setuhaul.capacity.results import CapacityResult, SearchResult, WindowOption
from setuhaul.capacity.service import (
    DRIVER, OPS, SYSTEM, Actor, Refusal, book_initial, book_initial_in_tx, cancel_booking, cancel_booking_in_tx,
    cancel_for_shipment, cancel_for_shipment_in_tx, complete, complete_in_tx, confirm_booking,
    confirm_booking_in_tx, extend_hold_after_reply, hold_max_total_seconds, expire_hold, expire_hold_in_tx, hold_window, hold_window_in_tx, mark_no_show,
    mark_no_show_in_tx, prepare_cancel, prepare_cancel_in_tx, reassign_booking, reassign_booking_in_tx, ops_cancel_booking, ops_cancel_booking_in_tx,
    reject_booking, reject_booking_in_tx, release_hold, release_hold_in_tx, request_booking,
    request_booking_in_tx, start_unloading, start_unloading_in_tx, undo_complete, undo_complete_in_tx,
    undo_start_unloading, undo_start_unloading_in_tx,
)
from setuhaul.capacity.reschedule import priority_reschedule, priority_reschedule_in_tx  # B6
from setuhaul.capacity.states import ActorNotAllowed, InvalidTransition

__all__ = [n for n in dir() if not n.startswith("_")]
