"""B14b UI smoke tests: trace explorer, request waterfall, chat run view, order trace, cost screen, per-order cost,
price book. Roles (OPS_LEAD only by default), empty states, hostile strings escaped, no message text shown."""
from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul.clock import FakeClock
from setuhaul.metering import record_usage
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import NOW
from tests.test_ops_ui import HOSTILE, web_for  # noqa: F401

XSS = '<script>alert("x")</script>'


@pytest.fixture
def seeded(ops_engine):
    """One chat request and one http request for a real shipment, with priced and unpriced usage."""
    tag = uuid.uuid4().hex[:8]
    with ops_engine.begin() as c:
        sid = c.execute(text("SELECT shipment_id FROM shipments ORDER BY shipment_id LIMIT 1")).scalar_one()
        chat, http = f"ui-chat-{tag}", f"ui-http-{tag}"
        trace = uuid.uuid4().hex

        def span(sid_, parent, req, kind, comp, op, off_ms, dur, category, attrs, root=False, status="OK", err=None,
                 self_ms=None):
            c.execute(text("""INSERT INTO trace_spans (trace_id, span_id, parent_span_id, request_id, kind, trace_key,
                component, operation, name, category, started_at, duration_ms, self_ms, status, error_type, is_root,
                attributes) VALUES (:t, :s, :p, :r, :k, :sid, :c, :o, :o, :cat, :at, :d, :self, :st, :e, :root,
                CAST(:a AS jsonb))"""),
                      {"t": trace, "s": sid_, "p": parent, "r": req, "k": kind, "sid": sid, "c": comp, "o": op,
                       "cat": category, "at": NOW - timedelta(minutes=5) + timedelta(milliseconds=off_ms), "d": dur,
                       "self": dur if self_ms is None else self_ms, "st": status, "e": err, "root": root,
                       "a": json.dumps(attrs)})

        span(f"r{tag}", None, chat, "chat", "graph", "graph.run", 0, 400, "app", {"text_canary": "CANARY-TEXT"},
             root=True, self_ms=50)
        span(f"n{tag}", f"r{tag}", chat, "chat", "node", "node.agent", 10, 200, "app", {"node": XSS})
        span(f"l{tag}", f"n{tag}", chat, "chat", "llm", "llm.call", 20, 150, "llm",
             {"provider": "ui", "model": "ui-model", "input_tokens": 1000, "output_tokens": 200})
        span(f"t{tag}", f"r{tag}", chat, "chat", "agent_tool", "tool.x", 220, 40, "tool",
             {"tool": "get_booking", "outcome": "OK"})
        span(f"g{tag}", f"r{tag}", chat, "chat", "output_guard", "guard", 270, 10, "app",
             {"outcome": "BLOCKED", "reason_code": "TIME_NOT_SHOWN"})
        span(f"h{tag}", None, http, "http", "http", "GET /x", 1000, 20, "app", {"http.route": "/x", "actor_role": "OPS"},
             root=True, status="ERROR", err="Boom")
        record_usage(c, FakeClock(NOW - timedelta(hours=1)), component="agent", unit="LLM_INPUT_TOKENS", quantity=1000,
                     shipment_id=sid, provider="ui", model="ui-model", request_id=chat, span_id=f"l{tag}")
        record_usage(c, FakeClock(NOW - timedelta(hours=1)), component="agent", unit="LLM_OUTPUT_TOKENS",
                     quantity=200, shipment_id=sid, provider="ui", model="ui-model", request_id=chat, span_id=f"l{tag}")
        c.execute(text("""INSERT INTO price_book (unit, provider, model, unit_price, per_quantity, currency, effective_from)
            VALUES ('LLM_INPUT_TOKENS','ui','ui-model',3,1000000,'INR', :f) ON CONFLICT DO NOTHING"""),
                  {"f": NOW - timedelta(days=60)})
    return {"sid": sid, "chat": chat, "http": http}


PAGES = ["/traces", "/traces/panel", "/costs", "/costs/prices"]


