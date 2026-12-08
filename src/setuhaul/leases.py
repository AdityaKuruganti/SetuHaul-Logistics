"""Per-key leases in `chat_turn_leases`: one holder at a time, across processes, without holding a DB connection.

A lease is a row. Acquire and release are short transactions of their own; the (long) turn runs with no connection
checked out. A lease expires on the DATABASE clock (`expires_at`), so a crashed holder is taken over after the TTL; a
live holder renews it from a small heartbeat thread. TTL, wait and poll are configuration. No message text is stored.
"""
from __future__ import annotations

import logging
import random
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import Engine, text

from setuhaul import db

log = logging.getLogger(__name__)


class LeaseBusy(Exception):
    """The lease could not be taken within the wait."""


_TAKE = text(
    "INSERT INTO chat_turn_leases AS l (lease_key, holder, acquired_at, expires_at) "
    "VALUES (:k, :h, clock_timestamp(), clock_timestamp() + make_interval(secs => :ttl)) "
    "ON CONFLICT (lease_key) DO UPDATE SET holder = EXCLUDED.holder, acquired_at = EXCLUDED.acquired_at, "
    "expires_at = EXCLUDED.expires_at WHERE l.expires_at <= clock_timestamp() RETURNING holder")


def try_acquire(engine: Engine, key: str, holder: str, ttl_s: float) -> bool:
    with db.transaction(engine) as conn:
        return conn.execute(_TAKE, {"k": key, "h": holder, "ttl": float(ttl_s)}).first() is not None


def renew(engine: Engine, key: str, holder: str, ttl_s: float) -> bool:
    with db.transaction(engine) as conn:
        return conn.execute(text(
            "UPDATE chat_turn_leases SET expires_at = clock_timestamp() + make_interval(secs => :ttl) "
            "WHERE lease_key = :k AND holder = :h"), {"k": key, "h": holder, "ttl": float(ttl_s)}).rowcount == 1


def release(engine: Engine, key: str, holder: str) -> None:
    with db.transaction(engine) as conn:
        conn.execute(text("DELETE FROM chat_turn_leases WHERE lease_key = :k AND holder = :h"), {"k": key, "h": holder})


def acquire(engine: Engine, key: str, *, ttl_s: float, wait_s: float, poll_ms: int,
            ready=None) -> str:
    """Poll (jittered, growing backoff) until the lease is ours; raise LeaseBusy after `wait_s`.
    `ready(engine) -> bool` is an optional extra gate checked once the lease is held (e.g. earlier messages first);
    when it is False the lease is released and the poll continues."""
    holder = uuid.uuid4().hex
    deadline = time.monotonic() + wait_s
    delay = max(poll_ms, 1) / 1000
    while True:
        if try_acquire(engine, key, holder, ttl_s):
            if ready is None:
                return holder
            try:
                ok = ready(engine)
            except BaseException:
                release(engine, key, holder)
                raise
            if ok:
                return holder
            release(engine, key, holder)
        if time.monotonic() >= deadline:
            raise LeaseBusy(key)
        time.sleep(delay * (0.5 + random.random()))
        delay = min(delay * 1.5, 0.5)


class _Heartbeat:
    def __init__(self, engine: Engine, key: str, holder: str, ttl_s: float):
        self.engine, self.key, self.holder, self.ttl_s = engine, key, holder, ttl_s
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="lease-heartbeat", daemon=True)

    def _run(self) -> None:
        while not self.stop.wait(max(self.ttl_s / 3, 0.05)):
            try:
                if not renew(self.engine, self.key, self.holder, self.ttl_s):
                    log.error("lease %s was lost while its turn was still running", self.key)
                    return
            except Exception:  # noqa: BLE001 - try again next beat; the TTL has slack
                log.warning("lease %s renew failed", self.key, exc_info=True)


@contextmanager
def lease(engine: Engine, key: str, *, ttl_s: float, wait_s: float, poll_ms: int, ready=None) -> Iterator[str]:
    holder = acquire(engine, key, ttl_s=ttl_s, wait_s=wait_s, poll_ms=poll_ms, ready=ready)
    beat = _Heartbeat(engine, key, holder, ttl_s)
    beat.thread.start()
    try:
        yield holder
    finally:
        beat.stop.set()
        try:
            release(engine, key, holder)
        except Exception:  # noqa: BLE001 - never mask the turn's own result; the TTL frees it
            log.error("lease %s release failed; it will expire", key, exc_info=True)
