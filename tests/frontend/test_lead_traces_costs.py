"""B16 WP3: traces, costs and price book screens (R16). Replaces tests/test_b14b_screens.py (HTML).
OPS_LEAD only; unpriced is labelled and never 0; no message text. Skips cleanly without Playwright/Chromium."""
from __future__ import annotations

import json
import re
import uuid
from datetime import timedelta

import pytest
from playwright.sync_api import expect
from sqlalchemy import text

from setuhaul.clock import FakeClock
from setuhaul.metering import record_usage
from tests.capacity_fixtures import NOW

pytestmark = pytest.mark.browser

XSS = "<img src=x onerror=window.__xss=1>"


@pytest.fixture
def seeded(db):
    """A chat request (graph/llm/tool/guard spans) and an errored http request for one shipment, with one priced and
    one unpriced usage row."""
    tag = uuid.uuid4().hex[:8]
    chat, http = f"lead-chat-{tag}", f"lead-http-{tag}"
    trace = uuid.uuid4().hex
    with db.begin() as c:
        sid = c.execute(text("SELECT shipment_id FROM shipments ORDER BY shipment_id LIMIT 1")).scalar_one()

        def span(span_id, parent, req, kind, comp, op, off_ms, dur, category, attrs, root=False, status="OK", err=None):
            c.execute(text("""INSERT INTO trace_spans (trace_id, span_id, parent_span_id, request_id, kind, trace_key,
                component, operation, name, category, started_at, duration_ms, self_ms, status, error_type, is_root,
                attributes) VALUES (:t, :s, :p, :r, :k, :sid, :c, :o, :o, :cat, :at, :d, :d, :st, :e, :root,
                CAST(:a AS jsonb))"""),
                      {"t": trace, "s": span_id, "p": parent, "r": req, "k": kind, "sid": sid, "c": comp, "o": op,
                       "cat": category, "at": NOW - timedelta(minutes=5) + timedelta(milliseconds=off_ms), "d": dur,
                       "st": status, "e": err, "root": root, "a": json.dumps(attrs)})

        span(f"r{tag}", None, chat, "chat", "graph", "graph.run", 0, 400, "app", {}, root=True)
        span(f"n{tag}", f"r{tag}", chat, "chat", "node", "node.agent", 10, 200, "app", {"node": "agent"})
        span(f"l{tag}", f"n{tag}", chat, "chat", "llm", "llm.call", 20, 150, "llm",
             {"provider": "nomodel", "model": "nomodel", "input_tokens": 1000, "output_tokens": 200,
              "message_text_canary": "CANARY-MESSAGE-TEXT"})
        span(f"t{tag}", f"r{tag}", chat, "chat", "agent_tool", "tool.x", 220, 40, "tool", {"tool": "get_booking", "outcome": "OK"})
        span(f"h{tag}", None, http, "http", "http", "GET /x", 1000, 20, "app", {"http.route": "/x", "actor_role": "OPS"},
             root=True, status="ERROR", err="Boom")
        span(f"x{tag}", f"h{tag}", http, "http", "http", "xss", 1, 5, "app", {"note": XSS})
        record_usage(c, FakeClock(NOW - timedelta(hours=1)), component="agent", unit="LLM_INPUT_TOKENS", quantity=1000,
                     shipment_id=sid, provider="nomodel", model="nomodel", request_id=chat, span_id=f"l{tag}")
    return {"sid": sid, "chat": chat, "http": http}


def lead_page(page, signed_in_page):
    signed_in_page(page, "OPS_LEAD")
    return page


def test_role_gate_other_roles_get_a_clear_message(page, live_url, signed_in_page, seeded):
    signed_in_page(page, "OPS")
    for path in ("/app/traces/", "/app/traces/costs.html", "/app/traces/prices.html", f"/app/traces/order.html?id={seeded['sid']}"):
        page.goto(live_url + path)
        page.get_by_test_id("access-denied").wait_for()
        assert "Your role cannot open this screen" in page.get_by_test_id("access-denied").inner_text()
        assert page.locator("[data-testid=request-row]").count() == 0


def test_explorer_lists_requests_filters_and_panels(page, live_url, signed_in_page, seeded):
    lead_page(page, signed_in_page)
    page.goto(f"{live_url}/app/traces/")
    page.locator("[data-testid=request-row]").first.wait_for()
    page.get_by_label("Shipment").fill(seeded["sid"])
    page.get_by_label("Status").select_option("ERROR")
    page.get_by_test_id("filter-submit").click()
    # the shipment is shared by earlier tests' seeded rows in this session, so check the filter result, not a count
    expect(page.locator("[data-testid=request-row]", has_text=seeded["http"])).to_have_count(1)  # no wait_for_function: it evals, the CSP forbids it
    expect(page.locator("[data-testid=request-row]", has_text=seeded["chat"])).to_have_count(0)  # filter applied
    rows = page.locator("[data-testid=request-row]")
    expect(rows.filter(has_text="ERROR")).to_have_count(rows.count())
    page.get_by_test_id("latency-panel").get_by_text("Errors and latency").wait_for()
    page.get_by_test_id("cases-panel").get_by_text("Fulfilment cases").wait_for()


def test_request_waterfall_escapes_hostile_attributes(page, live_url, signed_in_page, seeded):
    lead_page(page, signed_in_page)
    page.goto(f"{live_url}/app/traces/request.html?id={seeded['http']}")
    page.locator("[data-testid=span-row]").first.wait_for()
    for summary in page.locator("summary").all():
        summary.click()
    assert XSS in page.inner_text("#waterfall")
    assert page.evaluate("window.__xss") is None and page.locator("img[src='x']").count() == 0


def test_chat_run_shows_names_and_counts_but_no_message_text(page, live_url, signed_in_page, seeded):
    lead_page(page, signed_in_page)
    page.goto(f"{live_url}/app/traces/chat.html?id={seeded['chat']}")
    page.locator("#path").get_by_text("agent").wait_for()
    body = page.inner_text("main")
    assert "get_booking" in body and "CANARY-MESSAGE-TEXT" not in body and "CANARY-MESSAGE-TEXT" not in page.content()


def test_unpriced_usage_is_labelled_never_zero(page, live_url, signed_in_page, seeded):
    lead_page(page, signed_in_page)
    page.goto(f"{live_url}/app/traces/order-cost.html?id={seeded['sid']}")
    page.locator("[data-testid=usage-row]").first.wait_for()
    row = page.locator("[data-testid=usage-row]").first.inner_text()
    assert "unpriced" in row and not re.search(r"\b0\.0000\b", row)
    assert page.get_by_test_id("order-total").inner_text().startswith("Total unpriced")


def test_costs_screen_has_kpi_tiles_component_bars_and_price_book(page, live_url, signed_in_page, seeded):
    lead_page(page, signed_in_page)
    page.goto(f"{live_url}/app/traces/costs.html")
    page.get_by_test_id("kpi-cost-per-order").wait_for()
    for tid in ("kpi-total-cost", "kpi-llm-share", "kpi-automation", "kpi-escalations", "kpi-on-time"):
        assert page.get_by_test_id(tid).is_visible()
    assert page.get_by_test_id("kpi-ops-minutes").count() == 0
    page.goto(f"{live_url}/app/traces/prices.html")
    page.locator("#prices").wait_for()
    page.goto(f"{live_url}/app/traces/order.html?id={seeded['sid']}")
    page.locator("#order-requests").wait_for()
