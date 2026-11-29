"""DB span exporter: finished OpenTelemetry spans -> `trace_spans` rows.

Stored attributes are an allow-list of short tokens and numbers (same token rule as metering): no SQL text, no
message text, no names or phone numbers. Anything else is dropped silently (tracing must never break a request).
`self_ms` of a span = its duration minus the durations of its children; it is recomputed whenever a child lands,
so it is exact regardless of the order spans finish in. The exporter never raises.
"""
from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Sequence

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import StatusCode
from sqlalchemy import Engine, text

log = logging.getLogger(__name__)
# True while this thread/context is inside an export: the exporter's own SQL must not create spans (recursion).
EXPORTING: ContextVar[bool] = ContextVar("setuhaul_exporting", default=False)

TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
ROUTE_RE = re.compile(r"^/[A-Za-z0-9_./{}:-]{0,199}$")  # a route TEMPLATE (`/api/ops/bookings/{claim_id}/confirm`)
ALLOWED_ATTRIBUTE_KEYS = frozenset({
    "http.method", "http.route", "http.status_code", "latency_ms", "actor_role", "outcome", "traceparent", "job",
    "step", "role", "node", "tool", "status", "retry", "graph_run_id", "finish_reason", "provider", "model",
    "channel", "input_tokens", "output_tokens", "guard_outcome", "guardrail_intervened", "trigger_code",
    "facility_id", "days", "actor_type", "error", "db.statement_type", "event_type", "attempts", "count",
    "source", "unit", "reason_code", "escalation_id", "alert_type", "message_count", "slot_count", "error_type",
    "operation", "duration_ms",
})
CATEGORIES = ("app", "db", "llm", "tool", "wait")
CATEGORY_BY_COMPONENT = {"db": "db", "llm": "llm", "agent_tool": "tool", "tool": "tool", "wait": "wait"}


def clean_attributes(attrs: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in attrs.items():
        if key not in ALLOWED_ATTRIBUTE_KEYS:
            continue
        if isinstance(value, bool):
            out[key] = value
        elif isinstance(value, (int, float)):
            if value == value and abs(value) != float("inf"):
                out[key] = value
        elif isinstance(value, str) and (ROUTE_RE.fullmatch(value) if key == "http.route" else TOKEN_RE.fullmatch(value)):
            out[key] = value
    return out


def _token(value: Any, default: str | None = None) -> str | None:
    return value if isinstance(value, str) and TOKEN_RE.fullmatch(value) else default


def category_of(attrs: dict[str, Any], component: str) -> str:
    cat = attrs.get("category")
    if cat in CATEGORIES:
        return cat
    return CATEGORY_BY_COMPONENT.get(component, "app")


def span_to_row(span: ReadableSpan) -> dict[str, Any] | None:
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid or span.start_time is None or span.end_time is None:
        return None
    attrs = dict(span.attributes or {})
    name = span.name if isinstance(span.name, str) else "span"
    head, _, rest = name.partition(".")
    component = _token(attrs.get("component"), _token(head, "app"))
    operation = _token(attrs.get("operation"), _token(rest or head, "span"))
    error_type = None
    status = "OK"
    if span.status.status_code == StatusCode.ERROR or attrs.get("error") is True:
        status = "ERROR"
    for event in span.events or ():
        if event.name == "exception":
            status = "ERROR"
            error_type = _token((event.attributes or {}).get("exception.type"), "Exception")
    if attrs.get("outcome") == "ERROR":
        status = "ERROR"
        error_type = error_type or _token(attrs.get("error_type"), None)
    duration_ms = Decimal(span.end_time - span.start_time) / Decimal(1_000_000)
    return {
        "trace_id": f"{ctx.trace_id:032x}",
        "span_id": f"{ctx.span_id:016x}",
        # B16: a remote parent (the browser's traceparent) is not a stored span: the request is still a root
        "parent_span_id": f"{span.parent.span_id:016x}" if span.parent is not None and not span.parent.is_remote else None,
        "request_id": _token(attrs.get("request_id")),
        "kind": _token(attrs.get("kind")),
        "trace_key": _token(attrs.get("shipment_id"), "none"),
        "thread_id": _token(attrs.get("thread_id")),
        "component": component,
        "operation": operation,
        "name": name[:120],
        "category": category_of(attrs, component),
        "started_at": datetime.fromtimestamp(span.start_time / 1e9, tz=timezone.utc),
        "duration_ms": duration_ms.quantize(Decimal("0.001")),
        "status": status,
        "error_type": error_type,
        "is_root": (span.parent is None or span.parent.is_remote) and _token(attrs.get("kind")) is not None,  # a request root, not an orphan span
        "attributes": json.dumps(clean_attributes(attrs), sort_keys=True),
    }


INSERT = text("""
INSERT INTO trace_spans (trace_id, span_id, parent_span_id, request_id, kind, trace_key, thread_id, component,
                         operation, name, category, started_at, duration_ms, self_ms, status, error_type, is_root,
                         attributes)
VALUES (:trace_id, :span_id, :parent_span_id, :request_id, :kind, :trace_key, :thread_id, :component, :operation,
        :name, :category, :started_at, :duration_ms, :duration_ms, :status, :error_type, :is_root,
        CAST(:attributes AS jsonb))
ON CONFLICT (trace_id, span_id) DO NOTHING
""")

RECOMPUTE_SELF = text("""
UPDATE trace_spans p SET self_ms = GREATEST(0, p.duration_ms - COALESCE(
    (SELECT sum(c.duration_ms) FROM trace_spans c WHERE c.trace_id = p.trace_id AND c.parent_span_id = p.span_id), 0))
WHERE p.trace_id = :trace_id AND p.span_id = ANY(:ids)
""")


class DbSpanExporter(SpanExporter):
    def __init__(self, engine: Engine):
        self.engine = engine

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        token = EXPORTING.set(True)
        try:
            rows = [r for r in (span_to_row(s) for s in spans) if r is not None]
            if not rows:
                return SpanExportResult.SUCCESS
            with self.engine.begin() as conn:
                conn.execute(INSERT, rows)
                ids: dict[str, set[str]] = {}
                for r in rows:
                    ids.setdefault(r["trace_id"], set()).add(r["span_id"])
                    if r["parent_span_id"]:
                        ids[r["trace_id"]].add(r["parent_span_id"])
                for trace_id, span_ids in ids.items():
                    conn.execute(RECOMPUTE_SELF, {"trace_id": trace_id, "ids": sorted(span_ids)})
            return SpanExportResult.SUCCESS
        except Exception:  # noqa: BLE001 - tracing must never break the request it observes
            log.warning("trace_spans export failed", exc_info=True)
            return SpanExportResult.FAILURE
        finally:
            EXPORTING.reset(token)

    def shutdown(self) -> None:  # nothing to release: the engine belongs to the app
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True
