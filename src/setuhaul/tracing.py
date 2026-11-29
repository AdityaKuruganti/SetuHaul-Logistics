"""OpenTelemetry setup and the span helpers that always carry the shipment_id trace id.

* `start_span` : a child span (or a root when there is no parent). Always sets `shipment_id` (given, else the
  parent's, else "none"), `component` and `operation` (from the span name unless given), and inherits `request_id`,
  `thread_id` and `kind` from the parent so every span of a request can be found by its request id.
* `start_root_span` : a ROOT span for one request (HTTP request, sweeper item, outbox delivery, CLI run, import,
  chat run). It starts a new trace even inside another span, gets a request id (given or generated) and a `kind`,
  and carries the W3C `traceparent` so a request can be found in X-Ray too.
* exporters are a list: "db" (trace_spans), "otlp", "console", "none"; several can be active.

Span attributes never carry SQL text, parameters, message text, names or phone numbers (the DB exporter stores
allow-listed tokens and numbers only).
"""
from __future__ import annotations

import re
import secrets
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Sequence

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor, SpanExporter,
)
from opentelemetry.trace import NonRecordingSpan, Span, SpanContext, TraceFlags

NO_SHIPMENT = "none"
EXPORTER_NAMES = frozenset({"db", "otlp", "console", "none"})
INHERITED_KEYS = ("request_id", "thread_id", "kind")

_provider: TracerProvider = TracerProvider()
_root_span: ContextVar[Span | None] = ContextVar("setuhaul_root_span", default=None)


def get_tracer():
    return _provider.get_tracer("setuhaul")


def _make_exporter(name: str, *, engine=None, settings=None) -> SpanExporter | None:
    if name == "none":
        return None
    if name == "console":
        return ConsoleSpanExporter()
    if name == "otlp":
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError("the otlp trace exporter needs: pip install -e .[otlp]") from exc
        endpoint = getattr(settings, "otlp_endpoint", None)
        return OTLPSpanExporter(endpoint=endpoint) if endpoint else OTLPSpanExporter()
    if name == "db":
        if engine is None:
            return None  # no database to write to (a CLI command that has none): skipped, not an error
        from setuhaul.traces.exporter import DbSpanExporter
        return DbSpanExporter(engine)
    raise ValueError(f"unknown trace exporter {name!r}")


def configure_tracing(exporter: SpanExporter | str | Sequence[SpanExporter | str] | None = None, *,
                      engine=None, settings=None, batch: bool = False) -> TracerProvider:
    """Install a fresh provider. `exporter`: a SpanExporter (e.g. in-memory in tests), a name ("console", "otlp",
    "db" with `engine`, "none") or a list of them; None means no export. `batch` puts the DB / OTLP exporters
    behind a BatchSpanProcessor (production); the default is synchronous so tests can read what was exported."""
    global _provider
    provider = TracerProvider()
    items = list(exporter) if isinstance(exporter, (list, tuple)) else [exporter]
    for item in items:
        if isinstance(item, str):
            item = _make_exporter(item, engine=engine, settings=settings)
        if item is None:
            continue
        use_batch = batch and not isinstance(item, ConsoleSpanExporter)
        provider.add_span_processor(BatchSpanProcessor(item) if use_batch else SimpleSpanProcessor(item))
    _provider = provider
    return provider


def init_tracing(settings=None, engine=None) -> TracerProvider:
    """Wire tracing from settings.trace_exporters (db / otlp / console / none) plus the older settings.otel_exporter.
    `db` needs the engine to write to; without one it is skipped. Called by the CLI and the server start."""
    from setuhaul.config import get_settings

    s = settings or get_settings()
    names = list(s.trace_exporters)
    if s.otel_exporter not in ("none", *names):
        names.append(s.otel_exporter)
    for name in names:
        if name not in EXPORTER_NAMES:
            raise ValueError(f"unknown otel exporter {name!r}")
    return configure_tracing(names, engine=engine, settings=s, batch=s.trace_db_batch)


def shutdown_tracing() -> None:
    """Flush batch processors (call before a CLI run or the server exits)."""
    try:
        _provider.force_flush()
    except Exception:  # noqa: BLE001 - never fail shutdown
        pass


def _parent_attr(key: str) -> Any:
    attrs = getattr(trace.get_current_span(), "attributes", None) or {}
    return attrs.get(key)


def _inherited_shipment_id() -> str | None:
    value = _parent_attr("shipment_id")
    return value if value and value != NO_SHIPMENT else None


