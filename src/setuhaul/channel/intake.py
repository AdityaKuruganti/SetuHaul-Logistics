"""Driver message intake: validate, de-duplicate, rate limit, run the turn one message at a time per thread.

* De-duplication lives in `message_intake` (UNIQUE message_id, derived from driver + client message id). A repeat of a
  finished message returns the stored reply and runs nothing. `chat_messages` has no unique index (seed duplicates).
* Order: a message waits for the thread's lease (bounded by `thread_lock_wait_s`) and for every earlier,
  unfinished message of the thread, so messages run in `intake_id` order.
* No database connection is held while the graph (and so the LLM) runs; the thread lock is a lease row
  (`chat_turn_leases`, see `setuhaul.leases`) taken and released in short transactions and renewed by a heartbeat.
* No booking logic here: the turn is `run(driver_id=, thread_id=, text_in=, message_id=)` from `agent.build_runner`.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from sqlalchemy import Engine
from sqlalchemy import exc as sa_exc
from sqlalchemy import text as sql

from setuhaul import db, leases
from setuhaul.channel.orchestrator import resolve_thread
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.metering import record_usage
from setuhaul.tracing import start_span

log = logging.getLogger(__name__)

CLIENT_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
STATUS_HTTP = {"OK": 200, "REPLAYED": 200, "INVALID": 400, "TOO_LONG": 413, "RATE_LIMITED": 429, "BUSY": 503,
               "FAILED": 502}


@dataclass(frozen=True)
class IntakeResult:
    status: str  # OK | REPLAYED | INVALID | TOO_LONG | RATE_LIMITED | BUSY | FAILED
    reply: str | None = None
    outcome: str | None = None  # the graph outcome (REPLIED, ESCALATED, TAKEOVER_FORWARDED, ...)
    message_id: str | None = None
    thread_id: str | None = None
    shipment_id: str | None = None
    detail: str | None = None

    @property
    def http_status(self) -> int:
        return STATUS_HTTP.get(self.status, 500)


def message_id_for(driver_id: str, client_message_id: str, shipment_id: str | None = None) -> str:
    """Scoped to the driver AND the shipment: the same client id on another load is a different message."""
    key = "\x1f".join((driver_id, shipment_id or "-", client_message_id))
    return "MSG-D-" + hashlib.sha256(key.encode()).hexdigest()[:32]


def _row(engine: Engine, message_id: str):
    with engine.connect() as conn:
        return conn.execute(sql(
            "SELECT i.intake_id, i.thread_id, i.status, r.message_text AS reply FROM message_intake i "
            "LEFT JOIN chat_messages r ON r.chat_message_id = i.reply_message_id WHERE i.message_id = :m"),
            {"m": message_id}).mappings().first()


def _replay(row, message_id: str, shipment_id: str | None) -> IntakeResult:
    return IntakeResult("REPLAYED", row["reply"], "REPLAYED", message_id, row["thread_id"], shipment_id)


def _set_status(engine: Engine, clock: Clock, message_id: str, status: str, reply_message_id: str | None = None,
                *, only_from: tuple[str, ...] | None = None) -> None:
    """`only_from` makes the change conditional on the current status (a redelivery must not regress a DONE row)."""
    with db.transaction(engine) as conn:
        conn.execute(sql("UPDATE message_intake SET status = :st, updated_at = :now, "
                          "reply_message_id = COALESCE(:r, reply_message_id), "
                          "chat_message_id = CASE WHEN :st = 'DONE' THEN message_id ELSE chat_message_id END "
                          "WHERE message_id = :m AND (:any OR status = ANY(:from))"),
                     {"st": status, "now": clock.now(), "r": reply_message_id, "m": message_id,
                      "any": only_from is None, "from": list(only_from or ())})


class _Held:
    """The thread lease this process holds (a row, not a connection) and its heartbeat."""

    def __init__(self, engine: Engine, key: str, holder: str, beat):
        self.engine, self.key, self.holder, self.beat = engine, key, holder, beat


def _acquire(engine: Engine, settings: Settings, thread_id: str, intake_id: int, now) -> Any | None:
    """The thread lease once no earlier message of the thread is still unfinished; None on timeout. Only short
    transactions: no connection is held while the turn runs."""
    key = f"thread:{thread_id}"
    stale = now - timedelta(seconds=settings.intake_stale_s)

    def no_earlier(eng) -> bool:
        with eng.connect() as c:
            return c.execute(sql(
                "SELECT 1 FROM message_intake WHERE thread_id = :t AND intake_id < :i "
                "AND status IN ('RECEIVED','PROCESSING') AND updated_at > :stale LIMIT 1"),
                {"t": thread_id, "i": intake_id, "stale": stale}).first() is None

    try:
        holder = leases.acquire(engine, key, ttl_s=settings.chat_turn_lease_seconds, wait_s=settings.thread_lock_wait_s,
                                poll_ms=settings.thread_lock_poll_ms, ready=no_earlier)
    except leases.LeaseBusy:
        return None
    beat = leases._Heartbeat(engine, key, holder, settings.chat_turn_lease_seconds)
    beat.thread.start()
    return _Held(engine, key, holder, beat)


def _release(lock: _Held, thread_id: str) -> None:
    lock.beat.stop.set()
    try:
        leases.release(lock.engine, lock.key, lock.holder)
    except Exception:  # noqa: BLE001 - the TTL frees it; never mask the turn's own result
        log.error("thread lease release failed (thread %s); it will expire", thread_id, exc_info=True)


def submit(engine: Engine, clock: Clock, settings: Settings, run: Callable[..., Any], *, driver_id: str,
           client_message_id: str, text: str, shipment_id: str | None = None,
           request_id: str | None = None) -> IntakeResult:
    """One driver message in, one reply out. `shipment_id` is the verified shipment of the session (or None)."""
    body = text or ""
    if not CLIENT_ID_RE.fullmatch(client_message_id or "") or not body.strip():
        return IntakeResult("INVALID", detail="EMPTY_OR_BAD_MESSAGE")
    if len(body) > settings.max_driver_message_chars:
        return IntakeResult("TOO_LONG", detail="MESSAGE_TOO_LONG")
    message_id = message_id_for(driver_id, client_message_id, shipment_id)
    thread_id = resolve_thread(engine, clock, driver_id=driver_id, shipment_id=shipment_id)
    with start_span("channel.intake", shipment_id=shipment_id, thread_id=thread_id):
        existing = _row(engine, message_id)
        if existing is not None and existing["status"] == "DONE":
            return _replay(existing, message_id, shipment_id)
        if existing is None:
            with db.transaction(engine) as conn:
                conn.execute(sql("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"rate:{driver_id}"})
                recent = conn.execute(
                    sql("SELECT count(*) FROM message_intake WHERE driver_id = :d AND received_at > :since"),
                    {"d": driver_id, "since": clock.now() - timedelta(minutes=1)}).scalar_one()
                if recent >= settings.driver_msg_rate_per_min:
                    return IntakeResult("RATE_LIMITED", thread_id=thread_id, shipment_id=shipment_id,
                                        detail="TOO_MANY_MESSAGES")
                conn.execute(sql(
                    "INSERT INTO message_intake (message_id, thread_id, driver_id, client_message_id, status, received_at, "
                    "updated_at) VALUES (:m, :t, :d, :c, 'RECEIVED', :now, :now) ON CONFLICT (message_id) DO NOTHING"),
                    {"m": message_id, "t": thread_id, "d": driver_id, "c": client_message_id, "now": clock.now()})
            existing = _row(engine, message_id)
            if existing["status"] == "DONE":  # a parallel redelivery finished first
                return _replay(existing, message_id, shipment_id)
        thread_id = existing["thread_id"]
        _set_status(engine, clock, message_id, "RECEIVED", only_from=("FAILED", "RECEIVED"))  # a FAILED redelivery is queued again
        lock = _acquire(engine, settings, thread_id, existing["intake_id"], clock.now())
        if lock is None:
            return IntakeResult("BUSY", reply=settings.driver_reply_busy, message_id=message_id, thread_id=thread_id,
                                shipment_id=shipment_id)
        try:
            again = _row(engine, message_id)  # a redelivery may have been finished while we waited
            if again["status"] == "DONE":
                return _replay(again, message_id, shipment_id)
            _set_status(engine, clock, message_id, "PROCESSING")
            try:
                res = run(driver_id=driver_id, thread_id=thread_id, text_in=body, message_id=message_id,
                          request_id=request_id)
            except leases.LeaseBusy:  # another run of this conversation is still going: same outcome as an intake wait
                _set_status(engine, clock, message_id, "RECEIVED")
                return IntakeResult("BUSY", reply=settings.driver_reply_busy, message_id=message_id, thread_id=thread_id,
                                    shipment_id=shipment_id)
            except sa_exc.TimeoutError:  # DB pool exhausted: let the API answer 503 + Retry-After; a redelivery is queued again
                log.error("driver turn: database pool exhausted (thread %s)", thread_id)
                try:
                    _set_status(engine, clock, message_id, "RECEIVED")
                except Exception:  # noqa: BLE001
                    pass
                raise
            except Exception:  # noqa: BLE001 - the driver gets a plain retry message; the cause is in the logs/spans
                log.exception("driver turn failed (thread %s)", thread_id)
                _set_status(engine, clock, message_id, "FAILED")
                return IntakeResult("FAILED", reply=settings.driver_reply_failed, message_id=message_id,
                                    thread_id=thread_id, shipment_id=shipment_id)
            with engine.connect() as conn:
                reply_id = conn.execute(sql(
                    "SELECT chat_message_id FROM chat_messages WHERE thread_id = :t AND sender_type = 'AGENT' "
                    "AND external_message_id = :e"), {"t": thread_id, "e": f"reply-to:{message_id}"}).scalar_one_or_none()
            _set_status(engine, clock, message_id, "DONE", reply_id)
        finally:
            _release(lock, thread_id)
        _meter(engine, clock, res.shipment_id or shipment_id, thread_id, res.outcome)
        return IntakeResult("REPLAYED" if res.replayed else "OK", res.reply, res.outcome, message_id, thread_id,
                            res.shipment_id or shipment_id)


def _meter(engine: Engine, clock: Clock, shipment_id: str | None, thread_id: str, outcome: str | None) -> None:
    status = re.sub(r"[^A-Za-z0-9_.:/-]", "_", outcome or "UNKNOWN")[:64]
    try:
        with db.transaction(engine) as conn:
            record_usage(conn, clock, component="channel", unit="API_CALL", quantity=1, shipment_id=shipment_id,
                         thread_id=thread_id, channel="driver_app", attributes={"status": status})
    except Exception:  # noqa: BLE001 - metering never breaks a reply
        log.warning("channel metering failed", exc_info=True)
