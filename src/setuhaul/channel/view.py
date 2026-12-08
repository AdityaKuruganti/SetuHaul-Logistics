"""Read side of the driver app: the chat messages, the booking card and the quick actions.

Everything is read from the database for the verified session (driver + shipment); nothing here decides or changes a
booking. The card states are plain words, and "confirmed" appears only when the booking row itself is confirmed.
It never reads `audit_log` (carry-forward note from B6) and never shows priority, other loads or other drivers.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import Connection, text

from setuhaul.agent_tools import common as C
from setuhaul.auth.handover import DriverSession
from setuhaul.clock import Clock
from setuhaul import offers as OFF
from setuhaul.config import Settings

# Who wrote each message, in plain words for the driver: the AI, a fixed automatic text, or a person.
SENDER_LABEL = {"DRIVER": "You", "AGENT": "SetuHaul assistant (AI)", "OPERATIONS": "SetuHaul ops (person)",
                "SYSTEM": "SetuHaul (automatic)", "WAREHOUSE": "Facility staff (person)"}
AGENT_FIXED_LABEL = "SetuHaul assistant (automatic)"  # a configured fixed reply, not written by the AI


def fixed_replies(settings) -> frozenset[str]:
    """The configured fixed replies the agent sends as-is (hand-off, failure, too long, takeover)."""
    return frozenset(x.strip() for x in (settings.agent_reply_escalated, settings.agent_reply_escalation_failed,
                                         settings.agent_reply_input_too_long, settings.driver_reply_takeover,
                                         settings.driver_reply_failed, settings.driver_reply_busy))


def _who(sender: str, text_: str, fixed: frozenset[str]) -> str:
    if sender == "AGENT" and (text_ or "").strip() in fixed:
        return AGENT_FIXED_LABEL
    return SENDER_LABEL.get(sender, "SetuHaul")
STATE_WORDS = {
    "NONE": "No booking yet",
    "HELD": "Held for you, not confirmed yet",
    "REQUESTED": "Sent to ops, waiting for confirmation",
    "CONFIRMED": "Confirmed",
    "IN_PROGRESS": "At the dock",
    "COMPLETED": "Completed",
    "CANCELLED": "Cancelled",
    "REJECTED": "Not accepted by ops",
}


@dataclass
class Card:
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


@dataclass
class QuickAction:
    key: str
    label: str
    text: str


@dataclass
class OptionButton(QuickAction):
    n: int = 0


@dataclass
class ChatView:
    thread_id: str | None
    messages: list[dict] = field(default_factory=list)
    takeover: bool = False
    card: Card | None = None
    actions: list[QuickAction] = field(default_factory=list)
    option_buttons: list[OptionButton] = field(default_factory=list)


def thread_for(conn: Connection, ds: DriverSession) -> str | None:
    """The driver's current thread for the session's shipment (None before the first message)."""
    return conn.execute(text(
        "SELECT thread_id FROM chat_threads WHERE driver_id = :d AND shipment_id = :s AND thread_status NOT IN ('RESOLVED','CLOSED') "
        "ORDER BY opened_at DESC, thread_id DESC LIMIT 1"), {"d": ds.driver_id, "s": ds.shipment_id}).scalar_one_or_none()


def thread_owned(conn: Connection, ds: DriverSession, thread_id: str) -> bool:
    """True only for a thread of this driver that is bound to this session's shipment."""
    row = conn.execute(text("SELECT driver_id, shipment_id FROM chat_threads WHERE thread_id = :t"),
                       {"t": thread_id}).mappings().first()
    return row is not None and row["driver_id"] == ds.driver_id and row["shipment_id"] == ds.shipment_id


def messages(conn: Connection, thread_id: str, limit: int = 60, *, fixed: frozenset[str] = frozenset()) -> list[dict]:
    """`fixed`: fixed_replies(settings), so a fixed agent reply is labelled automatic instead of AI."""
    rows = conn.execute(text(
        "SELECT chat_message_id, sender_type, message_text, message_ts FROM chat_messages WHERE thread_id = :t "
        "AND NOT is_duplicate ORDER BY message_ts DESC, (sender_type = 'DRIVER') ASC, chat_message_id DESC LIMIT :n"), {"t": thread_id, "n": limit}).mappings().all()
    return [{"id": r["chat_message_id"], "sender": r["sender_type"], "who": _who(r["sender_type"], r["message_text"], fixed),
             "text": r["message_text"], "ts": r["message_ts"], "mine": r["sender_type"] == "DRIVER"}
            for r in reversed(rows)]


