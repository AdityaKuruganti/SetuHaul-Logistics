"""B14a: request tracing store, trace completeness, fulfilment cases, metering auto-fill, JSON API roles.

Real PostgreSQL. Spans are exported synchronously to `trace_spans` through the DB exporter.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import SpanContext, TraceFlags
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.ledger import write_audit
from setuhaul.metering import record_usage
from setuhaul.tracing import configure_tracing, init_tracing, start_root_span, start_span
from setuhaul.traces import fulfilment as F
from setuhaul.traces import queries as Q
from setuhaul.traces.exporter import DbSpanExporter, span_to_row
from setuhaul.traces.sqlhook import install_sql_hook
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import NOW
from tests.test_ops_flows import driver_actor, requested  # noqa: F401

IST = timezone(timedelta(hours=5, minutes=30))
D = Decimal


def t(day, hour, minute=0):
    return datetime(2031, 3, day, hour, minute, tzinfo=IST)


@pytest.fixture
def db_tracing(ops_engine):
    install_sql_hook(ops_engine)
    configure_tracing(DbSpanExporter(ops_engine))
    yield ops_engine
    configure_tracing(None)


@pytest.fixture
def c(ops_engine):
    conn = ops_engine.connect()
    trans = conn.begin()
    try:
        yield conn
    finally:
        trans.rollback()
        conn.close()


def rows(engine, sql, **p):
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(text(sql), p).mappings()]


def fake_span(name, trace_id, span_id, parent, start_ms, dur_ms, attrs=None):
    ctx = SpanContext(trace_id, span_id, False, TraceFlags(1))
    pctx = SpanContext(trace_id, parent, False, TraceFlags(1)) if parent else None
    base = int(datetime(2031, 3, 1, tzinfo=timezone.utc).timestamp() * 1e9)
    return ReadableSpan(name, context=ctx, parent=pctx, attributes=attrs or {}, start_time=base + start_ms * 1_000_000,
                        end_time=base + (start_ms + dur_ms) * 1_000_000)


# ------------------------------------------------------------------------------------------------ exporter

@pytest.mark.parametrize("parent_last", [True, False])
def test_self_time_of_a_parent_with_two_children_is_exact(ops_engine, parent_last):
    tid = uuid.uuid4().int
    attrs = {"kind": "chat", "request_id": f"req-{tid:x}"[:40], "shipment_id": "SHP1001"}
    parent = fake_span("graph.run", tid, 1, None, 0, 100, attrs)
    k1 = fake_span("node.agent", tid, 2, 1, 5, 30, attrs)
    k2 = fake_span("agent_tool.x", tid, 3, 1, 40, 50, {**attrs, "category": "tool"})
    exp = DbSpanExporter(ops_engine)
    for batch in ([k1, k2, parent] if parent_last else [parent, k1, k2]):
        exp.export([batch])
    got = {r["span_id"]: r for r in rows(ops_engine, "SELECT * FROM trace_spans WHERE trace_id = :t", t=f"{tid:032x}")}
    assert got[f"{1:016x}"]["duration_ms"] == D("100.000") and got[f"{1:016x}"]["self_ms"] == D("20.000")
    assert got[f"{2:016x}"]["self_ms"] == D("30.000") and got[f"{3:016x}"]["category"] == "tool"
    assert got[f"{1:016x}"]["is_root"] and not got[f"{2:016x}"]["is_root"]


def test_span_attributes_are_allow_listed_tokens_and_numbers_only(ops_engine):
    tid = uuid.uuid4().int
    span = fake_span("capacity.hold", tid, 1, None, 0, 5, {
        "kind": "http", "request_id": "req-privacy-1", "shipment_id": "SHP1001", "http.route": "/api/ops/x/{id}",
        "http.status_code": 200, "message_text": "my truck broke down near Jaipur", "driver_phone": "+91 98765 43210",
        "note": "free text with spaces", "outcome": "has spaces and text", "tool": "hold_window"})
    row = span_to_row(span)
    stored = json.loads(row["attributes"])
    assert stored == {"http.route": "/api/ops/x/{id}", "http.status_code": 200, "tool": "hold_window"}
    assert "Jaipur" not in json.dumps(row, default=str) and "98765" not in json.dumps(row, default=str)


# ------------------------------------------------------------------------------------------------ metering auto-fill

def test_usage_gets_request_id_and_span_id_from_the_current_span(db_tracing, c):
    with start_root_span("chat.message", kind="chat", shipment_id="SHP1001", thread_id="THR-x") as root:
        rid = root.attributes["request_id"]
        with start_span("llm.call") as child:
            uid = record_usage(c, FakeClock(NOW), component="agent", unit="LLM_INPUT_TOKENS", quantity=10,
                               shipment_id="SHP1001")
            sid = f"{child.get_span_context().span_id:016x}"
    outside = record_usage(c, FakeClock(NOW), component="agent", unit="API_CALL", quantity=1)
    row = c.execute(text("SELECT request_id, span_id FROM usage_events WHERE id = :i"), {"i": uid}).one()
    assert row == (rid, sid)
    assert c.execute(text("SELECT request_id, span_id FROM usage_events WHERE id = :i"), {"i": outside}).one() == (None, None)


# ------------------------------------------------------------------------------------------------ HTTP root span

def test_http_request_root_span_row(db_tracing, make_api, make_world, clock, settings):
    w = make_world(docks=1)
    ops = make_api("OPS_LEAD")
    (sid,) = w.shipments(1)
    claim = requested(w, clock, settings, sid, hour=9)
    rid = f"req-{uuid.uuid4().hex[:12]}"
    assert ops.post(f"/api/ops/bookings/{claim}/confirm", {}, headers={"X-Request-ID": rid}).status_code == 200
    ops.client.get("/healthz", headers={"X-Request-ID": "req-health-0001"})
    [root] = rows(db_tracing, "SELECT * FROM trace_spans WHERE request_id = :r AND is_root", r=rid)
    assert root["kind"] == "http" and root["trace_key"] == sid and root["status"] == "OK"
    assert root["attributes"]["http.route"] == "/api/ops/bookings/{claim_id}/confirm"
    assert root["attributes"]["actor_role"] == "OPS_LEAD" and root["attributes"]["traceparent"].startswith("00-")
    assert root["attributes"]["http.status_code"] == 200
    assert rows(db_tracing, "SELECT 1 FROM trace_spans WHERE request_id = 'req-health-0001'") == []


# ------------------------------------------------------------------------------------------------ completeness

def test_trace_completeness_ops_flow_plus_one_chat_turn(db_tracing, make_api, make_world, clock, settings):
    w = make_world(docks=1)
    ops = make_api("OPS_LEAD")
    sid_ops, sid_chat = w.shipments(2)
    claim = requested(w, clock, settings, sid_ops, hour=9)
    with db_tracing.begin() as conn:
        for unit, model, price_ in (("LLM_INPUT_TOKENS", "fake-model", "3.00"), ("LLM_OUTPUT_TOKENS", "fake-model", "15.00")):
            conn.execute(text("""INSERT INTO price_book (unit, provider, model, unit_price, per_quantity, currency, effective_from)
                                 VALUES (:u, 'fake', :m, :p, 1000000, 'INR', '2020-01-01+00') ON CONFLICT DO NOTHING"""),
                         {"u": unit, "m": model, "p": price_})
    # 1) the ops-only MVP step over HTTP
    rid_http = f"req-{uuid.uuid4().hex[:12]}"
    assert ops.post(f"/api/ops/bookings/{claim}/confirm", {}, headers={"X-Request-ID": rid_http}).status_code == 200
    # 2) one chat turn (a graph run with the fake LLM, a capacity op and a notification)
    actor = driver_actor(w, sid_chat)
    with start_root_span("chat.message", kind="chat", shipment_id=sid_chat, thread_id=f"THR-{sid_chat}") as root:
        rid_chat = root.attributes["request_id"]
        with start_span("graph.run"):
            with start_span("node.agent"):
                with start_span("llm.call", provider="fake", model="fake-model", input_tokens=900, output_tokens=120):
                    with db_tracing.begin() as conn:
                        record_usage(conn, clock, component="agent", unit="LLM_INPUT_TOKENS", quantity=900,
                                     provider="fake", model="fake-model", shipment_id=sid_chat, thread_id=f"THR-{sid_chat}")
                        record_usage(conn, clock, component="agent", unit="LLM_OUTPUT_TOKENS", quantity=120,
                                     provider="fake", model="fake-model", shipment_id=sid_chat, thread_id=f"THR-{sid_chat}")
            h = cap.hold_window(w.engine, clock, settings, actor=actor, idempotency_key=f"b14-{uuid.uuid4().hex}",
                                shipment_id=sid_chat, **w.window_kwargs(11))
            assert h.outcome == "HELD"
        with start_span("notify.send", channel="SMS"):
            with db_tracing.begin() as conn:
                record_usage(conn, clock, component="notify", unit="NOTIFICATION_MESSAGE", quantity=1, channel="SMS",
                             shipment_id=sid_chat, attributes={"status": "SENT"})

    # the chat request: every expected component is in the trace, each domain span carries the shipment id
    chat = rows(db_tracing, "SELECT * FROM trace_spans WHERE request_id = :r", r=rid_chat)
    assert {"chat", "graph", "node", "llm", "capacity", "notify", "db"} <= {s["component"] for s in chat}
    assert all(s["trace_key"] == sid_chat for s in chat if s["component"] != "db"), \
        [(s["name"], s["trace_key"]) for s in chat if s["trace_key"] != sid_chat and s["component"] != "db"]
    # the HTTP request: root + capacity child carry the order, DB time is recorded
    http = rows(db_tracing, "SELECT * FROM trace_spans WHERE request_id = :r", r=rid_http)
    assert {"http", "capacity", "db"} <= {s["component"] for s in http}
    assert next(s for s in http if s["is_root"])["trace_key"] == sid_ops
    assert all(s["trace_key"] == sid_ops for s in http if s["component"] == "capacity")
    # every usage row of the order carries the shipment id and the request that caused it
    usage_chat = rows(db_tracing, "SELECT * FROM usage_events WHERE thread_id = :t", t=f"THR-{sid_chat}")
    assert usage_chat and all(u["shipment_id"] == sid_chat and u["request_id"] == rid_chat and u["span_id"] for u in usage_chat)
    usage_http = rows(db_tracing, "SELECT * FROM usage_events WHERE request_id = :r", r=rid_http)
    assert usage_http and all(u["shipment_id"] == sid_ops for u in usage_http)
    # privacy: no text or personal data in what was stored
    blob = json.dumps(chat + http, default=str)
    assert "@" not in blob and "+91" not in blob
    # the order view and the cost view connect the request to its order
    with db_tracing.connect() as conn:
        view = Q.order_view(conn, sid_chat)
        detail = Q.request_detail(conn, rid_chat)
        run = Q.chat_run_view(conn, rid_chat)
        panel = Q.error_latency_panel(conn)
    assert [r["request_id"] for r in view["requests"]] == [rid_chat]
    # 900 x 3.00/1M + 120 x 15.00/1M = 0.0027 + 0.0018 ; the SMS has no price: unpriced, not 0
    assert detail["cost"] == D("0.0045") and detail["unpriced_rows"] == 1
    assert sum(detail["time_split_ms"].values()) == pytest.approx(detail["total_ms"], rel=0.01, abs=0.5)
    assert detail["time_split_ms"]["db"] > 0 and any(s["depth"] > 1 for s in detail["spans"])
    assert run["graph_path"] == [] or isinstance(run["graph_path"], list)
    assert [x["model"] for x in run["llm_calls"]] == ["fake-model"] and run["llm_calls"][0]["input_tokens"] == 900
    assert any(r["route"].startswith("http:") or r["route"].startswith("chat:") for r in panel["routes"])
    # request list filters
    with db_tracing.connect() as conn:
        assert [r["request_id"] for r in Q.list_requests(conn, request_id=rid_http)] == [rid_http]
        assert Q.list_requests(conn, shipment_id=sid_ops, kind="chat") == []
        listed = Q.list_requests(conn, shipment_id=sid_chat)[0]
    assert listed["kind"] == "chat" and listed["llm_tokens"] == 1020.0 and listed["cost"] == D("0.0045")


# ------------------------------------------------------------------------------------------------ fulfilment cases

def test_fulfilment_cases_have_exact_steps_and_totals(c):
    sids = c.execute(text("SELECT shipment_id FROM shipments ORDER BY 1 LIMIT 2")).scalars().all()
    a, b = sids
    # driver exception: reported 09:00, confirmed by ops 09:14
    for at, action in ((t(5, 9), "ETA_DECLARED"), (t(5, 9, 14), "BOOKING_CONFIRMED")):
        write_audit(c, FakeClock(at), action=action, entity_type="shipment", entity_id=a, shipment_id=a)
    # escalation: raised 09:00, taken 09:10, resolved 09:40
    esc = c.execute(text("""INSERT INTO escalations (shipment_id, trigger_code, handoff, opened_at, resolved_at, status, resolution)
                            VALUES (:s, 'E4', '{}'::jsonb, :o, :r, 'RESOLVED', 'DONE') RETURNING escalation_id"""),
                    {"s": b, "o": t(5, 9), "r": t(5, 9, 40)}).scalar_one()
    write_audit(c, FakeClock(t(5, 9, 10)), action="ESCALATION_TAKEN", entity_type="escalation", entity_id=esc, shipment_id=b)
    # a booking request: requested 10:00, confirmed 10:14
    cid = c.execute(text("SELECT claim_id::text FROM capacity_claims WHERE run_index = 0 AND status = 'CONFIRMED' "
                         "ORDER BY claim_id LIMIT 1")).scalar_one()
    c.execute(text("UPDATE capacity_claims SET requested_at = :r, confirmed_at = :c WHERE claim_id = CAST(:i AS uuid)"),
              {"r": t(5, 10), "c": t(5, 10, 14), "i": cid})
    # a request of the order, linked through the shipment id
    c.execute(text("""INSERT INTO trace_spans (trace_id, span_id, request_id, kind, trace_key, component, operation, name,
                      category, started_at, duration_ms, self_ms, status, is_root)
                      VALUES ('f1', 'f1', 'req-case-link-1', 'http', :s, 'http', 'request', 'http.request', 'app', :a,
                              5, 5, 'OK', true)"""), {"s": a, "a": t(5, 9, 5)})
    settings = Settings()
    cases = F.build_cases(c, settings, start=t(5, 0), end=t(6, 0), now=t(5, 12), with_requests=True)
    exc = next(x for x in cases if x["case_type"] == "DRIVER_EXCEPTION" and x["shipment_id"] == a)
    assert exc["total_seconds"] == 840 and [s["step"] for s in exc["steps"]] == ["driver_reported", "BOOKING_CONFIRMED"]
    assert [s["seconds_since_previous"] for s in exc["steps"]] == [0, 840] and exc["request_ids"] == ["req-case-link-1"]
    es = next(x for x in cases if x["case_type"] == "ESCALATION" and x["case_key"] == esc)
    assert es["total_seconds"] == 2400
    assert [(s["step"], s["seconds_since_previous"]) for s in es["steps"]] == [
        ("raised", 0), ("taken_by_ops", 600), ("ops_resolution", 1800)]
    bk = next(x for x in cases if x["case_type"] == "BOOKING_REQUEST" and x["case_key"] == cid)
    assert bk["total_seconds"] == 840 and bk["outcome"] == "CONFIRMED" and bk["steps"][1]["waiting"] is True
    # an open case ages instead of having a total
    c.execute(text("INSERT INTO escalations (shipment_id, trigger_code, handoff, opened_at) VALUES (:s, 'E2', '{}'::jsonb, :o)"),
              {"s": b, "o": t(5, 8)})
    open_case = next(x for x in F.build_cases(c, settings, case_type="ESCALATION", start=t(5, 7, 59), end=t(5, 8, 1), now=t(5, 12)))
    assert open_case["total_seconds"] is None and open_case["age_seconds"] == 4 * 3600


def test_case_percentiles_open_ageing_and_slowest():
    cases = [{"case_type": "ESCALATION", "case_key": str(i), "shipment_id": "S", "total_seconds": v, "age_seconds": None}
             for i, v in enumerate([10, 20, 30, 40, 100])]
    cases.append({"case_type": "ESCALATION", "case_key": "open", "shipment_id": "S", "total_seconds": None,
                  "age_seconds": 3 * 3600})
    stats = F.case_stats(cases, ageing_min=60)
    esc = stats["ESCALATION"]
    assert esc["p50_seconds"] == 30 and esc["p95_seconds"] == 88.0 and esc["open"] == 1 and esc["ageing_open"] == 1
    assert stats["slowest"][0]["total_seconds"] == 100


# ------------------------------------------------------------------------------------------------ API + config

def test_trace_and_cost_api_roles(db_tracing, make_api):
    lead, ops, staff = make_api("OPS_LEAD"), make_api("OPS"), make_api("STAFF", "FAC-JAI-01")
    anon = make_api("OPS", login=False)
    paths = ["/api/ops/traces/requests", "/api/ops/traces/panel", "/api/ops/traces/cases", "/api/ops/costs/summary",
             "/api/ops/costs/metrics", "/api/ops/costs/prices"]
    for p in paths:
        assert lead.get(p).status_code == 200, p
        assert ops.get(p).status_code == 403, p
        assert staff.get(p).status_code == 403, p
        assert anon.get(p).status_code == 401, p
    assert lead.get("/api/ops/traces/requests/no-such-request").status_code == 404
    body = lead.get("/api/ops/costs/summary").json()
    assert {"kpis", "cost_by_component", "most_expensive_orders", "infra_allocated", "data_quality"} <= set(body)
    sid = "SHP1001"
    assert lead.get(f"/api/ops/costs/orders/{sid}").status_code == 200
    assert lead.get(f"/api/ops/traces/orders/{sid}").status_code == 200


def test_trace_cost_roles_are_a_setting(ops_engine, clock):
    from setuhaul.api import create_app
    from tests.ops_fixtures import Api
    app = create_app(engine=ops_engine, clock=clock, settings=Settings(password_scrypt_n=2**10, trace_cost_roles=["OPS_LEAD", "OPS"]))
    api = Api(app, ops_engine, f"ops-{uuid.uuid4().hex[:8]}", "OPS")
    assert api.login().status_code == 200
    assert api.get("/api/ops/costs/summary").status_code == 200


def test_price_version_can_be_added_through_the_api(db_tracing, make_api):
    lead = make_api("OPS_LEAD")
    model = f"api-{uuid.uuid4().hex[:6]}"
    body = {"unit": "LLM_INPUT_TOKENS", "unit_price": "2.50", "per_quantity": "1000000", "currency": "INR",
            "effective_from": "2031-01-01T00:00:00+05:30", "provider": "op", "model": model}
    assert lead.post("/api/ops/costs/prices", body).status_code == 201
    assert lead.post("/api/ops/costs/prices", {**body, "unit_price": "3.50", "effective_from": "2031-02-01T00:00:00+05:30"}).status_code == 201
    prices = [p for p in lead.get("/api/ops/costs/prices").json()["prices"] if p["model"] == model]
    assert len(prices) == 2 and prices[0]["effective_to"] is not None and prices[1]["effective_to"] is None


def test_exporters_are_configurable_and_db_needs_an_engine(ops_engine):
    try:
        init_tracing(Settings(trace_exporters=["db", "console"]), ops_engine)
        init_tracing(Settings(trace_exporters=["none"]))
        init_tracing(Settings(trace_exporters=["db"]))  # no engine: skipped, not an error
        with pytest.raises(ValueError):
            init_tracing(Settings(trace_exporters=["nope"]))
    finally:
        configure_tracing(None)
