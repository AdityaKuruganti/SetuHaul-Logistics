"""One tracking-id lookup (B13), shared by the JSON endpoint and the legacy HTML page. Transport-free: it returns a
status and the journey. 429 comes before any hash lookup; 404 for every kind of bad id (unknown, malformed, revoked,
expired are indistinguishable); the only writes are the rate-limit counter and one usage row (no id, no personal data)."""
from __future__ import annotations

from sqlalchemy import Engine

from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.metering import record_usage
from setuhaul.portal import ratelimit, tracking
from setuhaul.portal.read import order_for_tracking
from setuhaul.tracing import start_span


def lookup(engine: Engine, clock: Clock, settings: Settings, code: str | None, client_ip: str) -> tuple[int, dict | None]:
    """(status, journey): 429 rate limited, 404 not found, 200 with the customer-safe journey."""
    if not ratelimit.allow_lookup(engine, clock, settings, client_ip=client_ip):
        return 429, None
    with engine.connect() as conn:
        sid = tracking.resolve(conn, code, clock, settings)
        if sid is None:
            return 404, None
        with start_span("portal.view", shipment_id=sid):
            journey = order_for_tracking(conn, sid, clock.now())
    if journey is None:
        return 404, None
    with engine.begin() as conn:
        record_usage(conn, clock, component="portal", unit="portal_view", quantity=1, shipment_id=sid)
    return 200, journey
