"""Per-client rate limit for tracking-id lookups (B13). Every lookup counts BEFORE the hash lookup, whatever the id.

The count lives in the database (several app tasks) and is serialised per client by an advisory lock, like the
handover sign-in. Only counted (allowed) lookups are stored, so a blocked client recovers as the minute slides on.
Rows hold the client address and a time only: no tracking id, no shipment id.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import Engine, text

from setuhaul.clock import Clock
from setuhaul.config import Settings

WINDOW = timedelta(minutes=1)
RETENTION = timedelta(hours=1)


def allow_lookup(engine: Engine, clock: Clock, settings: Settings, *, client_ip: str) -> bool:
    """True and counted, or False (the caller answers 429)."""
    ip = (client_ip or "unknown")[:64]
    now = clock.now()
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"track-client:{ip}"})
        n = conn.execute(text("SELECT count(*) FROM tracking_lookup_attempts WHERE client_ip = :ip AND attempted_at > :since"),
                         {"ip": ip, "since": now - WINDOW}).scalar_one()
        if n >= settings.tracking_lookup_rate_per_min:
            return False
        conn.execute(text("INSERT INTO tracking_lookup_attempts (client_ip, attempted_at) VALUES (:ip, :now)"),
                     {"ip": ip, "now": now})
        conn.execute(text("DELETE FROM tracking_lookup_attempts WHERE client_ip = :ip AND attempted_at < :old"),
                     {"ip": ip, "old": now - RETENTION})
        return True
