"""B8: the 15 agent tools. Real PostgreSQL, FakeClock, no LLM.

Per tool: valid call -> typed result (+ DB side effects), another driver's load / claim / token / entry ->
NOT_YOUR_SHIPMENT with nothing written, malformed arguments -> SCHEMA_ERROR with nothing written, and an
idempotent replay of every write (same message id) -> same result, one effect.
"""
from __future__ import annotations

import itertools
import json
import re
from datetime import timedelta

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.agent_tools import (
    TOOLS, ToolContext, call_tool, decode_option_id, encode_option_id, idempotency_key, is_explicit_yes,
    json_schemas, llm_view,
)
from setuhaul.agent_tools import schemas as S
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.tracing import configure_tracing
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, ist, key
from tests.conftest import SEED_CLOCK_START

_msg = itertools.count(1)
TABLES = ("capacity_claims", "eta_updates", "driver_facility_reports", "escalations", "pickup_events",
          "waitlist_entries", "cancel_confirmations")


class Kit:
    """Builds tool contexts for a world and snapshots what a tool call changed."""

    def __init__(self, world, engine, clock, settings):
        self.w, self.e, self.c, self.s = world, engine, clock, settings

    def driver(self, sid: str) -> str:
        return f"DRV-{sid.split('SHP-')[1]}"

    def thread(self, driver_id: str, sid: str | None = None) -> str:
        tid = f"THR-{driver_id}"
        with self.e.begin() as c:
            c.execute(text("INSERT INTO chat_threads (thread_id, driver_id, shipment_id, opened_at, thread_status, thread_intent) "
                           "VALUES (:t, :d, :s, :now, 'OPEN', 'UNKNOWN') ON CONFLICT DO NOTHING"),
                      {"t": tid, "d": driver_id, "s": sid, "now": NOW})
        return tid

    def ctx(self, sid_or_driver: str, *, msg: str | None = None, **kw) -> ToolContext:
        driver = sid_or_driver if sid_or_driver.startswith("DRV") else self.driver(sid_or_driver)
        return ToolContext(engine=self.e, clock=self.c, settings=self.s, driver_id=driver,
                           thread_id=self.thread(driver), message_id=msg or f"MSG-T{next(_msg)}", **kw)

    def call(self, name, who, raw=None, **kw):
        return call_tool(self.ctx(who, **kw), name, raw or {})

    def counts(self, sid: str) -> dict:
        out = {}
        with self.e.connect() as c:
            for t in TABLES:
                out[t] = c.execute(text(f"SELECT count(*) FROM {t} WHERE shipment_id = :s"), {"s": sid}).scalar_one()
        return out

    def option(self, hour, minute=0):
        return encode_option_id(self.w.facility_id, ist(hour, minute))

    def hold(self, sid, hour=9, **kw):
        out = self.call("hold_window", sid, {"option_id": self.option(hour)}, **kw)
        assert out.outcome == "HELD", out
        return out

    def requested(self, sid, hour=9):
        h = self.hold(sid, hour)
        r = self.call("request_booking", sid, {})
        assert r.outcome == "REQUESTED", r
        return h.claim_id

    def confirm(self, claim_id):
        r = cap.confirm_booking(self.e, self.c, self.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=claim_id)
        assert r.outcome == "CONFIRMED", r
        return r

    def confirmed(self, sid, hour=9):
        cid = self.requested(sid, hour)
        self.confirm(cid)
        return cid


@pytest.fixture
def kit(world, cap_engine, clock, settings):
    return Kit(world, cap_engine, clock, settings)


@pytest.fixture
def two(kit):
    a, b = kit.w.shipments(2)
    return a, b


# ------------------------------------------------------------------------------------------ yes + registry
@pytest.mark.parametrize("text_,expected", [
    ("YES", True), ("yes.", True), (" Yes ", True), ("yes!", True), ("Yes ,", True), ("ok", False), ("okay yes?", False),
    ("y", False), ("yes but wait", False), ("", False), ("   ", False), ("yes?", False), ("sure", False),
    ("no", False), ("yes yes", False), (None, False),
])
def test_is_explicit_yes_table(text_, expected):
    assert is_explicit_yes(text_, Settings()) is expected


def test_explicit_yes_tokens_are_configuration():
    s = Settings(explicit_yes_tokens=["yes", "haan"])
    assert is_explicit_yes("Haan.", s) and is_explicit_yes("yes", s) and not is_explicit_yes("han", s)


def test_registry_has_the_fifteen_tools_and_llm_never_sees_code_owned_fields():
    assert len(TOOLS) == 15
    schemas = json_schemas()
    assert {s["name"] for s in schemas} == set(TOOLS)
    forbidden = {"driver_id", "explicit_yes", "token", "idempotency_key", "message_id", "thread_id", "confirm"}
    for s in schemas:
        props = set(s["parameters"].get("properties", {}))
        assert not (props & forbidden), (s["name"], props & forbidden)
        assert s["parameters"].get("additionalProperties") is False
        assert s["description"]
    assert TOOLS["cancel_booking"].input_model.model_fields == {}
    assert {n for n, t in TOOLS.items() if t.writes} == {
        "confirm_pickup", "record_eta_update", "hold_window", "request_booking", "release_hold", "prepare_cancel",
        "cancel_booking", "join_waitlist", "accept_offer", "report_facility_status", "escalate_to_ops"}


def test_idempotency_key_is_deterministic_and_canonical(kit, two):
    c = kit.ctx(two[0], msg="MSG-K1")
    k1 = idempotency_key(c, "hold_window", {"b": 1, "a": 2})
    assert k1 == idempotency_key(c, "hold_window", {"a": 2, "b": 1})
    assert re.fullmatch(r"chat:MSG-K1:hold_window:[0-9a-f]{16}", k1)
    assert k1 != idempotency_key(c, "hold_window", {"a": 2, "b": 2})
    assert k1 != idempotency_key(kit.ctx(two[0], msg="MSG-K2"), "hold_window", {"a": 2, "b": 1})


def test_option_id_round_trip_and_garbage():
    oid = encode_option_id("FAC-X", ist(9))
    assert decode_option_id(oid) == ("FAC-X", ist(9), None)  # an old 2-part id still decodes (no dock)
    assert decode_option_id(encode_option_id("FAC-X", ist(9), "DOCK-2")) == ("FAC-X", ist(9), "DOCK-2")
    assert decode_option_id("OPT-AAAAAAAAAA") is None and decode_option_id("nope") is None


