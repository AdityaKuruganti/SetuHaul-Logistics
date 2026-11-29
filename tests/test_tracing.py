import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from setuhaul.config import Settings
from setuhaul.tracing import configure_tracing, init_tracing, start_span


@pytest.fixture
def exporter():
    exp = InMemorySpanExporter()
    configure_tracing(exp)
    yield exp
    configure_tracing(None)


def test_span_carries_shipment_id(exporter):
    with start_span("tool.hold_slot", shipment_id="SHP1006", node="agent"):
        pass
    with start_span("cron.sweep"):
        pass
    spans = exporter.get_finished_spans()
    assert spans[0].attributes["shipment_id"] == "SHP1006"
    assert spans[0].attributes["node"] == "agent"
    assert spans[1].attributes["shipment_id"] == "none"


def test_child_span_inherits_shipment_id_from_parent(exporter):
    with start_span("graph.run", shipment_id="SHP1006"):
        with start_span("node.agent"):
            with start_span("tool.hold_slot"):
                pass
        with start_span("node.other", shipment_id="SHP2000"):
            pass
    by_name = {s.name: s.attributes["shipment_id"] for s in exporter.get_finished_spans()}
    assert by_name == {"graph.run": "SHP1006", "node.agent": "SHP1006", "tool.hold_slot": "SHP1006",
                       "node.other": "SHP2000"}


def test_init_tracing_from_settings():
    try:
        init_tracing(Settings(otel_exporter="none"))
        init_tracing(Settings(otel_exporter="console"))
        with pytest.raises(ValueError):
            init_tracing(Settings(otel_exporter="bogus"))
    finally:
        configure_tracing(None)
