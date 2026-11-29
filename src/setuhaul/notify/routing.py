"""Routing table: outbox event type -> who is told what. Plain code, no LLM.

Every message is built from the CURRENT database state (the claim row, the facility, the order), never from the
outbox payload's text, and only for a state ops has already decided: a booking is "confirmed" in a message only
when its claim row is CONFIRMED / IN_PROGRESS. A stale event (the booking has changed since) plans nothing.

Event types not in ROUTES are internal (HOLD_CREATED, SLOT_FREED, BOOKING_RELEASED_FOR_MOVE, OPS_ALERT_*, ...):
`ledger.write_outbox` does not enqueue them (Q12). This module imports no other setuhaul module that writes the
outbox, so the ledger can import ROUTED_EVENTS without a cycle.

Consignee messages: confirmed windows only; never driver, truck, priority, chat, escalations or other customers.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

DRIVER_CHAT = "driver_chat"
CONSIGNEE_EMAIL = "consignee_email"
CONFIRMED_STATES = ("CONFIRMED", "IN_PROGRESS")


@dataclass(frozen=True)
class Message:
    subject: str
    text: str
    existing_message_id: str | None = None  # DRIVER_REPLY: the agent's reply is already in the thread


@dataclass(frozen=True)
class Delivery:
    channel: str
    recipient_ref: str
    message: Message


# ---------------------------------------------------------------------------------------------- state lookups

def _booking(conn: Connection, claim_id: str | None) -> dict | None:
    """The whole run of the booking `claim_id` (its primary claim id): status, facility, dock, window start..end."""
    if not claim_id:
        return None
    row = conn.execute(text(
        """SELECT p.status, p.shipment_id, f.facility_name, f.timezone, d.dock_code,
                  (SELECT min(r.window_start) FROM capacity_claims r WHERE r.booking_ref = p.booking_ref AND r.status = p.status) AS ws,
                  (SELECT max(r.window_end) FROM capacity_claims r WHERE r.booking_ref = p.booking_ref AND r.status = p.status) AS we
           FROM capacity_claims p JOIN facilities f ON f.facility_id = p.facility_id
           JOIN appointment_slots s ON s.slot_id = p.slot_id JOIN docks d ON d.dock_id = s.dock_id
           WHERE p.claim_id = CAST(:c AS uuid) AND p.run_index = 0"""), {"c": str(claim_id)}).mappings().first()
    return dict(row) if row else None


def _fmt(dt: datetime, tz: str) -> str:
    return dt.astimezone(ZoneInfo(tz)).strftime("%d %b %H:%M")


def _hm(dt: datetime, tz: str) -> str:
    return dt.astimezone(ZoneInfo(tz)).strftime("%H:%M")


def _window(b: Mapping[str, Any]) -> str:
    return f"{_fmt(b['ws'], b['timezone'])} to {_hm(b['we'], b['timezone'])}"


def _shipment(conn: Connection, shipment_id: str | None) -> dict | None:
    if not shipment_id:
        return None
    row = conn.execute(text(
        "SELECT shipment_id, driver_id, customer_name, order_reference FROM shipments WHERE shipment_id = :s"),
        {"s": shipment_id}).mappings().first()
    return dict(row) if row else None


def _consignee_users(conn: Connection, customer_name: str) -> list[str]:
    rows = conn.execute(text(
        "SELECT u.id FROM customer_users u JOIN customer_accounts a ON a.customer_account_id = u.customer_account_id "
        "WHERE a.customer_name = :n AND u.active_flag ORDER BY u.id"), {"n": customer_name}).scalars().all()
    return [f"cu:{i}" for i in rows]


# ---------------------------------------------------------------------------------------------- builders
# Each builder(conn, settings, row, ship) -> Message | None (None = nothing to say: stale or incomplete event).

def _driver_confirmed(conn, settings, row, ship):
    b = _booking(conn, row["payload"].get("claim_id"))
    if not b or b["status"] not in CONFIRMED_STATES:
        return None
    arrive = b["ws"] - timedelta(minutes=settings.arrive_by_buffer_min)
    return Message("Slot confirmed",
                   f"Ops has confirmed your unloading slot at {b['facility_name']}, dock {b['dock_code']}, "
                   f"{_window(b)}. Please be at the gate by {_hm(arrive, b['timezone'])}.")


def _driver_moved(conn, settings, row, ship):
    b = _booking(conn, row["payload"].get("claim_id"))
    if not b or b["status"] not in CONFIRMED_STATES:
        return None
    arrive = b["ws"] - timedelta(minutes=settings.arrive_by_buffer_min)
    return Message("Slot changed",
                   f"Your unloading slot was moved. Your new confirmed slot is at {b['facility_name']}, dock "
                   f"{b['dock_code']}, {_window(b)}. Please be at the gate by {_hm(arrive, b['timezone'])}.")


def _driver_requested(conn, settings, row, ship):
    b = _booking(conn, row["payload"].get("claim_id"))
    if not b or b["status"] != "REQUESTED":
        return None
    return Message("Request sent to ops",
                   f"Your request for {b['facility_name']}, {_window(b)} was sent to ops. It is NOT confirmed yet. "
                   f"We will message you when ops decides.")


def _driver_waitlist_offer(conn, settings, row, ship):
    if not str(row["aggregate_id"]).isdigit():
        return None
    e = conn.execute(text(
        "SELECT w.status, w.offer_expires_at, w.window_start, w.window_end, f.facility_name, f.timezone "
        "FROM waitlist_entries w JOIN facilities f ON f.facility_id = w.facility_id WHERE w.id = :i"),
        {"i": int(row["aggregate_id"])}).mappings().first()
    if not e or e["status"] != "OFFERED":
        return None
    b = {"ws": e["window_start"], "we": e["window_end"], "timezone": e["timezone"]}
    until = f" Reply by {_hm(e['offer_expires_at'], e['timezone'])}." if e["offer_expires_at"] else ""
    return Message("A window opened up",
                   f"A window opened at {e['facility_name']}, {_window(b)}.{until} Picking it only asks ops; "
                   f"it is not confirmed until ops confirms.")


def _static(subject: str, body: str):
    return lambda conn, settings, row, ship: Message(subject, body)


def _driver_send_to_dock(conn, settings, row, ship):
    dock = str(row["payload"].get("dock_code") or "").strip()
    return Message("Go to dock", f"Please proceed to dock {dock}." if dock else "Please proceed to your dock.")


def _consignee_confirmed(conn, settings, row, ship):
    b = _booking(conn, row["payload"].get("claim_id"))
    if not b or b["status"] not in CONFIRMED_STATES:
        return None
    return Message("Delivery window confirmed",
                   f"The delivery window for order {ship['order_reference']} is confirmed: {b['facility_name']}, "
                   f"{_window(b)}.")


def _consignee_moved(conn, settings, row, ship):
    b = _booking(conn, row["payload"].get("claim_id"))
    if not b or b["status"] not in CONFIRMED_STATES:
        return None
    return Message("Delivery window rescheduled",
                   f"The delivery window for order {ship['order_reference']} was rescheduled by the facility. "
                   f"New confirmed window: {b['facility_name']}, {_window(b)}.")


def _consignee_cancelled(conn, settings, row, ship):
    return Message("Order cancelled", f"Order {ship['order_reference']} was cancelled.")


def _consignee_delivered(conn, settings, row, ship):
    return Message("Delivered", f"Order {ship['order_reference']} has been unloaded and delivered.")


def _driver_reply(conn, settings, row, ship):
    mid = row["payload"].get("chat_message_id")
    return Message("Reply", "", existing_message_id=str(mid)) if mid else None


Builder = Callable[..., "Message | None"]
# event_type -> (driver builder, consignee builder)
ROUTES: dict[str, tuple[Builder | None, Builder | None]] = {
    "BOOKING_CONFIRMED": (_driver_confirmed, _consignee_confirmed),
    "BOOKING_MOVED": (_driver_moved, _consignee_moved),
    "BOOKING_REQUESTED": (_driver_requested, None),
    "WAITLIST_OFFER": (_driver_waitlist_offer, None),
    "WAITLIST_OFFER_LOST": (_static("Window no longer available",
                                    "The window offered to you is no longer available. You keep your place in line."), None),
    "CANCEL_PROMPT_EXPIRED": (_static("Cancel request expired",
                                      "The cancel request timed out. Your booking is unchanged."), None),
    "NO_SHOW": (_static("Booking released",
                        "Your booking was released because the truck did not arrive in time. Message us here to "
                        "book a new slot."), None),
    "DRIVER_SEND_TO_DOCK": (_driver_send_to_dock, None),
    "DRIVER_UNLOAD_DONE": (_static("Unloading finished", "Unloading is finished. Thank you."), _consignee_delivered),
    "DRIVER_REPLY": (_driver_reply, None),
    "ORDER_CANCELLED": (None, _consignee_cancelled),
}
ROUTED_EVENTS = frozenset(ROUTES)


def plan(conn: Connection, settings, row: Mapping[str, Any]) -> list[Delivery]:
    """The deliveries for one outbox row (possibly none). `row` has id, event_type, shipment_id, aggregate_id, payload."""
    route = ROUTES.get(row["event_type"])
    if route is None:
        return []
    driver_b, consignee_b = route
    ship = _shipment(conn, row["shipment_id"])
    if ship is None:
        return []
    out: list[Delivery] = []
    if driver_b is not None and ship["driver_id"]:
        msg = driver_b(conn, settings, row, ship)
        if msg is not None:
            out.append(Delivery(DRIVER_CHAT, f"driver:{ship['driver_id']}", msg))
    if consignee_b is not None:
        msg = consignee_b(conn, settings, row, ship)
        if msg is not None:
            from setuhaul.notify.tracking import link_for
            users = _consignee_users(conn, ship["customer_name"])
            if users:
                tid = link_for(conn, ship["shipment_id"])
                body = msg.text + (f" Track it with tracking id {tid}." if tid else "")
                msg = Message(msg.subject, body)
                out.extend(Delivery(CONSIGNEE_EMAIL, u, msg) for u in users)
    return out