def test_unknown_tool_and_json_string_args(kit, two):
    ctx = kit.ctx(two[0])
    assert call_tool(ctx, "make_coffee", {}).outcome == "UNKNOWN_TOOL"
    assert call_tool(ctx, "get_booking_status", "{not json").outcome == "SCHEMA_ERROR"
    assert call_tool(ctx, "get_booking_status", json.dumps({"shipment_id": two[0]})).outcome == "OK"


# ------------------------------------------------------------------------------------------ malformed / ownership
BAD_ARGS = [
    ("get_booking_status", {"shipment_id": "x" * 41}),
    ("get_booking_status", {"driver_id": "DRV-1"}),
    ("confirm_pickup", {"departure_ts": "2026-08-10T06:00:00"}),            # naive datetime
    ("confirm_pickup", {"reported_order_reference": "x" * 65}),
    ("confirm_pickup", {"reported_order_reference": "not valid!!"}),         # config pattern
    ("record_eta_update", {}),                                              # neither eta nor delay
    ("record_eta_update", {"delay_minutes": 30, "declared_eta_ts": "2026-08-10T09:00:00+05:30"}),
    ("record_eta_update", {"delay_minutes": 30, "confidence": "CERTAIN"}),  # wrong enum
    ("record_eta_update", {"delay_minutes": 30, "note": "n" * 201}),        # config note length
    ("record_eta_update", {"delay_minutes": 0}),
    ("record_eta_update", {"delay_minutes": 99999}),                        # above config max
    ("record_eta_update", {"delay_minutes": 30, "explicit_yes": True}),
    ("check_booking_risk", {"x": 1}),
    ("search_window_options", {"after": "yesterday"}),
    ("hold_window", {}),
    ("hold_window", {"option_id": "9:00"}),
    ("hold_window", {"option_id": "OPT-AAAAAAAAAA", "idempotency_key": "k"}),
    ("request_booking", {"claim_id": "not-a-uuid"}),
    ("release_hold", {"claim_id": 7}),
    ("prepare_cancel", {"claim_id": "1" * 40}),
    ("cancel_booking", {"token": "abc"}),                                   # the LLM has no token argument
    ("cancel_booking", {"explicit_yes": True}),
    ("join_waitlist", {}),
    ("accept_offer", {"entry_id": 0}),
    ("accept_offer", {"entry_id": "one"}),
    ("report_facility_status", {"status": "ARRIVED"}),
    ("report_facility_status", {"status": "GATE_IN", "dock_code": "D 1; drop"}),
    ("report_facility_status", {"status": "GATE_IN", "reported_time": "10:00"}),
    ("escalate_to_ops", {"trigger_code": "E1", "summary_code": "X_Y_Z"}),    # not an agent trigger
    ("escalate_to_ops", {"trigger_code": "E4", "summary_code": "has spaces"}),
    ("escalate_to_ops", {"trigger_code": "E4", "summary_code": "NO_WINDOW", "facts": {"k": {"nested": 1}}}),
]


@pytest.mark.parametrize("name,raw", BAD_ARGS, ids=[f"{n}-{i}" for i, (n, _) in enumerate(BAD_ARGS)])
def test_malformed_args_are_schema_errors_and_write_nothing(kit, two, name, raw):
    sid = two[0]
    before = kit.counts(sid)
    out = kit.call(name, sid, raw)
    assert out.outcome == "SCHEMA_ERROR" and out.field_errors
    assert kit.counts(sid) == before
    assert "x" * 20 not in out.model_dump_json()  # supplied values are never echoed


def test_escalate_never_stores_or_echoes_free_text(kit, two):
    out = kit.call("escalate_to_ops", two[0], {"trigger_code": "E4", "summary_code": "NO_WINDOW",
                                               "facts": {"reason_code": "my truck broke at the toll"}})
    assert out.outcome == "ESCALATED" and "toll" not in out.model_dump_json()
    row = kit.w.one("SELECT handoff::text h FROM escalations WHERE escalation_id = :e", e=out.escalation_id)
    assert "toll" not in row["h"]


def other_args(name, claim_id, entry_id, option):
    return {
        "get_booking_status": {}, "confirm_pickup": {}, "record_eta_update": {"delay_minutes": 30},
        "check_booking_risk": {}, "search_window_options": {}, "hold_window": {"option_id": option},
        "request_booking": {"claim_id": claim_id}, "release_hold": {"claim_id": claim_id},
        "prepare_cancel": {"claim_id": claim_id}, "join_waitlist": {"option_id": option},
        "accept_offer": {"entry_id": entry_id}, "report_facility_status": {"status": "GATE_IN"},
        "escalate_to_ops": {"trigger_code": "E4", "summary_code": "NO_WINDOW"},
    }[name]


OWNED = ["get_booking_status", "confirm_pickup", "record_eta_update", "check_booking_risk", "search_window_options",
         "hold_window", "request_booking", "release_hold", "prepare_cancel", "join_waitlist", "accept_offer",
         "report_facility_status", "escalate_to_ops"]


@pytest.mark.parametrize("name", OWNED)
def test_another_drivers_shipment_claim_or_entry_is_not_yours_and_nothing_is_written(kit, two, name):
    mine, theirs = two
    their_claim = kit.hold(theirs, 9).claim_id
    with kit.e.begin() as c:  # an entry of the other driver (any status: ownership is checked first)
        entry = c.execute(text("INSERT INTO waitlist_entries (shipment_id, facility_id, window_start, window_end, status, joined_at) "
                               "VALUES (:s, :f, :a, :b, 'OFFERED', :now) RETURNING id"),
                          {"s": theirs, "f": kit.w.facility_id, "a": ist(11), "b": ist(12), "now": NOW}).scalar_one()
    cases = [{"shipment_id": theirs}]
    if name in ("request_booking", "release_hold", "prepare_cancel"):
        cases.append({"claim_id": their_claim})
    if name == "accept_offer":
        cases = [{"entry_id": entry}, {"shipment_id": theirs}]
    for extra in cases:
        raw = {**other_args(name, their_claim, entry, kit.option(11)), **extra}
        before_t, before_m = kit.counts(theirs), kit.counts(mine)
        out = kit.call(name, mine, raw)
        assert out.outcome == "NOT_YOUR_SHIPMENT", (name, extra, out)
        assert kit.counts(theirs) == before_t and kit.counts(mine) == before_m
        assert theirs not in out.model_dump_json() and their_claim not in out.model_dump_json()
    assert kit.w.claim(their_claim)["status"] == "HELD"