def takeover_on(conn: Connection, thread_id: str | None) -> bool:
    if thread_id is None:
        return False
    return bool(conn.execute(text("SELECT coalesce((SELECT takeover FROM thread_controls WHERE thread_id = :t), false)"),
                             {"t": thread_id}).scalar_one())


def _hm(dt) -> str:
    return "" if dt is None else dt.strftime("%d %b %H:%M")


def booking_card(conn: Connection, settings: Settings, ds: DriverSession) -> Card:
    ship = C.load_shipment(conn, ds.shipment_id)
    if ship is None:
        return Card("NONE", STATE_WORDS["NONE"], ds.shipment_id)
    view, _ = C.current_booking(conn, ship, settings)
    window = None
    arrive_by = _hm(view.arrive_by) or None
    # Window and arrive-by show only once ops has confirmed (HELD / REQUESTED stay in the chat, not on the card).
    if view.state not in ("HELD", "REQUESTED"):
        if view.window_start and view.window_end:
            window = f"{_hm(view.window_start)} to {view.window_end.strftime('%H:%M')}"
    else:
        arrive_by = None
    return Card(view.state, STATE_WORDS.get(view.state, view.state.replace("_", " ").capitalize()), ship.shipment_id,
                ship.order_reference, ship.facility_name, window, arrive_by,
                view.expires_at.strftime("%H:%M") if view.expires_at else None, view.dock_code, ship.status)


def quick_actions(conn: Connection, clock: Clock, settings: Settings, ds: DriverSession, card: Card) -> list[QuickAction]:
    """Menu by the booking's state, from code. Showing an action reserves nothing and confirms nothing."""
    q = settings.driver_quick_actions
    pending_cancel = conn.execute(text(
        "SELECT 1 FROM cancel_confirmations WHERE shipment_id = :s AND actor_ref = :d AND used_at IS NULL AND expires_at > :now LIMIT 1"),
        {"s": ds.shipment_id, "d": ds.driver_id, "now": clock.now()}).first() is not None
    keys = {"NONE": ["delay", "facility", "ops"], "HELD": ["delay", "ops"], "REQUESTED": ["delay", "facility", "ops"],
            "CONFIRMED": ["delay", "reschedule", "cancel", "facility", "ops"],
            "IN_PROGRESS": ["facility", "ops"]}.get(card.state, ["ops"])
    out: list[QuickAction] = []
    if card.state == "HELD" or pending_cancel:
        out.append(QuickAction("yes", "YES", "YES"))
    labels = {"delay": "Report a delay", "reschedule": "Ask to reschedule", "cancel": "Cancel booking",
              "facility": "Facility status", "ops": "Talk to ops"}
    out += [QuickAction(k, labels[k], q[k]) for k in keys if k in q]
    return out


def chat_view(engine_conn: Connection, clock: Clock, settings: Settings, ds: DriverSession,
              thread_id: str | None = None) -> ChatView:
    thread_id = thread_id or thread_for(engine_conn, ds)
    msgs = messages(engine_conn, thread_id, fixed=fixed_replies(settings)) if thread_id else []
    card = booking_card(engine_conn, settings, ds)
    view = ChatView(thread_id, msgs, takeover_on(engine_conn, thread_id), card,
                    quick_actions(engine_conn, clock, settings, ds, card))
    if msgs and msgs[-1]["sender"] == "AGENT":  # only while the offering reply is the latest message
        view.option_buttons = [
            OptionButton(f"opt{o['n']}", OFF.button_label(o["n"], o["dock_code"], o["window_start"], o["window_end"], o["timezone"]),
                         OFF.button_text(o["n"], o["dock_code"], o["window_start"], o["window_end"], o["timezone"]), o["n"])
            for o in OFF.load(engine_conn, msgs[-1]["id"])]
    return view