def test_pages_render_for_ops_lead_even_when_empty(web_for):
    lead = web_for("OPS_LEAD")
    for p in PAGES:
        r = lead.get(p)
        assert r.status_code == 200, p
    assert 'href="/traces"' in lead.get("/board").text and 'href="/costs"' in lead.get("/board").text


def test_other_roles_are_refused_and_anonymous_redirected(web_for, seeded):
    paths = PAGES + [f"/traces/requests/{seeded['chat']}", f"/traces/chat/{seeded['chat']}",
                     f"/traces/orders/{seeded['sid']}", f"/costs/orders/{seeded['sid']}"]
    for role in ("OPS", "STAFF"):
        w = web_for(role, facility_id="FAC-JAI-01" if role == "STAFF" else None)
        for p in paths:
            assert w.get(p).status_code == 403, (role, p)
    anon = web_for("OPS", login=False)
    assert anon.get("/traces").status_code == 303


def test_explorer_lists_filters_and_links(web_for, seeded):
    lead = web_for("OPS_LEAD")
    page = lead.get("/traces").text
    assert seeded["chat"] in page and seeded["http"] in page
    only = lead.get("/traces", request_id=seeded["chat"]).text
    assert seeded["chat"] in only and seeded["http"] not in only
    errs = lead.get("/traces", errors_only="1", shipment_id=seeded["sid"]).text
    assert seeded["http"] in errs and seeded["chat"] not in errs
    assert "No requests match" in lead.get("/traces", request_id="nope-nope").text
    assert lead.get("/traces", request_id="bad id<").status_code == 422


def test_waterfall_shows_self_time_split_and_escapes(web_for, seeded):
    lead = web_for("OPS_LEAD")
    r = lead.get(f"/traces/requests/{seeded['chat']}")
    assert r.status_code == 200
    assert "Time split" in r.text and "waterfall" in r.text and "graph.run" in r.text
    assert XSS not in r.text and "&lt;script&gt;" in r.text
    assert lead.get("/traces/requests/missing-id").status_code == 404
    assert "ERROR" in lead.get(f"/traces/requests/{seeded['http']}").text


def test_chat_run_view_has_path_tools_guards_llm_but_no_text(web_for, seeded):
    lead = web_for("OPS_LEAD")
    r = lead.get(f"/traces/chat/{seeded['chat']}")
    assert r.status_code == 200
    for needle in ("get_booking", "TIME_NOT_SHOWN", "ui-model", "1000"):
        assert needle in r.text, needle
    assert XSS not in r.text and "&lt;script&gt;" in r.text
    assert "CANARY-TEXT" not in r.text


def test_order_trace_and_per_order_cost(web_for, seeded):
    lead = web_for("OPS_LEAD")
    o = lead.get(f"/traces/orders/{seeded['sid']}")
    assert o.status_code == 200 and seeded["chat"] in o.text
    c = lead.get(f"/costs/orders/{seeded['sid']}")
    assert c.status_code == 200 and "LLM_INPUT_TOKENS" in c.text and seeded["chat"] in c.text
    assert "0.0030" in c.text  # 1000 tokens x 3 per 1M
    assert "unpriced" in c.text  # output tokens have no price: never shown as 0


def test_cost_screen_kpis_components_and_filters(web_for, seeded):
    lead = web_for("OPS_LEAD")
    r = lead.get("/costs")
    assert r.status_code == 200
    for needle in ("Cost per order", "Cost by component", "Most expensive orders", seeded["sid"]):
        assert needle in r.text, needle
    assert lead.get("/costs", start="2031-01-01", end="2031-01-02").status_code == 200
    assert lead.get("/costs", start="2031-02-01", end="2031-01-02").status_code == 422
    assert lead.get("/costs", facility_id="x<y").status_code == 422


def test_price_book_view_lists_versions(web_for, seeded):
    lead = web_for("OPS_LEAD")
    r = lead.get("/costs/prices")
    assert "ui-model" in r.text and "LLM_INPUT_TOKENS" in r.text and "current" in r.text