def test_unknown_shipment_and_claim_look_the_same_as_someone_elses(kit, two):
    assert kit.call("get_booking_status", two[0], {"shipment_id": "SHP-NOPE"}).outcome == "NOT_YOUR_SHIPMENT"
    assert kit.call("release_hold", two[0], {"claim_id": "11111111-1111-1111-1111-111111111111"}).outcome == "NOT_YOUR_SHIPMENT"


def test_cancel_booking_with_another_drivers_token_is_not_yours(kit, two):
    mine, theirs = two
    kit.confirmed(theirs, 10)
    tok = kit.call("prepare_cancel", theirs, {}).token
    out = kit.call("cancel_booking", mine, {}, pending_cancel_token=tok, explicit_yes=True)
    assert out.outcome == "NOT_YOUR_SHIPMENT"
    assert kit.w.one("SELECT status FROM capacity_claims WHERE shipment_id = :s AND run_index = 0", s=theirs)["status"] == "CONFIRMED"


# ------------------------------------------------------------------------------------------ context + status
def test_get_driver_context_one_open_load(kit, two):
    out = kit.call("get_driver_context", two[0])
    assert out.outcome == "OK" and not out.needs_shipment_choice
    (s,) = out.shipments
    assert s.shipment_id == two[0] and s.booking.state == "NONE" and s.status == "IN_TRANSIT"
    assert s.destination_facility_id == kit.w.facility_id


def test_get_driver_context_ambiguous_load_and_binding(cap_engine):
    """Seed DRV004 has SHP1004 and SHP1020: the agent must ask which load."""
    clock = FakeClock(SEED_CLOCK_START)
    ctx = ToolContext(engine=cap_engine, clock=clock, settings=Settings(), driver_id="DRV004", thread_id="THR010", message_id="MSG-AMB1")
    out = call_tool(ctx, "get_driver_context", {})
    assert out.needs_shipment_choice and out.outcome == "NEEDS_SHIPMENT_CHOICE"
    assert {s.shipment_id for s in out.shipments} == {"SHP1004", "SHP1020"}
    amb = call_tool(ctx, "get_booking_status", {})
    assert amb.outcome == "NEEDS_SHIPMENT_CHOICE"
    assert call_tool(ctx, "check_booking_risk", {}).outcome == "NEEDS_SHIPMENT_CHOICE"
    assert call_tool(ctx, "get_booking_status", {"shipment_id": "SHP1020"}).shipment_id == "SHP1020"
    from dataclasses import replace
    bound = replace(ctx, shipment_id="SHP1004")
    assert call_tool(bound, "get_booking_status", {}).shipment_id == "SHP1004"
    assert "priority" not in out.model_dump_json().lower()


def test_cancelled_shipment_is_reported_and_no_booking_tool_succeeds(cap_engine):
    clock = FakeClock(SEED_CLOCK_START)
    ctx = ToolContext(engine=cap_engine, clock=clock, settings=Settings(), driver_id="DRV008", thread_id="THR012", message_id="MSG-CXL1")
    out = call_tool(ctx, "get_driver_context", {})
    assert out.outcome == "NO_OPEN_SHIPMENT"
    assert {s.shipment_id for s in out.shipments} == {"SHP1008", "SHP1019"} and all(s.recently_cancelled for s in out.shipments)
    st = call_tool(ctx, "get_booking_status", {"shipment_id": "SHP1019"})
    assert st.shipment_status == "CANCELLED" and st.booking.state in ("NONE", "CANCELLED") and st.latest_eta is None
    option = encode_option_id("FAC-JAI-01", SEED_CLOCK_START + timedelta(hours=3))
    for name, raw in [("hold_window", {"option_id": option}), ("search_window_options", {}),
                      ("join_waitlist", {"option_id": option})]:
        o = call_tool(ctx, name, {"shipment_id": "SHP1019", **raw})
        assert o.outcome == "ORDER_NOT_BOOKABLE" and "SHIPMENT_CANCELLED" in o.reasons, (name, o)
    for name in ("request_booking", "release_hold", "prepare_cancel"):
        assert call_tool(ctx, name, {"shipment_id": "SHP1019"}).outcome == "NO_BOOKING"
    for name, raw in [("confirm_pickup", {}), ("record_eta_update", {"delay_minutes": 10})]:
        assert call_tool(ctx, name, {"shipment_id": "SHP1019", **raw}).outcome == "SHIPMENT_CLOSED"


def test_seeded_booking_status_hides_dock_until_confirmed_and_never_shows_priority(cap_engine):
    clock = FakeClock(SEED_CLOCK_START)
    with cap_engine.connect() as c:
        rows = c.execute(text("SELECT s.shipment_id, s.driver_id, k.status FROM capacity_claims k JOIN shipments s USING (shipment_id) "
                              "WHERE k.run_index = 0 AND k.status IN ('REQUESTED','CONFIRMED')")).mappings().all()
    seen = set()
    for r in rows:
        ctx = ToolContext(engine=cap_engine, clock=clock, settings=Settings(), driver_id=r["driver_id"], thread_id="T", message_id="M")
        out = call_tool(ctx, "get_booking_status", {"shipment_id": r["shipment_id"]})
        assert out.outcome == "OK"
        seen.add(out.booking.state)
        assert (out.booking.dock_code is not None) == (out.booking.state == "CONFIRMED"), out.booking
        assert "priority" not in out.model_dump_json().lower()
    assert {"REQUESTED", "CONFIRMED"} <= seen


def test_booking_status_lifecycle_dock_only_when_confirmed(kit, two):
    sid, other = two
    assert kit.call("get_booking_status", sid).booking.state == "NONE"
    held = kit.hold(sid, 9)
    st = kit.call("get_booking_status", sid)
    assert st.booking.state == "HELD" and st.booking.dock_code is None and st.booking.expires_at
    assert st.booking.arrive_by == ist(8, 50)
    assert st.booking.window_start == ist(9) and st.booking.window_end == ist(10) and st.booking.slot_count == 1
    kit.call("request_booking", sid)
    st = kit.call("get_booking_status", sid)
    assert st.booking.state == "REQUESTED" and st.booking.dock_code is None
    kit.confirm(held.claim_id)
    st = kit.call("get_booking_status", sid)
    assert st.booking.state == "CONFIRMED" and st.booking.dock_code in ("D1", "D2", "D3")
    assert st.latest_eta.source in ("ORIGINAL_PLAN", "DEPARTURE_ADJUSTED", "NOT_DEPARTED", "DEPARTED_NO_PLAN")
    assert st.pending_cancel_expires_at is None
    kit.call("prepare_cancel", sid)
    assert kit.call("get_booking_status", sid).pending_cancel_expires_at == NOW + timedelta(minutes=kit.s.cancel_token_min)
    assert "priority" not in st.model_dump_json().lower()
    assert kit.call("get_booking_status", other).booking.state == "NONE"


