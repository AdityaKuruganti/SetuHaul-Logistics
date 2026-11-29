"""Tracking id hook for consignee messages (B13 fills it).

`link_for(conn, shipment_id)` returns the order's tracking id text (`TRK-XXXX-XXXX`) or None. The tracking-id table
(`order_tracking_ids`, ids stored hashed) belongs to B13; until it issues ids this returns None and consignee
messages go out without one. B13 calls `set_provider(fn)` (fn(conn, shipment_id) -> str | None) to plug in.
"""
from __future__ import annotations

from typing import Callable

from sqlalchemy import Connection

Provider = Callable[[Connection, str], "str | None"]
_provider: Provider | None = None


def set_provider(fn: Provider | None) -> None:
    global _provider
    _provider = fn


def link_for(conn: Connection, shipment_id: str) -> str | None:
    return _provider(conn, shipment_id) if _provider is not None else None
