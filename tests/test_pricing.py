from datetime import datetime, timezone

from setuhaul.pricing import price_for
from setuhaul.repositories import price_book

JAN = datetime(2026, 1, 1, tzinfo=timezone.utc)
JUL = datetime(2026, 7, 1, tzinfo=timezone.utc)


def _add(conn, price, start, end=None, model="m1"):
    return price_book.insert(conn, {
        "unit": "LLM_INPUT_TOKENS", "provider": "p", "model": model, "unit_price": price,
        "per_quantity": 1000, "currency": "USD", "effective_from": start, "effective_to": end,
    })


def test_price_change_applies_only_from_its_effective_date(conn):
    _add(conn, "1.00", JAN, JUL)
    _add(conn, "2.00", JUL)
    before = price_for(conn, "LLM_INPUT_TOKENS", datetime(2026, 6, 30, 23, 59, tzinfo=timezone.utc), "p", "m1")
    at = price_for(conn, "LLM_INPUT_TOKENS", JUL, "p", "m1")
    after = price_for(conn, "LLM_INPUT_TOKENS", datetime(2026, 9, 1, tzinfo=timezone.utc), "p", "m1")
    assert str(before["unit_price"]) == "1.00"
    assert str(at["unit_price"]) == "2.00"
    assert str(after["unit_price"]) == "2.00"


def test_none_before_first_price_or_for_unknown_key(conn):
    _add(conn, "1.00", JAN)
    assert price_for(conn, "LLM_INPUT_TOKENS", datetime(2025, 12, 31, tzinfo=timezone.utc), "p", "m1") is None
    assert price_for(conn, "LLM_INPUT_TOKENS", JUL, "p", "other") is None
    assert price_for(conn, "NOTIFICATION_MESSAGE", JUL) is None


def test_no_prices_seeded(conn):
    assert price_for(conn, "LLM_INPUT_TOKENS", JUL, "p", "m1") is None