# ------------------------------------------------------------------------------------------ pickup
def test_confirm_pickup_accepted_mismatch_and_replay(kit, two):
    sid, other = two
    with kit.e.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'ASSIGNED', actual_departure_ts = NULL WHERE shipment_id IN (:a, :b)"),
                  {"a": sid, "b": other})
    msg = "MSG-PICK1"
    out = kit.call("confirm_pickup", sid, {"reported_order_reference": kit.w.one("SELECT order_reference r FROM shipments WHERE shipment_id=:s", s=sid)["r"]}, msg=msg)
    assert out.outcome == "ACCEPTED" and out.escalation_id is None
    again = kit.call("confirm_pickup", sid, {"reported_order_reference": kit.w.one("SELECT order_reference r FROM shipments WHERE shipment_id=:s", s=sid)["r"]}, msg=msg)
    assert again.outcome == "ACCEPTED" and again.replayed
    assert kit.w.count("pickup_events", "shipment_id = :s", s=sid) == 1
    assert kit.w.one("SELECT current_status st FROM shipments WHERE shipment_id=:s", s=sid)["st"] == "IN_TRANSIT"
    assert kit.w.one("SELECT source, recorded_by FROM pickup_events WHERE shipment_id=:s", s=sid) == {"source": "DRIVER_CHAT", "recorded_by": kit.driver(sid)}
    bad = kit.call("confirm_pickup", other, {"reported_order_reference": "ORD-WRONG-1"})
    assert bad.outcome == "ORDER_MISMATCH" and bad.escalation_id
    assert kit.w.one("SELECT current_status st FROM shipments WHERE shipment_id=:s", s=other)["st"] == "ASSIGNED"
    future = kit.call("confirm_pickup", other, {"departure_ts": (NOW + timedelta(hours=2)).isoformat()})
    assert future.outcome == "INVALID_ARGUMENT"


# ------------------------------------------------------------------------------------------ ETA + risk
def test_record_eta_update_effective_eta_risk_and_replay(kit, two):
    sid, _ = two
    st0 = kit.call("check_booking_risk", sid)
    assert st0.outcome == "NO_BOOKING"
    kit.confirmed(sid, 9)
    assert kit.call("check_booking_risk", sid).booking_risk in ("OK", "AT_RISK")
    msg = "MSG-ETA1"
    declared = ist(12, 30).isoformat()
    out = kit.call("record_eta_update", sid, {"declared_eta_ts": declared, "confidence": "HIGH", "delay_reason_code": "TRAFFIC",
                                              "note": "jam near bypass"}, msg=msg)
    assert out.outcome == "RECORDED" and out.effective_eta.point == ist(12, 30) and out.effective_eta.source == "DRIVER_DECLARED"
    assert out.booking_risk == "AT_RISK" and "ETA_TOO_LATE" in out.risk_reasons
    row = kit.w.one("SELECT source_type, reported_by_driver_id d, note, delay_reason_code r, confidence_code c FROM eta_updates WHERE shipment_id=:s", s=sid)
    assert row == {"source_type": "DRIVER_DECLARED", "d": kit.driver(sid), "note": "jam near bypass", "r": "TRAFFIC", "c": "HIGH"}
    again = kit.call("record_eta_update", sid, {"declared_eta_ts": declared, "confidence": "HIGH", "delay_reason_code": "TRAFFIC",
                                                "note": "jam near bypass"}, msg=msg)
    assert again.replayed and again.outcome == "RECORDED"
    assert kit.w.count("eta_updates", "shipment_id = :s", s=sid) == 1
    risk = kit.call("check_booking_risk", sid)
    assert risk.outcome == "AT_RISK" and risk.latest_eta.point == ist(12, 30) and risk.booking.state == "CONFIRMED"


def test_record_eta_update_by_delay_minutes_and_bounds(kit, two):
    sid, other = two
    original = kit.w.one("SELECT original_eta_ts t FROM shipments WHERE shipment_id=:s", s=sid)["t"]
    out = kit.call("record_eta_update", sid, {"delay_minutes": 90})
    assert out.outcome == "RECORDED" and out.effective_eta.point == original + timedelta(minutes=90)
    assert kit.call("record_eta_update", other, {"declared_eta_ts": (NOW + timedelta(days=3)).isoformat()}).outcome == "INVALID_ARGUMENT"
    assert kit.w.count("eta_updates", "shipment_id = :s", s=other) == 0
    # a different message with the same arguments is a new update (not a replay)
    kit.c.advance(minutes=5)
    assert kit.call("record_eta_update", sid, {"delay_minutes": 90}).replayed is False
    assert kit.w.count("eta_updates", "shipment_id = :s", s=sid) == 2


# ------------------------------------------------------------------------------------------ search + hold flow
def test_search_options_reserves_nothing_and_is_driver_safe(kit, two):
    sid, _ = two
    before = kit.counts(sid)
    out = kit.call("search_window_options", sid)
    assert out.outcome == "OPTIONS" and 1 <= len(out.options) <= kit.s.max_options_shown
    assert kit.counts(sid) == before and kit.w.count("capacity_claims", "facility_id = :f", f=kit.w.facility_id) == 0
    for o in out.options:
        assert decode_option_id(o.option_id)[:2] == (kit.w.facility_id, o.window_start)
        assert o.window_end > o.window_start and o.slot_count >= 1
    dumped = out.model_dump_json().lower()
    assert "priority" not in dumped and all(o.dock for o in out.options)  # dock + date are offered by decision
    assert [o.window_start for o in out.options] == sorted(o.window_start for o in out.options)


