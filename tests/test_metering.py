from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from setuhaul.clock import FakeClock
from setuhaul.metering import record_usage

IST = timezone(timedelta(hours=5, minutes=30))
CLOCK = FakeClock(datetime(2026, 8, 4, 9, 0, tzinfo=IST))


def _record(conn, **kw):
    base = dict(component="agent", unit="API_CALL", quantity=1)
    base.update(kw)
    return record_usage(conn, CLOCK, **base)


def test_row_written_with_shipment_id(conn):
    uid = _record(
        conn, unit="LLM_INPUT_TOKENS", quantity=123, shipment_id="SHP1006", thread_id="THR001",
        provider="openrouter", model="anthropic/claude-sonnet-4.5", channel="WHATSAPP",
        attributes={"graph_run_id": "run-1", "node": "agent", "retry": 0},
    )
    row = conn.execute(text("SELECT * FROM usage_events WHERE id = :i"), {"i": uid}).mappings().one()
    assert row["shipment_id"] == "SHP1006" and row["thread_id"] == "THR001"
    assert row["occurred_at"] == CLOCK.now()
    assert row["attributes"] == {"graph_run_id": "run-1", "node": "agent", "retry": 0}
    assert float(row["quantity"]) == 123


def test_unknown_attribute_key_rejected(conn):
    with pytest.raises(ValueError):
        _record(conn, attributes={"message_text": "hello"})


@pytest.mark.parametrize("value", [
    "x" * 65,
    "John Smith +91 9876543210",
    "driver@example.com",
    "call me back please",
    "9876543210 ",
    "",
])
def test_free_text_and_pii_attribute_values_rejected(conn, value):
    with pytest.raises(ValueError):
        _record(conn, attributes={"status": value})


def test_token_attribute_values_accepted(conn):
    _record(conn, attributes={"status": "x" * 64, "tool": "hold_slot", "node": "agent.v2"})


@pytest.mark.parametrize("field,value", [
    ("component", "driver John"), ("unit", "a@b.c"), ("shipment_id", "SHP 1006"),
    ("thread_id", "hello there"), ("provider", "open router"), ("model", "my model"), ("channel", "+91 98765"),
])
def test_string_arguments_must_be_tokens(conn, field, value):
    with pytest.raises(ValueError):
        _record(conn, **{field: value})


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_rejected(conn, bad):
    with pytest.raises(ValueError):
        _record(conn, quantity=bad)
    with pytest.raises(ValueError):
        _record(conn, attributes={"retry": bad})


def test_non_scalar_value_rejected(conn):
    with pytest.raises(ValueError):
        _record(conn, attributes={"tool": ["a"]})


def test_nothing_written_on_rejection(conn):
    before = conn.execute(text("SELECT count(*) FROM usage_events")).scalar_one()
    with pytest.raises(ValueError):
        _record(conn, attributes={"email": "a@b.c"})
    assert conn.execute(text("SELECT count(*) FROM usage_events")).scalar_one() == before