def _component_operation(name: str, attrs: dict[str, Any]) -> None:
    head, _, rest = name.partition(".")
    attrs.setdefault("component", head)
    attrs.setdefault("operation", rest or head)


def _tell_root(shipment_id: str) -> None:
    """The first order an HTTP request touches becomes the root span's order when it had none."""
    root = _root_span.get()
    if root is None or not root.is_recording():
        return
    attrs = root.attributes or {}
    if attrs.get("kind") == "http" and attrs.get("shipment_id") in (None, NO_SHIPMENT):
        root.set_attribute("shipment_id", shipment_id)


@contextmanager
def start_span(name: str, shipment_id: str | None = None, **attrs) -> Iterator[Span]:
    """Start a span. shipment_id is always set: given value, else the parent span's, else "none"."""
    attributes = {k: v for k, v in attrs.items() if v is not None}
    for key in INHERITED_KEYS:
        if key not in attributes:
            inherited = _parent_attr(key)
            if inherited:
                attributes[key] = inherited
    _component_operation(name, attributes)
    sid = shipment_id or _inherited_shipment_id()
    attributes["shipment_id"] = sid or NO_SHIPMENT
    if sid:
        _tell_root(sid)
    with get_tracer().start_as_current_span(name, attributes=attributes) as span:
        yield span


def new_request_id() -> str:
    return uuid.uuid4().hex


def traceparent_of(span: Span) -> str:
    ctx = span.get_span_context()
    return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-01"


TRACEPARENT_RE = re.compile(r"00-(?!0{32})[0-9a-f]{32}-(?!0{16})[0-9a-f]{16}-[0-9a-f]{2}")  # matched with fullmatch


def parent_context(traceparent: str | None) -> otel_context.Context:
    """Cross-service correlation only. A well-formed W3C `traceparent` (the browser's, read BEFORE authentication, so
    untrusted) contributes its TRACE ID alone: the remote parent span id is replaced by a random one and the trace is
    always sampled, so a caller can neither suppress recording (flags 00) nor graft spans under a span of its choosing.
    Anything else gives an empty context (a new trace)."""
    if not traceparent or not TRACEPARENT_RE.fullmatch(traceparent):
        return otel_context.Context()
    trace_id = int(traceparent.split("-")[1], 16)
    span_id = secrets.randbits(64) or 1
    remote = SpanContext(trace_id=trace_id, span_id=span_id, is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    return trace.set_span_in_context(NonRecordingSpan(remote), otel_context.Context())


@contextmanager
def start_root_span(name: str, *, kind: str, request_id: str | None = None, shipment_id: str | None = None,
                    parent_traceparent: str | None = None, **attrs) -> Iterator[Span]:
    """A ROOT span: starts a new trace even when called inside another span. `kind` is one of http / sweeper /
    relay / cli / import / chat. The request id is `span.attributes["request_id"]`. A well-formed
    `parent_traceparent` (B16: the browser's) continues that trace; a malformed one starts a new trace."""
    token = otel_context.attach(parent_context(parent_traceparent))
    root_token = _root_span.set(None)
    try:
        attributes = {k: v for k, v in attrs.items() if v is not None}
        attributes["kind"] = kind
        attributes["request_id"] = request_id or new_request_id()
        _component_operation(name, attributes)
        attributes["shipment_id"] = shipment_id or NO_SHIPMENT
        with get_tracer().start_as_current_span(name, attributes=attributes) as span:
            span.set_attribute("traceparent", traceparent_of(span))
            _root_span.set(span)
            yield span
    finally:
        _root_span.reset(root_token)
        otel_context.detach(token)


def start_detached_span(name: str, **attrs) -> Span | None:
    """Start a child span that is NOT made current; the caller ends it (`span.end()`). Used by hooks that open and
    close a span in two callbacks (the SQLAlchemy hook). Returns None when no recording span is active, so
    background work with no request never creates orphan spans."""
    current = trace.get_current_span()
    if not current.is_recording():
        return None
    attributes = {k: v for k, v in attrs.items() if v is not None}
    for key in INHERITED_KEYS:
        inherited = _parent_attr(key)
        if inherited and key not in attributes:
            attributes[key] = inherited
    _component_operation(name, attributes)
    attributes["shipment_id"] = _inherited_shipment_id() or NO_SHIPMENT
    return get_tracer().start_span(name, attributes=attributes)