def test_search_options_none_and_not_bookable(kit, two):
    sid, other = two
    far = kit.call("search_window_options", sid, {"after": ist(9, day=20).isoformat()})
    assert far.outcome == "NO_FEASIBLE_WINDOW" and far.reasons and far.options == []
    kit.w.invalidate(other)
    bad = kit.call("search_window_options", other)
    assert bad.outcome == "ORDER_NOT_BOOKABLE" and "ORDER_INVALID" in bad.reasons


def test_hold_request_release_flow_and_replay(kit, two):
    sid, other = two
    msg = "MSG-HOLD1"
    h = kit.call("hold_window", sid, {"option_id": kit.option(9)}, msg=msg)
    assert h.outcome == "HELD" and h.claim_id and h.status == "HELD" and h.expires_at == NOW + timedelta(minutes=kit.s.hold_ttl_min)
    assert h.window_start == ist(9) and h.window_end == ist(10) and "dock" not in h.model_dump_json().lower()
    h2 = kit.call("hold_window", sid, {"option_id": kit.option(9)}, msg=msg)
    assert h2.replayed and h2.claim_id == h.claim_id
    assert kit.w.count("capacity_claims", "shipment_id = :s", s=sid) == 1
    key_row = kit.w.one("SELECT count(*) n FROM idempotency_keys WHERE key LIKE :k", k=f"chat:{msg}:hold_window:%")
    assert key_row["n"] == 1
    r = kit.call("release_hold", sid, {"claim_id": h.claim_id}, msg="MSG-REL1")
    assert r.outcome == "RELEASED" and kit.w.claim(h.claim_id)["status"] == "RELEASED"
    again = kit.call("release_hold", sid, {}, msg="MSG-REL2")
    assert again.outcome == "NO_BOOKING"
    late = kit.call("release_hold", sid, {"claim_id": h.claim_id}, msg="MSG-REL3")
    assert late.outcome == "INVALID_STATE"
    rq = kit.call("request_booking", sid, {"claim_id": h.claim_id})
    assert rq.outcome == "INVALID_STATE"
    h3 = kit.hold(sid, 10)
    q = kit.call("request_booking", sid, {"claim_id": h3.claim_id}, msg="MSG-REQ1")
    assert q.outcome == "REQUESTED" and q.status == "REQUESTED" and q.expires_at is None
    assert kit.call("request_booking", sid, {"claim_id": h3.claim_id}, msg="MSG-REQ1").replayed
    assert kit.w.count("appointments", "shipment_id = :s", s=sid) == 1
    assert kit.call("hold_window", sid, {"option_id": kit.option(11)}).outcome == "REQUEST_PENDING"
    assert kit.call("get_booking_status", other).booking.state == "NONE"


def test_hold_refuses_bad_options_and_taken_windows_with_alternatives(kit, two):
    sid, other = two
    assert kit.call("hold_window", sid, {"option_id": "OPT-" + "A" * 12}).outcome == "INVALID_OPTION"
    foreign = encode_option_id("FAC-JAI-01", ist(9))
    f = kit.call("hold_window", sid, {"option_id": foreign})
    assert f.outcome == "INVALID_OPTION" and "OPTION_WRONG_FACILITY" in f.reasons
    assert kit.w.count("capacity_claims", "facility_id = :f", f=kit.w.facility_id) == 0
    assert kit.call("hold_window", sid, {"option_id": kit.option(9, 30)}).outcome == "NOT_FEASIBLE"
    kit.w.leave_free(9, 1)
    kit.hold(sid, 9)
    taken = kit.call("hold_window", other, {"option_id": kit.option(9)})
    assert taken.outcome == "WINDOW_TAKEN" and taken.alternatives
    assert all(a.window_start != ist(9) for a in taken.alternatives) and len(taken.alternatives) <= kit.s.max_options_shown
    # an alternative's option id is usable as is
    assert kit.call("hold_window", other, {"option_id": taken.alternatives[0].option_id}).outcome == "HELD"


# ------------------------------------------------------------------------------------------ cancel
def test_cancel_needs_token_and_explicit_yes_from_code(kit, two):
    sid, other = two
    cid = kit.confirmed(sid, 9)
    assert kit.call("cancel_booking", sid, {}, explicit_yes=True).reasons == ["NO_PENDING_CANCEL"]
    p = kit.call("prepare_cancel", sid, {}, msg="MSG-PC1")
    assert p.outcome == "CANCEL_PREPARED" and p.token and p.token_expires_at == NOW + timedelta(minutes=kit.s.cancel_token_min)
    assert p.impact.load_left_without_slot is True and p.impact.status == "CONFIRMED"
    assert "dock" not in json.dumps(llm_view("prepare_cancel", p)) and "token" not in llm_view("prepare_cancel", p)
    assert kit.w.claim(cid)["status"] == "CONFIRMED"
    no_yes = kit.call("cancel_booking", sid, {}, pending_cancel_token=p.token, explicit_yes=False, msg="MSG-CN1")
    assert no_yes.outcome == "TOKEN_INVALID" and no_yes.reasons == ["EXPLICIT_YES_REQUIRED"]
    assert kit.w.claim(cid)["status"] == "CONFIRMED"
    assert kit.w.one("SELECT used_at u FROM cancel_confirmations WHERE token = :t", t=p.token)["u"] is None
    bogus = kit.call("cancel_booking", sid, {}, pending_cancel_token="not-a-token", explicit_yes=True)
    assert bogus.outcome == "TOKEN_INVALID" and bogus.reasons == ["TOKEN_NOT_FOUND"]
    done = kit.call("cancel_booking", sid, {}, pending_cancel_token=p.token, explicit_yes=True, msg="MSG-CN2")
    assert done.outcome == "CANCELLED" and done.escalation_id and kit.w.claim(cid)["status"] == "CANCELLED"
    replay = kit.call("cancel_booking", sid, {}, pending_cancel_token=p.token, explicit_yes=True, msg="MSG-CN2")
    assert replay.outcome == "CANCELLED" and replay.replayed
    reuse = kit.call("cancel_booking", sid, {}, pending_cancel_token=p.token, explicit_yes=True, msg="MSG-CN3")
    assert reuse.outcome == "TOKEN_INVALID" and reuse.reasons == ["TOKEN_USED"]


