"""Outbox relay: delivers PENDING outbox rows, each exactly once, and escalates the ones that cannot be delivered.

One outbox row at a time, in its own transaction: `SELECT ... FOR NO KEY UPDATE SKIP LOCKED` takes the next due row
(a parallel relay skips it; NO KEY UPDATE still lets the `notifications` foreign key insert through). For each
recipient not already SENT in `notifications` the channel sends, then the result is recorded in its own short
transaction BEFORE the outbox row is closed, so a crash between send and status update never resends (unique
(outbox_id, channel, recipient_ref); channels are idempotent on their key for the narrow crash window).

Row outcome: every delivery SENT -> DELIVERED. Any failure -> attempts + 1 and `available_at = now + backoff`;
`attempts >= notify_max_attempts` -> DEAD + escalation E7 (event type, channel, attempts; no message text).
A row with nothing to send (stale event, no recipients) is closed DELIVERED with last_error NO_RECIPIENT.

Trace id = shipment_id on every span and usage event. One usage_event per send attempt (failed included): unit
NOTIFICATION_MESSAGE, channel, status; never text or contact details.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import Engine, text

from setuhaul import db
from setuhaul.clock import Clock
from setuhaul.config import Settings, get_settings
from setuhaul.escalations import raise_escalation
from setuhaul.metering import record_usage
from setuhaul.notify.channels import Channel, ChannelError, default_channels
from setuhaul.tracing import start_root_span, start_span

_NEXT_DUE = """
SELECT id, event_type, aggregate_type, aggregate_id, shipment_id, payload, attempts FROM outbox
WHERE status = 'PENDING' AND available_at <= :now ORDER BY available_at, id LIMIT 1
FOR NO KEY UPDATE SKIP LOCKED"""


@dataclass
class RelayReport:
    delivered: int = 0   # outbox rows closed DELIVERED
    sent: int = 0        # messages sent (one per recipient)
    failed: int = 0      # failed send attempts
    retried: int = 0     # rows put back with a backoff
    dead: int = 0        # rows DEAD (escalation E7 raised)
    nothing_to_send: int = 0
    errors: list[str] = field(default_factory=list)  # error types of unexpected failures (never text)


def _token(value: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in "_.:/-") else "_" for ch in value)[:64] or "ERROR"


def _record_attempt(engine: Engine, clock: Clock, *, outbox_id: int, shipment_id: str | None, channel: str,
                    recipient_ref: str, attempt: int, error_code: str | None) -> None:
    """The result of one send attempt, committed on its own (before the outbox row is closed), plus its usage event."""
    status = "FAILED" if error_code else "SENT"
    now = clock.now()
    with db.transaction(engine) as conn:
        conn.execute(text(
            """INSERT INTO notifications (outbox_id, channel, recipient_ref, status, attempt, sent_at, error_code, updated_at)
               VALUES (:o, :c, :r, :st, :a, :sent, :e, :now)
               ON CONFLICT (outbox_id, channel, recipient_ref) DO UPDATE
               SET status = EXCLUDED.status, attempt = EXCLUDED.attempt, sent_at = EXCLUDED.sent_at,
                   error_code = EXCLUDED.error_code, updated_at = EXCLUDED.updated_at
               WHERE notifications.status <> 'SENT'"""),
            {"o": outbox_id, "c": channel, "r": recipient_ref, "st": status, "a": attempt,
             "sent": None if error_code else now, "e": error_code, "now": now})
        record_usage(conn, clock, component="notify", unit="NOTIFICATION_MESSAGE", quantity=1, shipment_id=shipment_id,
                     channel=channel, attributes={"status": status, "retry": attempt - 1})


def _process_one(engine: Engine, clock: Clock, settings: Settings, channels: dict[str, Channel],
                 report: RelayReport) -> bool:
    """Take and settle one due row. False when no row is due (or every due row is locked by another relay)."""
    from setuhaul.notify.routing import plan

    with db.transaction(engine) as conn:
        row = conn.execute(text(_NEXT_DUE), {"now": clock.now()}).mappings().first()
        if row is None:
            return False
        outbox_id, sid, attempt = row["id"], row["shipment_id"], row["attempts"] + 1
        with start_span("notify.deliver", shipment_id=sid, event_type=row["event_type"], attempt=attempt) as span:
            deliveries = plan(conn, settings, row)
            done = {(r.channel, r.recipient_ref) for r in conn.execute(text(
                "SELECT channel, recipient_ref FROM notifications WHERE outbox_id = :o AND status = 'SENT'"),
                {"o": outbox_id}).all()}
            errors: list[tuple[str, str]] = []  # (channel, error code)
            for d in deliveries:
                if (d.channel, d.recipient_ref) in done:
                    continue
                channel = channels.get(d.channel)
                code = None
                with start_span("notify.send", shipment_id=sid, channel=d.channel):
                    try:
                        if channel is None:
                            raise ChannelError("NO_CHANNEL")
                        channel.send(engine, clock, outbox_id=outbox_id, shipment_id=sid, recipient_ref=d.recipient_ref,
                                     message=d.message, idempotency_key=f"notify:{outbox_id}:{d.channel}:{d.recipient_ref}")
                    except ChannelError as exc:
                        code = _token(exc.code)
                    except Exception as exc:  # noqa: BLE001 - a channel crash is a failed delivery, never a relay stop
                        code = _token(type(exc).__name__)
                _record_attempt(engine, clock, outbox_id=outbox_id, shipment_id=sid, channel=d.channel,
                                recipient_ref=d.recipient_ref, attempt=attempt, error_code=code)
                if code:
                    report.failed += 1
                    errors.append((d.channel, code))
                else:
                    report.sent += 1
            now = clock.now()
            if not errors:
                conn.execute(text("UPDATE outbox SET status = 'DELIVERED', delivered_at = :now, attempts = :a, "
                                  "last_error = :e WHERE id = :i"),
                             {"now": now, "a": attempt - 1 if not deliveries else attempt, "i": outbox_id,
                              "e": None if deliveries else "NO_RECIPIENT"})
                report.delivered += 1
                report.nothing_to_send += 0 if deliveries else 1
                span.set_attribute("outcome", "DELIVERED" if deliveries else "NOTHING_TO_SEND")
                return True
            last_error = ",".join(sorted({f"{c}:{e}" for c, e in errors}))[:200]
            if attempt >= settings.notify_max_attempts:
                conn.execute(text("UPDATE outbox SET status = 'DEAD', attempts = :a, last_error = :e WHERE id = :i"),
                             {"a": attempt, "e": last_error, "i": outbox_id})
                raise_escalation(
                    conn, clock, trigger_code="E7", trigger_detail="NOTIFICATION_UNDELIVERABLE", shipment_id=sid,
                    handoff={"summary_code": "NOTIFICATION_UNDELIVERABLE",
                             "facts": {"outbox_id": outbox_id, "event_type": row["event_type"],
                                       "channels": sorted({c for c, _ in errors}), "attempts": attempt}},
                    dedupe_key=f"E7:OUTBOX:{outbox_id}")
                report.dead += 1
                span.set_attribute("outcome", "DEAD")
            else:
                backoff = settings.notify_backoff_s
                delay = backoff[min(attempt - 1, len(backoff) - 1)] if backoff else 0
                conn.execute(text("UPDATE outbox SET attempts = :a, available_at = :at, last_error = :e WHERE id = :i"),
                             {"a": attempt, "at": now + timedelta(seconds=delay), "e": last_error, "i": outbox_id})
                report.retried += 1
                span.set_attribute("outcome", "RETRY")
            return True


def relay_once(engine: Engine, clock: Clock, settings: Settings | None = None, *,
               channels: dict[str, Channel] | None = None) -> RelayReport:
    """One relay pass: up to `notify_batch_size` due rows. Safe to run in parallel with other relays."""
    settings = settings or get_settings()
    channels = channels if channels is not None else default_channels()
    report = RelayReport()
    with start_root_span("relay.pass", kind="relay"):
        for _ in range(settings.notify_batch_size):
            try:
                if not _process_one(engine, clock, settings, channels, report):
                    break
            except Exception as exc:  # noqa: BLE001 - the row stays PENDING (its transaction rolled back); retried next pass
                report.errors.append(type(exc).__name__)
                break
    return report


def run_relay_forever(engine: Engine, settings: Settings | None = None, interval_s: float | None = None,
                      clock: Clock | None = None, max_passes: int | None = None,
                      channels: dict[str, Channel] | None = None) -> int:
    """Loop `relay_once` with the system clock; one channel set for the whole run. Returns the number of passes."""
    import time

    from setuhaul.clock import SystemClock

    settings = settings or get_settings()
    clock = clock or SystemClock()
    channels = channels if channels is not None else default_channels()
    interval = settings.relay_interval_s if interval_s is None else interval_s
    passes = 0
    while max_passes is None or passes < max_passes:
        relay_once(engine, clock, settings, channels=channels)
        passes += 1
        if max_passes is not None and passes >= max_passes:
            break
        time.sleep(interval)
    return passes
