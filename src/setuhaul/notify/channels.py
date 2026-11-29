"""Delivery channels. `send` returns when the message is delivered and raises when it is not; it must be idempotent
on `idempotency_key` (the relay may call it again after a crash between the send and the status update).

* DriverChatChannel (real): writes a SYSTEM message into the driver's chat thread for the shipment (the thread is
  created when the driver has none yet). The driver app reads the thread, so the message appears there.
* FakeEmailChannel (fake): records the message in memory (`.sent`); no real email is sent (SES is cut from the
  minimal scope). The record is for tests and local runs, never persisted, never logged.
* FailingChannel: raises on demand (tests).
"""
from __future__ import annotations

import threading
import uuid
from typing import Protocol

from sqlalchemy import Engine, text

from setuhaul import db
from setuhaul.clock import Clock
from setuhaul.notify.routing import CONSIGNEE_EMAIL, DRIVER_CHAT, Message


class ChannelError(Exception):
    """A delivery failure. `code` is a short token (stored as error_code); never put message text in it."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Channel(Protocol):
    name: str

    def send(self, engine: Engine, clock: Clock, *, outbox_id: int, shipment_id: str | None, recipient_ref: str,
             message: Message, idempotency_key: str) -> None: ...


class DriverChatChannel:
    name = DRIVER_CHAT

    def send(self, engine, clock, *, outbox_id, shipment_id, recipient_ref, message, idempotency_key) -> None:
        driver_id = recipient_ref.removeprefix("driver:")
        with db.transaction(engine) as conn:
            if message.existing_message_id is not None:  # the agent's reply is already in the thread
                found = conn.execute(text("SELECT 1 FROM chat_messages WHERE chat_message_id = :m"),
                                     {"m": message.existing_message_id}).first()
                if found is None:
                    raise ChannelError("CHAT_MESSAGE_MISSING")
                return
            if conn.execute(text("SELECT 1 FROM chat_messages WHERE external_message_id = :k AND sender_type = 'SYSTEM'"),
                            {"k": idempotency_key}).first():
                return  # already written by an earlier pass that crashed before recording SENT
            # one thread per (driver, shipment): serialise the find-or-create so parallel relays cannot make two
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"notify-thread:{driver_id}:{shipment_id}"})
            thread = conn.execute(text(
                "SELECT thread_id FROM chat_threads WHERE driver_id = :d AND shipment_id IS NOT DISTINCT FROM :s "
                "AND thread_status NOT IN ('RESOLVED','CLOSED') ORDER BY opened_at DESC, thread_id DESC LIMIT 1"),
                {"d": driver_id, "s": shipment_id}).scalar_one_or_none()
            if thread is None:
                thread = f"THR-{uuid.uuid4().hex[:16]}"
                conn.execute(text("INSERT INTO chat_threads (thread_id, driver_id, shipment_id, opened_at, thread_status, "
                                  "thread_intent) VALUES (:t, :d, :s, :now, 'OPEN', 'UNKNOWN')"),
                             {"t": thread, "d": driver_id, "s": shipment_id, "now": clock.now()})
            conn.execute(text(
                "INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, sender_reference, message_text, "
                "message_ts, external_message_id) VALUES (:m, :t, 'SYSTEM', 'setuhaul-notify', :txt, :now, :k)"),
                {"m": f"MSG-N-{uuid.uuid4().hex}", "t": thread, "txt": message.text, "now": clock.now(),
                 "k": idempotency_key})


class FakeEmailChannel:
    """Records what a real email sender would send. Thread-safe; `.sent` holds (outbox_id, recipient_ref, subject, text)."""
    name = CONSIGNEE_EMAIL

    def __init__(self) -> None:
        self.sent: list[tuple[int, str, str, str]] = []
        self._keys: set[str] = set()
        self._lock = threading.Lock()

    def send(self, engine, clock, *, outbox_id, shipment_id, recipient_ref, message, idempotency_key) -> None:
        with self._lock:
            if idempotency_key in self._keys:
                return
            self._keys.add(idempotency_key)
            self.sent.append((outbox_id, recipient_ref, message.subject, message.text))


class FailingChannel:
    """Wraps a channel and fails the first `failures` sends (all of them when None) with ChannelError(code)."""

    def __init__(self, inner: Channel, *, failures: int | None = None, code: str = "FORCED_FAILURE") -> None:
        self.inner, self.name, self.code = inner, inner.name, code
        self.remaining = failures
        self.calls = 0
        self._lock = threading.Lock()

    def send(self, engine, clock, **kw) -> None:
        with self._lock:
            self.calls += 1
            fail = self.remaining is None or self.remaining > 0
            if fail and self.remaining is not None:
                self.remaining -= 1
        if fail:
            raise ChannelError(self.code)
        self.inner.send(engine, clock, **kw)


def default_channels() -> dict[str, Channel]:
    return {DRIVER_CHAT: DriverChatChannel(), CONSIGNEE_EMAIL: FakeEmailChannel()}