def test_cancel_with_expired_token_and_too_late_escalation(kit, two):
    sid, other = two
    kit.confirmed(sid, 9)
    p = kit.call("prepare_cancel", sid, {})
    kit.c.advance(minutes=kit.s.cancel_token_min + 1)
    out = kit.call("cancel_booking", sid, {}, pending_cancel_token=p.token, explicit_yes=True)
    assert out.outcome == "TOKEN_INVALID" and out.reasons == ["TOKEN_EXPIRED"]
    cid = kit.confirmed(other, 10)
    kit.c.set(ist(10, 5))  # the slot has started: chat may not cancel
    late = kit.call("prepare_cancel", other, {"claim_id": cid})
    assert late.outcome == "ESCALATE" and late.escalation_id and late.token is None and "SLOT_STARTED" in late.reasons
    assert kit.w.claim(cid)["status"] == "CONFIRMED"


def test_prepare_cancel_replay_and_requested_booking(kit, two):
    sid, _ = two
    kit.requested(sid, 9)
    a = kit.call("prepare_cancel", sid, {}, msg="MSG-PCR")
    b = kit.call("prepare_cancel", sid, {}, msg="MSG-PCR")
    assert a.outcome == "CANCEL_PREPARED" and b.replayed and a.token == b.token
    assert kit.w.count("cancel_confirmations", "shipment_id = :s", s=sid) == 1


# ------------------------------------------------------------------------------------------ waiting list
def test_waitlist_join_offer_accept_and_replay(kit, make_world, cap_engine, clock, settings):
    w = make_world(docks=1)
    k = Kit(w, cap_engine, clock, settings)
    first, second = w.shipments(2)
    k.hold(first, 9)
    join = k.call("join_waitlist", second, {"option_id": k.option(9)}, msg="MSG-JW1")
    assert join.outcome == "WAITING" and join.position == 1 and join.entry_id and join.window_start == ist(9)
    again = k.call("join_waitlist", second, {"option_id": k.option(9)}, msg="MSG-JW1")
    assert again.replayed and again.entry_id == join.entry_id and w.count("waitlist_entries", "shipment_id = :s", s=second) == 1
    dup = k.call("join_waitlist", second, {"option_id": k.option(9)}, msg="MSG-JW2")
    assert dup.outcome == "ALREADY_WAITING"
    free = k.call("join_waitlist", second, {"option_id": k.option(11)})
    assert free.outcome == "WINDOW_AVAILABLE"
    st = k.call("get_booking_status", second)
    assert st.waitlist.entry_id == join.entry_id and st.waitlist.status == "WAITING" and st.waitlist.position == 1
    assert k.call("accept_offer", second, {}).outcome == "NOT_OFFERED"
    # window frees up; the sweeper's offer is simulated by setting the entry state
    assert k.call("release_hold", first, {}).outcome == "RELEASED"
    with cap_engine.begin() as c:
        c.execute(text("UPDATE waitlist_entries SET status = 'OFFERED', offered_at = :now, offer_expires_at = :exp WHERE id = :i"),
                  {"now": NOW, "exp": NOW + timedelta(minutes=3), "i": join.entry_id})
    assert k.call("get_booking_status", second).waitlist.status == "OFFERED"
    assert k.call("accept_offer", first, {"entry_id": join.entry_id}).outcome == "NOT_YOUR_SHIPMENT"
    acc = k.call("accept_offer", second, {"entry_id": join.entry_id}, msg="MSG-AO1")
    assert acc.outcome == "HELD" and acc.claim_id and acc.entry_id == join.entry_id and "dock" not in acc.model_dump_json().lower()
    assert w.claim(acc.claim_id)["status"] == "HELD"
    rep = k.call("accept_offer", second, {"entry_id": join.entry_id}, msg="MSG-AO1")
    assert rep.outcome == "HELD" and rep.replayed and rep.claim_id == acc.claim_id
    assert w.count("capacity_claims", "shipment_id = :s", s=second) == 1


def test_accept_offer_expired_and_window_taken(kit, two):
    sid, other = two
    with kit.e.begin() as c:
        eid = c.execute(text("INSERT INTO waitlist_entries (shipment_id, facility_id, window_start, window_end, status, joined_at, offered_at, offer_expires_at) "
                             "VALUES (:s, :f, :a, :b, 'OFFERED', :now, :now, :exp) RETURNING id"),
                        {"s": sid, "f": kit.w.facility_id, "a": ist(12), "b": ist(13), "now": NOW, "exp": NOW + timedelta(minutes=3)}).scalar_one()
    kit.c.advance(minutes=4)
    assert kit.call("accept_offer", sid, {}).outcome == "OFFER_EXPIRED"
    assert kit.w.count("capacity_claims", "shipment_id = :s", s=sid) == 0


# ------------------------------------------------------------------------------------------ facility report
def test_report_facility_status_is_stored_beside_the_record_and_moves_nothing(kit, two):
    sid, other = two
    cid = kit.confirmed(sid, 9)
    with kit.e.begin() as c:
        c.execute(text("INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, sender_reference, message_text, message_ts) "
                       "VALUES ('MSG-RPT1', :t, 'DRIVER', :d, 'at the gate', :now)"), {"t": kit.thread(kit.driver(sid)), "d": kit.driver(sid), "now": NOW})

    def watched():
        return (kit.w.one("SELECT current_status st FROM shipments WHERE shipment_id=:s", s=sid),
                kit.w.count("facility_events", "shipment_id = :s", s=sid), kit.w.count("facility_checkins", "shipment_id = :s", s=sid),
                dict(kit.w.claim(cid)), dict(kit.w.appt(kit.w.claim(cid)["appointment_id"])))

    before = watched()
    out = kit.call("report_facility_status", sid, {"status": "GATE_IN", "dock_code": "d1", "reported_time": ist(5, 55).isoformat()}, msg="MSG-RPT1")
    assert out.outcome == "RECORDED" and out.noted_at == ist(5, 55) and out.dock_code == "D1" and out.report_type == "GATE_IN"
    row = kit.w.one("SELECT report_type, driver_id, facility_id, reported_dock_code, chat_message_id FROM driver_facility_reports WHERE shipment_id=:s", s=sid)
    assert row == {"report_type": "GATE_IN", "driver_id": kit.driver(sid), "facility_id": kit.w.facility_id,
                   "reported_dock_code": "D1", "chat_message_id": "MSG-RPT1"}
    again = kit.call("report_facility_status", sid, {"status": "GATE_IN", "dock_code": "d1", "reported_time": ist(5, 55).isoformat()}, msg="MSG-RPT1")
    assert again.replayed and again.report_id == out.report_id
    assert kit.w.count("driver_facility_reports", "shipment_id = :s", s=sid) == 1
    for st in ("DOCK_IN", "DELIVERED"):
        assert kit.call("report_facility_status", sid, {"status": st}).outcome == "RECORDED"
    assert watched() == before
    assert kit.call("report_facility_status", sid, {"status": "DOCK_IN", "dock_code": "D99"}).reasons == ["UNKNOWN_DOCK"]
    assert kit.call("report_facility_status", sid, {"status": "DOCK_IN", "reported_time": (NOW + timedelta(hours=3)).isoformat()}).outcome == "INVALID_ARGUMENT"
    assert kit.w.count("driver_facility_reports", "shipment_id = :s", s=other) == 0


