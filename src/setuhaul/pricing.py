"""Price lookup from the versioned price_book. No prices in code."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Connection, text


def price_for(
    conn: Connection,
    unit: str,
    at: datetime,
    provider: str | None = None,
    model: str | None = None,
    channel: str | None = None,
) -> dict[str, Any] | None:
    """Return the price_book row effective at `at` for the exact (unit, provider, model, channel), or None."""
    row = conn.execute(
        text(
            """
            SELECT * FROM price_book
            WHERE unit = :unit
              AND coalesce(provider, '') = coalesce(CAST(:provider AS text), '')
              AND coalesce(model, '') = coalesce(CAST(:model AS text), '')
              AND coalesce(channel, '') = coalesce(CAST(:channel AS text), '')
              AND effective_from <= :at
              AND (effective_to IS NULL OR :at < effective_to)
            """
        ),
        {"unit": unit, "provider": provider, "model": model, "channel": channel, "at": at},
    ).mappings().first()
    return dict(row) if row else None
