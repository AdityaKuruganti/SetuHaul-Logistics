"""Usage metering: one usage_events row per call, in the caller's transaction.

No message text or personal data: every string is a short token (no spaces, no @), attribute
keys are allow-listed, and numbers must be finite.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping

from sqlalchemy import Connection, text

from setuhaul.clock import Clock

ALLOWED_ATTRIBUTE_KEYS = frozenset({"graph_run_id", "node", "tool", "status", "retry", "request_id", "span_id", "finish_reason"})
TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")


def _token(name: str, value: str | None) -> None:
    if value is None:
        return
    if not isinstance(value, str) or not TOKEN_RE.fullmatch(value):
        raise ValueError(f"{name} must match {TOKEN_RE.pattern} (no free text or personal data)")


def _finite(name: str, value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be finite")


def _validate_attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    attributes = dict(attributes or {})
    for key, value in attributes.items():
        if key not in ALLOWED_ATTRIBUTE_KEYS:
            raise ValueError(f"usage attribute {key!r} is not allowed")
        if isinstance(value, str):
            _token(f"attribute {key}", value)
        elif isinstance(value, bool) or value is None:
            pass
        elif isinstance(value, (int, float)):
            _finite(f"attribute {key}", value)
        else:
            raise ValueError(f"usage attribute {key!r} must be a short token or a number")
    return attributes


def _current_ids() -> tuple[str | None, str | None]:
    """(request_id, span_id) of the current recording span; (None, None) outside a request. Invalid values are dropped."""
    from opentelemetry import trace

    span = trace.get_current_span()
    ctx = span.get_span_context()
    if not ctx.is_valid:
        return None, None
    rid = (getattr(span, "attributes", None) or {}).get("request_id")
    rid = rid if isinstance(rid, str) and TOKEN_RE.fullmatch(rid) else None
    return rid, f"{ctx.span_id:016x}"


def record_usage(
    conn: Connection,
    clock: Clock,
    *,
    component: str,
    unit: str,
    quantity: float | int,
    shipment_id: str | None = None,
    thread_id: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    channel: str | None = None,
    attributes: Mapping[str, Any] | None = None,
    request_id: str | None = None,
    span_id: str | None = None,
) -> int:
    """request_id / span_id default to the CURRENT span's request id and span id, so cost attaches to the exact
    request and span without every caller passing them."""
    if request_id is None or span_id is None:
        cur_request, cur_span = _current_ids()
        request_id = request_id if request_id is not None else cur_request
        span_id = span_id if span_id is not None else cur_span
    for name, value in (("component", component), ("unit", unit), ("shipment_id", shipment_id),
                        ("thread_id", thread_id), ("provider", provider), ("model", model),
                        ("channel", channel), ("request_id", request_id), ("span_id", span_id)):
        _token(name, value)
    _finite("quantity", quantity)
    attrs = _validate_attributes(attributes)
    row = conn.execute(
        text(
            """
            INSERT INTO usage_events (occurred_at, shipment_id, thread_id, component, unit, quantity,
                                      provider, model, channel, attributes, request_id, span_id)
            VALUES (:occurred_at, :shipment_id, :thread_id, :component, :unit, :quantity,
                    :provider, :model, :channel, CAST(:attributes AS jsonb), :request_id, :span_id)
            RETURNING id
            """
        ),
        {
            "occurred_at": clock.now(),
            "shipment_id": shipment_id,
            "thread_id": thread_id,
            "component": component,
            "unit": unit,
            "quantity": quantity,
            "provider": provider,
            "model": model,
            "channel": channel,
            "attributes": json.dumps(attrs),
            "request_id": request_id,
            "span_id": span_id,
        },
    ).one()
    return row[0]