# ------------------------------------------------------------------------------------------ escalation
def test_escalate_builds_handoff_from_db_state(kit, two):
    sid, other = two
    cid = kit.confirmed(sid, 9)
    kit.call("record_eta_update", sid, {"declared_eta_ts": ist(12).isoformat()})
    ctx = kit.ctx(sid, msg="MSG-ESC1", recent_tool_results=({"tool": "search_window_options", "outcome": "NO_FEASIBLE_WINDOW", "reasons": ["NO_FREE_FEASIBLE_RUN"]},))
    raw = {"trigger_code": "E4", "summary_code": "PRIORITY_NO_WINDOW", "facts": {"reason_code": "NO_WINDOW", "delay_minutes": 120},
           "options_tried": ["WINDOW_12_00", "WINDOW_13_00"]}
    out = call_tool(ctx, "escalate_to_ops", raw)
    assert out.outcome == "ESCALATED" and out.escalation_id
    row = kit.w.one("SELECT trigger_code, trigger_detail, thread_id, driver_id, shipment_id, status, handoff FROM escalations WHERE escalation_id = :e", e=out.escalation_id)
    assert (row["trigger_code"], row["thread_id"], row["driver_id"], row["shipment_id"], row["status"]) == ("E4", ctx.thread_id, kit.driver(sid), sid, "OPEN")
    h = row["handoff"]
    assert h["summary_code"] == "PRIORITY_NO_WINDOW" and h["options_tried"] == ["WINDOW_12_00", "WINDOW_13_00"]
    f = h["facts"]
    assert f["thread_id"] == ctx.thread_id and f["driver_message_ids"] == ["MSG-ESC1"] and f["delay_minutes"] == 120
    assert f["booking_snapshot"]["state"] == "CONFIRMED" and f["booking_snapshot"]["claim_id"] == cid
    assert f["latest_eta"]["source"] == "DRIVER_DECLARED" and f["open_claims"][0]["claim_id"] == cid
    assert f["recent_tool_results"][0]["outcome"] == "NO_FEASIBLE_WINDOW" and f["booking_risk"] == "AT_RISK"
    again = call_tool(ctx, "escalate_to_ops", raw)
    assert again.escalation_id == out.escalation_id
    assert kit.w.count("escalations", "shipment_id = :s AND trigger_code = 'E4'", s=sid) == 1


def test_escalate_agent_unresolved_maps_to_e10_and_works_without_a_shipment(kit, two):
    sid, _ = two
    out = kit.call("escalate_to_ops", sid, {"trigger_code": "AGENT_UNRESOLVED", "summary_code": "LOOP_LIMIT"})
    row = kit.w.one("SELECT trigger_code, trigger_detail FROM escalations WHERE escalation_id=:e", e=out.escalation_id)
    assert row["trigger_code"] == "E10" and row["trigger_detail"].startswith("AGENT_UNRESOLVED")
    # a driver with several loads and none chosen can still ask for a person
    with kit.e.begin() as c:
        c.execute(text("UPDATE shipments SET driver_id = :d WHERE shipment_id = :s"), {"d": kit.driver(sid), "s": two[1]})
    amb = kit.call("escalate_to_ops", sid, {"trigger_code": "E10", "summary_code": "WANTS_PERSON", "facts": {"driver_asked_for_person": True}})
    assert amb.outcome == "ESCALATED" and amb.shipment_id is None
    row = kit.w.one("SELECT shipment_id, thread_id FROM escalations WHERE escalation_id=:e", e=amb.escalation_id)
    assert row["shipment_id"] is None and row["thread_id"]
    with kit.e.begin() as c:
        c.execute(text("UPDATE shipments SET driver_id = :d WHERE shipment_id = :s"), {"d": f"DRV-{two[1].split('SHP-')[1]}", "s": two[1]})


# ------------------------------------------------------------------------------------------ trace + metering
def test_every_call_runs_in_a_span_and_is_metered_without_text(kit, two):
    exp = InMemorySpanExporter()
    configure_tracing(exp)
    try:
        sid = two[0]
        kit.call("get_booking_status", sid)
        kit.call("record_eta_update", sid, {"delay_minutes": 20, "note": "my private note 9876543210"})
        kit.call("hold_window", two[1], {"option_id": "OPT-" + "A" * 12})
        kit.call("get_booking_status", sid, {"shipment_id": "bad id"})
    finally:
        spans = [s for s in exp.get_finished_spans() if s.name.startswith("agent_tool.")]
        configure_tracing(None)
    assert [s.name for s in spans] == ["agent_tool.get_booking_status", "agent_tool.record_eta_update",
                                       "agent_tool.hold_window", "agent_tool.get_booking_status"]
    first = spans[0].attributes
    assert first["shipment_id"] == sid and first["tool"] == "get_booking_status" and first["outcome"] == "OK"
    assert first["thread_id"].startswith("THR-") and "duration_ms" in first
    assert spans[2].attributes["outcome"] == "INVALID_OPTION" and spans[3].attributes["outcome"] == "SCHEMA_ERROR"
    blob = json.dumps([dict(s.attributes) for s in spans], default=str)
    assert "private note" not in blob and "9876543210" not in blob
    with kit.e.connect() as c:
        rows = c.execute(text("SELECT component, unit, quantity, shipment_id, attributes FROM usage_events "
                              "WHERE component = 'agent_tool' AND thread_id = :t ORDER BY id DESC LIMIT 4"),
                         {"t": f"THR-{kit.driver(sid)}"}).mappings().all()
    assert len(rows) >= 3 and all(r["unit"] == "tool_call" for r in rows)
    assert "private note" not in json.dumps([dict(r) for r in rows], default=str)


def test_tool_error_never_raises_and_hides_the_cause(kit, two, monkeypatch):
    from setuhaul.agent_tools import tools as T

    def boom(ctx, args):
        raise RuntimeError("secret dsn postgres://x")

    monkeypatch.setitem(TOOLS, "check_booking_risk", TOOLS["check_booking_risk"].__class__(
        **{**TOOLS["check_booking_risk"].__dict__, "fn": boom}))
    out = kit.call("check_booking_risk", two[0])
    assert out.outcome == "TOOL_ERROR" and out.reasons == ["INTERNAL_ERROR"] and "secret" not in out.model_dump_json()


# ------------------------------------------------------------------------------------------ review fixes
def test_foreign_shipment_id_never_reaches_a_span_or_usage_row(kit, two):
    mine, theirs = two
    exp = InMemorySpanExporter()
    configure_tracing(exp)
    try:
        assert kit.call("get_booking_status", mine, {"shipment_id": theirs}).outcome == "NOT_YOUR_SHIPMENT"
        assert kit.call("get_booking_status", mine, {"shipment_id": "bad id"}).outcome == "SCHEMA_ERROR"
    finally:
        spans = [s for s in exp.get_finished_spans() if s.name.startswith("agent_tool.")]
        configure_tracing(None)
    assert len(spans) == 2 and all(s.attributes["shipment_id"] != theirs for s in spans)
    with kit.e.connect() as c:
        n = c.execute(text("SELECT count(*) FROM usage_events WHERE shipment_id = :s"), {"s": theirs}).scalar_one()
    assert n == 0


def test_bound_load_differing_from_the_named_one_is_a_mismatch(cap_engine):
    from dataclasses import replace
    ctx = ToolContext(engine=cap_engine, clock=FakeClock(SEED_CLOCK_START), settings=Settings(), driver_id="DRV004",
                      thread_id="THR010", message_id="MSG-MM1", shipment_id="SHP1004")
    for name, raw in [("get_booking_status", {"shipment_id": "SHP1020"}), ("check_booking_risk", {"shipment_id": "SHP1020"}),
                      ("record_eta_update", {"shipment_id": "SHP1020", "delay_minutes": 10}),
                      ("prepare_cancel", {"shipment_id": "SHP1020"}), ("report_facility_status", {"shipment_id": "SHP1020", "status": "GATE_IN"})]:
        assert call_tool(ctx, name, raw).outcome == "SHIPMENT_MISMATCH", name
    assert call_tool(ctx, "get_booking_status", {"shipment_id": "SHP1004"}).outcome == "OK"
    assert call_tool(ctx, "get_booking_status", {}).shipment_id == "SHP1004"
    with cap_engine.connect() as c:
        claim = c.execute(text("SELECT claim_id::text FROM capacity_claims WHERE shipment_id = 'SHP1020' LIMIT 1")).scalar_one_or_none()
    if claim:
        assert call_tool(ctx, "release_hold", {"claim_id": claim}).outcome == "SHIPMENT_MISMATCH"


def test_not_your_booking_from_a_service_maps_to_not_your_shipment(kit, two, monkeypatch):
    from setuhaul.agent_tools import tools as T
    from setuhaul.capacity import results as R
    monkeypatch.setattr(T, "cap_hold", lambda *a, **k: R.CapacityResult(R.NOT_YOUR_BOOKING, reasons=("NOT_YOUR_BOOKING",)))
    out = kit.call("hold_window", two[0], {"option_id": kit.option(9)})
    assert out.outcome == "NOT_YOUR_SHIPMENT"


def test_phone_like_and_digit_values_are_rejected_in_facts(kit, two):
    for bad in ("9876543210", "+919876543210", ""):
        out = kit.call("escalate_to_ops", two[0], {"trigger_code": "E4", "summary_code": "NO_WINDOW", "facts": {"reason_code": bad}})
        assert out.outcome == "ESCALATED", bad  # the hand-off happens; the bad value is dropped, never stored
        row = kit.w.one("SELECT handoff::text h FROM escalations WHERE escalation_id = :e", e=out.escalation_id)
        assert not bad or bad not in row["h"], bad
    assert kit.call("escalate_to_ops", two[0], {"trigger_code": "E4", "summary_code": "NO_WINDOW", "facts": {"reason_code": "NO_WINDOW"}}).outcome == "ESCALATED"


def test_escalation_dedupes_on_trigger_and_scope_only(kit, two):
    a = kit.call("escalate_to_ops", two[0], {"trigger_code": "E7", "summary_code": "DATA_CONFLICT_A"})
    b = kit.call("escalate_to_ops", two[0], {"trigger_code": "E7", "summary_code": "DATA_CONFLICT_B"})
    assert a.escalation_id == b.escalation_id
    assert kit.w.one("SELECT handoff->>'summary_code' s FROM escalations WHERE escalation_id=:e", e=a.escalation_id)["s"] == "DATA_CONFLICT_A"


def test_eta_in_the_past_is_refused(kit, two):
    out = kit.call("record_eta_update", two[0], {"declared_eta_ts": (NOW - timedelta(minutes=kit.s.eta_past_tolerance_min + 5)).isoformat()})
    assert out.outcome == "INVALID_ARGUMENT" and out.reasons == ["ETA_IN_PAST"]
    assert kit.w.count("eta_updates", "shipment_id = :s", s=two[0]) == 0
    assert kit.call("record_eta_update", two[0], {"declared_eta_ts": (NOW - timedelta(minutes=10)).isoformat()}).outcome == "RECORDED"


def test_escalation_drops_free_text_extras_but_still_hands_off(kit, two):
    """Unknown / free-text facts and options are dropped (never stored); the hand-off itself still happens."""
    sid = two[0]
    out = kit.call("escalate_to_ops", sid, {"trigger_code": "E7", "summary_code": "ORDER_NOT_READY",
                                           "facts": {"free_text": "my truck broke", "reason_code": "has spaces",
                                                     "delay_minutes": 30},
                                           "options_tried": ["two words", "WINDOW_12_00"]})
    assert out.outcome == "ESCALATED" and out.escalation_id
    row = kit.w.one("SELECT handoff::text h FROM escalations WHERE escalation_id = :e", e=out.escalation_id)
    assert "my truck broke" not in row["h"] and "has spaces" not in row["h"] and "two words" not in row["h"]
    assert "WINDOW_12_00" in row["h"] and '"delay_minutes": 30' in row["h"]
