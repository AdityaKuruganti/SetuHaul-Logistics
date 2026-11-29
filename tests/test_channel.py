"""B10 channel tests: intake de-dup, per-thread ordering, takeover, rate limit, handover-code sign-in, metering, spans.

Real PostgreSQL, FakeClock, ScriptedFakeModel (never a real LLM)."""
from __future__ import annotations

import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text

from setuhaul.agent import Deps, build_runner
from setuhaul.auth import handover
from setuhaul.channel import submit
from setuhaul.channel.intake import message_id_for
from setuhaul.config import Settings
from setuhaul.llm import ScriptedFakeModel, say
from setuhaul.ops import commands as cmd
from setuhaul.tracing import configure_tracing
from tests.agent_rig import *  # noqa: F401,F403
from tests.agent_rig import scripted
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import NOW, key

OPS_USER = SimpleNamespace(user_id=4242, role="OPS")


def runner(rig, model, settings=None):
    _, run = build_runner(Deps(rig.e, rig.c, settings or rig.s, model), rig.saver)
    return run


def send(rig, model, sid, text_in, cmid, *, settings=None, bound=True):
    s = settings or rig.s
    return submit(rig.e, rig.c, s, runner(rig, model, s), driver_id=rig.driver(sid), client_message_id=cmid,
                  text=text_in, shipment_id=sid if bound else None)


def new_code(rig, sid, settings=None, k=None):
    res = cmd.generate_handover_code(rig.e, rig.c, settings or rig.s, user=OPS_USER, shipment_id=sid,
                                     idempotency_key=k or key("hc"), regenerate_reason="test")
    assert res.outcome == "OK", res
    return res.detail["code"]


def reg_of(rig, sid):
    return rig.one("SELECT v.registration_number FROM shipments s JOIN vehicles v USING (vehicle_id) WHERE s.shipment_id = :s", s=sid)


# ------------------------------------------------------------------------------------------------ intake
def test_duplicate_client_message_is_processed_once_and_returns_the_same_reply(rig):
    sid = rig.w.shipments(1)[0]
    model = scripted(say("Hello driver"))
    first = send(rig, model, sid, "hi", "cm-dup-1")
    again = send(rig, model, sid, "hi", "cm-dup-1")
    assert model.calls_made == 1
    assert first.reply == "Hello driver" and again.reply == "Hello driver" and again.status == "REPLAYED"
    assert again.message_id == first.message_id == message_id_for(rig.driver(sid), "cm-dup-1", sid)
    assert rig.one("SELECT count(*) FROM message_intake WHERE message_id = :m", m=first.message_id) == 1
    assert rig.one("SELECT status FROM message_intake WHERE message_id = :m", m=first.message_id) == "DONE"
    assert rig.one("SELECT count(*) FROM chat_messages WHERE chat_message_id = :m", m=first.message_id) == 1


def test_parallel_redelivery_runs_the_graph_once(rig):
    sid = rig.w.shipments(1)[0]
    model = scripted(say("only once"))
    results = []
    ts = [threading.Thread(target=lambda: results.append(send(rig, model, sid, "hi", "cm-par-1"))) for _ in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert model.calls_made == 1 and {r.reply for r in results} == {"only once"}


class RecordingModel(ScriptedFakeModel):
    """Records (text, start, end) of every call and sleeps inside it, so overlapping runs would show."""

    def __init__(self, steps, delay=0.25):
        super().__init__(steps)
        self.delay, self.log = delay, []

    def invoke(self, messages, tools):
        started = time.monotonic()
        said = next(m.content for m in reversed(messages) if isinstance(m, HumanMessage))
        time.sleep(self.delay)
        out = super().invoke(messages, tools)
        self.log.append((said, started, time.monotonic()))
        return out


def test_two_messages_on_one_thread_run_in_order_without_overlap(rig):
    sid = rig.w.shipments(1)[0]
    model = RecordingModel([say("r1"), say("r2")])
    out = {}

    def go(name, cmid, delay):
        time.sleep(delay)
        out[name] = send(rig, model, sid, name, cmid)

    ts = [threading.Thread(target=go, args=("first message", "cm-ord-1", 0.0)),
          threading.Thread(target=go, args=("second message", "cm-ord-2", 0.08))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert [x[0] for x in model.log] == ["first message", "second message"]
    assert model.log[0][2] <= model.log[1][1], "the second run started before the first one finished"
    assert out["first message"].reply == "r1" and out["second message"].reply == "r2"
    a, b = (rig.one("SELECT intake_id FROM message_intake WHERE message_id = :m", m=out[n].message_id)
            for n in ("first message", "second message"))
    assert a < b


# ------------------------------------------------------------------------------------------------ takeover
def test_takeover_forwards_without_the_llm_and_release_returns_to_the_bot(rig):
    sid = rig.w.shipments(1)[0]
    d = rig.driver(sid)
    send(rig, scripted(say("hi there")), sid, "hello", "cm-tk-0")
    thread_id = rig.one("SELECT thread_id FROM chat_threads WHERE driver_id = :d AND shipment_id = :s", d=d, s=sid)

    on = cmd.take_over_thread(rig.e, rig.c, user=OPS_USER, thread_id=thread_id, idempotency_key=key("t"))
    assert on.outcome == "OK"
    model = scripted()
    res = send(rig, model, sid, "where is my slot?", "cm-tk-1")
    assert model.calls_made == 0 and res.outcome == "TAKEOVER_FORWARDED" and res.status == "OK"
    assert rig.one("SELECT count(*) FROM outbox WHERE event_type = 'TAKEOVER_MESSAGE' AND dedupe_key = :k",
                   k=f"takeover:{res.message_id}") == 0  # Q12: not enqueued; requires_human_review below is the signal
    assert rig.one("SELECT requires_human_review FROM chat_messages WHERE chat_message_id = :m", m=res.message_id)

    # another ops user cannot silently steal it; the holder can reply and the driver sees it
    other = SimpleNamespace(user_id=777, role="OPS")
    assert cmd.take_over_thread(rig.e, rig.c, user=other, thread_id=thread_id, idempotency_key=key("t")).outcome == "ALREADY_TAKEN"
    sent = cmd.ops_send_message(rig.e, rig.c, rig.s, user=OPS_USER, thread_id=thread_id, message="On my way to help",
                                idempotency_key=key("m"))
    assert sent.outcome == "OK"
    assert rig.one("SELECT sender_type FROM chat_messages WHERE chat_message_id = :m", m=sent.entity_id) == "OPERATIONS"
    audit = rig.q("SELECT action, before::text AS b, after::text AS a, reason FROM audit_log WHERE entity_id = :t ORDER BY id", t=thread_id)
    assert [r["action"] for r in audit] == ["THREAD_TAKEN_OVER", "OPS_MESSAGE_SENT"]
    assert all("On my way" not in str(dict(r)) for r in audit)  # no message text in the audit log

    rel = cmd.release_thread(rig.e, rig.c, user=other, thread_id=thread_id, idempotency_key=key("r"))
    assert rel.outcome == "OK"
    model = scripted(say("Back with the bot"))
    again = send(rig, model, sid, "hello again", "cm-tk-2")
    assert model.calls_made == 1 and again.reply == "Back with the bot"
    assert cmd.ops_send_message(rig.e, rig.c, rig.s, user=OPS_USER, thread_id=thread_id, message="x",
                                idempotency_key=key("m")).outcome == "INVALID_STATE"


def test_takeover_command_is_idempotent(rig):
    sid = rig.w.shipments(1)[0]
    send(rig, scripted(say("hi")), sid, "hello", "cm-tki-0")
    thread_id = rig.one("SELECT thread_id FROM chat_threads WHERE shipment_id = :s", s=sid)
    k = key("same")
    a = cmd.take_over_thread(rig.e, rig.c, user=OPS_USER, thread_id=thread_id, idempotency_key=k)
    b = cmd.take_over_thread(rig.e, rig.c, user=OPS_USER, thread_id=thread_id, idempotency_key=k)
    assert a.outcome == b.outcome == "OK" and b.replayed
    assert rig.one("SELECT count(*) FROM audit_log WHERE entity_id = :t AND action = 'THREAD_TAKEN_OVER'", t=thread_id) == 1


# ------------------------------------------------------------------------------------------------ rate limit
def test_rate_limit_returns_429_after_the_configured_count(rig):
    sid = rig.w.shipments(1)[0]
    s = rig.s.model_copy(update={"driver_msg_rate_per_min": 3})
    model = scripted(say("a"), say("b"), say("c"))
    for i in range(3):
        assert send(rig, model, sid, f"m{i}", f"cm-rl-{i}", settings=s).status == "OK"
    limited = send(rig, model, sid, "m3", "cm-rl-3", settings=s)
    assert limited.status == "RATE_LIMITED" and limited.http_status == 429 and model.calls_made == 3
    assert send(rig, model, sid, "m0", "cm-rl-0", settings=s).status == "REPLAYED"  # a redelivery is not limited
    rig.c.advance(minutes=2)
    assert send(rig, scripted(say("d")), sid, "later", "cm-rl-4", settings=s).status == "OK"
    rig.c.set(NOW)


def test_invalid_and_oversized_messages_are_refused_before_anything_is_stored(rig):
    sid = rig.w.shipments(1)[0]
    model = scripted()
    assert send(rig, model, sid, "   ", "cm-bad-1").http_status == 400
    assert send(rig, model, sid, "x" * (rig.s.max_driver_message_chars + 1), "cm-bad-2").http_status == 413
    assert send(rig, model, sid, "hi", "bad id with spaces").http_status == 400
    assert rig.one("SELECT count(*) FROM message_intake WHERE driver_id = :d", d=rig.driver(sid)) == 0


def test_a_failed_turn_can_be_redelivered(rig):
    sid = rig.w.shipments(1)[0]

    def boom(**kw):
        raise RuntimeError("graph down")

    res = submit(rig.e, rig.c, rig.s, boom, driver_id=rig.driver(sid), client_message_id="cm-fail-1", text="hi",
                 shipment_id=sid)
    assert res.status == "FAILED" and res.http_status == 502
    assert rig.one("SELECT status FROM message_intake WHERE message_id = :m", m=res.message_id) == "FAILED"
    ok = send(rig, scripted(say("recovered")), sid, "hi", "cm-fail-1")
    assert ok.status == "OK" and ok.reply == "recovered"


# ------------------------------------------------------------------------------------------------ handover sign-in
def sign_in(rig, code, truck, ip=None, settings=None):
    """A fresh client address per call unless the test names one (the client lockout is shared database state)."""
    return handover.sign_in(rig.e, rig.c, settings or rig.s, code=code, truck=truck, client_ip=ip or key("ip"))


def test_sign_in_with_code_and_truck_creates_a_session_bound_to_the_shipment(rig):
    sid = rig.w.shipments(1)[0]
    code = new_code(rig, sid)
    # the code is stored only as a hash, shown once
    stored = rig.one("SELECT code_hash FROM shipment_access_codes WHERE shipment_id = :s AND revoked_at IS NULL", s=sid)
    assert code not in stored and stored.startswith("pbkdf2$")
    res = sign_in(rig, code, reg_of(rig, sid).lower().replace("-", " "))  # case and separators do not matter
    assert res.outcome == "OK" and res.session.shipment_id == sid and res.session.driver_id == rig.driver(sid)
    with rig.e.connect() as c:
        assert handover.driver_session(c, rig.c, rig.s, res.session.session_id).shipment_id == sid


def test_wrong_code_and_wrong_truck_are_refused(rig):
    sid, other = rig.w.shipments(2)
    code = new_code(rig, sid)
    other_code = new_code(rig, other)
    truck = reg_of(rig, sid)
    wrong = "000000" if code != "000000" else "111111"
    assert sign_in(rig, wrong, truck).outcome == "INVALID"
    assert sign_in(rig, code, "NOT-A-TRUCK").outcome == "INVALID"
    assert sign_in(rig, code, reg_of(rig, other)).outcome == "INVALID"  # the right code on another truck
    assert sign_in(rig, other_code, truck).outcome == "INVALID"
    assert sign_in(rig, "12ab56", truck).outcome == "INVALID"


def test_code_expires_after_delivery_plus_grace(rig):
    sid = rig.w.shipments(1)[0]
    code = new_code(rig, sid)
    truck = reg_of(rig, sid)
    gate_out = NOW + timedelta(hours=2)
    with rig.e.begin() as c:
        c.execute(text("INSERT INTO facility_events (shipment_id, facility_id, event_type, event_ts, recorded_at, source, "
                       "recorded_by) VALUES (:s, :f, 'GATE_OUT', :t, :t, 'FACILITY_STAFF', 'test')"),
                  {"s": sid, "f": rig.w.facility_id, "t": gate_out})
    grace = timedelta(minutes=rig.s.handover_code_grace_min)
    try:
        rig.c.set(gate_out + grace)  # still valid at the boundary
        assert sign_in(rig, code, truck, ip="10.1.1.1").outcome == "OK"
        rig.c.set(gate_out + grace + timedelta(seconds=1))
        assert sign_in(rig, code, truck, ip="10.1.1.2").outcome == "INVALID"
    finally:
        rig.c.set(NOW)


def test_lockout_after_max_attempts_then_allowed_after_the_window(rig):
    sid = rig.w.shipments(1)[0]
    code = new_code(rig, sid)
    truck = reg_of(rig, sid)
    wrong = "000000" if code != "000000" else "111111"
    try:
        for _ in range(rig.s.handover_code_max_attempts):
            assert sign_in(rig, wrong, truck, ip="10.2.0.1").outcome == "INVALID"
        assert sign_in(rig, code, truck, ip="10.2.0.1").outcome == "LOCKED"  # even the right code is refused now
        assert sign_in(rig, code, truck, ip="10.2.0.2").outcome == "OK"  # the real driver on another client is not locked out
        rig.c.advance(minutes=rig.s.handover_code_lockout_window_min + 1)
        assert sign_in(rig, code, truck, ip="10.2.0.1").outcome == "OK"
    finally:
        rig.c.set(NOW)


def test_one_client_is_locked_out_across_trucks(rig):
    sid = rig.w.shipments(1)[0]
    code = new_code(rig, sid)
    s = rig.s.model_copy(update={"handover_client_max_attempts": 4})
    try:
        for i in range(4):
            assert sign_in(rig, "123456", f"UNKNOWN-{i}", ip="10.3.0.1", settings=s).outcome == "INVALID"
        assert sign_in(rig, code, reg_of(rig, sid), ip="10.3.0.1", settings=s).outcome == "LOCKED"
        assert sign_in(rig, code, reg_of(rig, sid), ip="10.3.0.2", settings=s).outcome == "OK"  # other clients are not affected
    finally:
        rig.c.set(NOW)


def test_regenerating_revokes_the_old_code(rig):
    sid = rig.w.shipments(1)[0]
    old = new_code(rig, sid)
    new = new_code(rig, sid)
    truck = reg_of(rig, sid)
    assert rig.one("SELECT count(*) FROM shipment_access_codes WHERE shipment_id = :s AND revoked_at IS NULL", s=sid) == 1
    if old != new:
        assert sign_in(rig, old, truck, ip="10.4.0.1").outcome == "INVALID"
    assert sign_in(rig, new, truck, ip="10.4.0.2").outcome == "OK"


def test_generate_replay_does_not_return_or_store_the_plain_code(rig):
    sid = rig.w.shipments(1)[0]
    k = key("hc")
    first = cmd.generate_handover_code(rig.e, rig.c, rig.s, user=OPS_USER, shipment_id=sid, idempotency_key=k)
    again = cmd.generate_handover_code(rig.e, rig.c, rig.s, user=OPS_USER, shipment_id=sid, idempotency_key=k)
    code = first.detail["code"]
    assert again.replayed and "code" not in again.detail
    assert rig.one("SELECT count(*) FROM idempotency_keys WHERE response::text LIKE :c", c=f"%{code}%") == 0
    assert rig.one("SELECT count(*) FROM audit_log WHERE entity_id = :s AND action = 'HANDOVER_CODE_GENERATED'", s=sid) == 1
    assert cmd.generate_handover_code(rig.e, rig.c, rig.s, user=OPS_USER, shipment_id="SHP-NOPE",
                                      idempotency_key=key()).outcome == "NOT_FOUND"


def test_revoked_session_is_refused(rig):
    sid = rig.w.shipments(1)[0]
    res = sign_in(rig, new_code(rig, sid), reg_of(rig, sid))
    with rig.e.begin() as c:
        handover.revoke_portal_session(c, rig.c, res.session.session_id)
    with rig.e.connect() as c:
        assert handover.driver_session(c, rig.c, rig.s, res.session.session_id) is None
        assert handover.driver_session(c, rig.c, rig.s, "not-a-uuid") is None


# ------------------------------------------------------------------------------------------------ metering and spans
def test_intake_meters_an_api_call_without_text_and_the_span_has_the_shipment_id(rig):
    sid = rig.w.shipments(1)[0]
    exporter = InMemorySpanExporter()
    configure_tracing(exporter)
    try:
        res = send(rig, scripted(say("fine, thanks")), sid, "a very private message about my health", "cm-met-1")
    finally:
        configure_tracing(None)
    rows = rig.q("SELECT component, unit, quantity, channel, attributes::text AS a, shipment_id, thread_id FROM usage_events "
                 "WHERE thread_id = :t AND component = 'channel'", t=res.thread_id)
    assert len(rows) == 1 and rows[0]["unit"] == "API_CALL" and rows[0]["shipment_id"] == sid
    assert "private" not in str(dict(rows[0]))
    spans = [s for s in exporter.get_finished_spans() if s.name == "channel.intake"]
    assert spans and spans[0].attributes["shipment_id"] == sid and spans[0].attributes["thread_id"] == res.thread_id
    assert all(s.attributes.get("shipment_id") == sid for s in exporter.get_finished_spans() if s.name == "chat.run")


def test_the_thread_is_bound_to_the_session_shipment_and_another_drivers_shipment_is_refused(rig):
    a, b = rig.w.shipments(2)
    res = send(rig, scripted(say("ok")), a, "hi", "cm-bind-1")
    assert rig.one("SELECT shipment_id FROM chat_threads WHERE thread_id = :t", t=res.thread_id) == a
    with pytest.raises(PermissionError):
        submit(rig.e, rig.c, rig.s, runner(rig, scripted()), driver_id=rig.driver(a), client_message_id="cm-bind-2",
               text="hi", shipment_id=b)


# ------------------------------------------------------------------------------------------------ B10 security fixes
def two_shipments_one_truck_one_driver(rig):
    a, b = rig.w.shipments(2)
    with rig.e.begin() as c:
        c.execute(text("UPDATE shipments SET vehicle_id = (SELECT vehicle_id FROM shipments WHERE shipment_id = :a), "
                       "driver_id = (SELECT driver_id FROM shipments WHERE shipment_id = :a) WHERE shipment_id = :b"),
                  {"a": a, "b": b})
    return a, b


def test_forwarded_headers_are_trusted_only_from_configured_proxies():
    import pathlib

    from starlette.requests import Request

    from setuhaul.api.driver import client_ip

    root = pathlib.Path(__file__).resolve().parents[1]
    entry = (root / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "forwarded-allow-ips='*'" not in entry and "FORWARDED_ALLOW_IPS:-127.0.0.1" in entry
    assert "FORWARDED_ALLOW_IPS" in (root / "infra" / "terraform" / "ecs.tf").read_text(encoding="utf-8")
    req = Request({"type": "http", "headers": [(b"x-forwarded-for", b"6.6.6.6"), (b"x-real-ip", b"7.7.7.7")],
                   "client": ("10.0.0.9", 1234), "method": "GET", "path": "/", "query_string": b""})
    assert client_ip(req) == "10.0.0.9"
    junk = Request({"type": "http", "headers": [], "client": ("not an ip", 1), "method": "GET", "path": "/",
                    "query_string": b""})
    assert client_ip(junk) == "unknown"


def test_parallel_wrong_guesses_cannot_exceed_the_attempt_cap(rig):
    sid = rig.w.shipments(1)[0]
    code = new_code(rig, sid)
    truck = reg_of(rig, sid)
    wrong = "000000" if code != "000000" else "111111"
    out, gate = [], threading.Barrier(14)

    def go():
        gate.wait()
        out.append(sign_in(rig, wrong, truck, ip="10.5.0.1").outcome)

    ts = [threading.Thread(target=go) for _ in range(14)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out.count("INVALID") == rig.s.handover_code_max_attempts and out.count("LOCKED") == 14 - out.count("INVALID")


def test_failure_is_recorded_for_every_candidate_shipment_of_the_truck(rig):
    a, b = two_shipments_one_truck_one_driver(rig)
    code_a, code_b = new_code(rig, a), new_code(rig, b)
    wrong = next(c for c in ("000000", "111111", "222222") if c not in (code_a, code_b))
    assert sign_in(rig, wrong, reg_of(rig, a), ip="10.6.0.1").outcome == "INVALID"
    for sid in (a, b):
        assert rig.one("SELECT count(*) FROM handover_attempts WHERE shipment_id = :s AND NOT succeeded", s=sid) == 1
        assert rig.one("SELECT failed_attempts FROM shipment_access_codes WHERE shipment_id = :s AND revoked_at IS NULL", s=sid) == 1
    assert sign_in(rig, code_b, reg_of(rig, a), ip="10.6.0.2").session.shipment_id == b


def test_a_successful_sign_in_does_not_reset_the_client_failure_count(rig):
    sid = rig.w.shipments(1)[0]
    code = new_code(rig, sid)
    truck = reg_of(rig, sid)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(rig.s.handover_code_max_attempts - 1):
        assert sign_in(rig, wrong, truck, ip="10.7.0.1").outcome == "INVALID"
    assert sign_in(rig, code, truck, ip="10.7.0.1").outcome == "OK"
    assert sign_in(rig, wrong, truck, ip="10.7.0.1").outcome == "INVALID"  # the 5th failure inside the window
    assert sign_in(rig, code, truck, ip="10.7.0.1").outcome == "LOCKED"


def test_known_and_unknown_trucks_get_the_same_answers_and_bounded_pbkdf2_work(rig, monkeypatch):
    sid = rig.w.shipments(1)[0]
    code = new_code(rig, sid)
    wrong = "000000" if code != "000000" else "111111"
    calls = []
    real = handover._check
    monkeypatch.setattr(handover, "_check", lambda c, h: calls.append(1) or real(c, h))
    n = rig.s.handover_max_candidates
    seen = {}
    for label, truck, ip in (("known", reg_of(rig, sid), "10.8.0.1"), ("unknown", "NOPE-0000", "10.8.0.2")):
        calls.clear()
        outs = [sign_in(rig, wrong, truck, ip=ip).outcome for _ in range(rig.s.handover_code_max_attempts + 1)]
        seen[label] = outs
        assert len(calls) == n * rig.s.handover_code_max_attempts  # flat work; the locked call does none
    assert seen["known"] == seen["unknown"] == ["INVALID"] * 5 + ["LOCKED"]
    # more codes on one truck than the cap: only `handover_max_candidates` are verified per request
    s = rig.s.model_copy(update={"handover_max_candidates": 1})
    a, b = two_shipments_one_truck_one_driver(rig)
    new_code(rig, a), new_code(rig, b)
    calls.clear()
    sign_in(rig, wrong, reg_of(rig, a), ip="10.8.0.3", settings=s)
    assert len(calls) == 1


def test_per_shipment_cap_blocks_only_clients_that_already_failed_on_that_truck(rig):
    sid = rig.w.shipments(1)[0]
    code = new_code(rig, sid)
    truck = reg_of(rig, sid)
    wrong = "000000" if code != "000000" else "111111"
    s = rig.s.model_copy(update={"handover_shipment_max_attempts": 3})
    for i in range(3):
        assert sign_in(rig, wrong, truck, ip=f"10.9.0.{i}", settings=s).outcome == "INVALID"
    assert sign_in(rig, wrong, truck, ip="10.9.0.0", settings=s).outcome == "LOCKED"  # a guesser is stopped
    assert sign_in(rig, code, truck, ip="10.9.1.1", settings=s).outcome == "OK"  # the real driver is not


def test_regenerate_ends_open_driver_sessions_and_a_session_needs_a_live_code_and_the_same_truck(rig):
    sid = rig.w.shipments(1)[0]
    truck = reg_of(rig, sid)

    def live(session):
        with rig.e.connect() as c:
            return handover.driver_session(c, rig.c, rig.s, session.session_id)

    s1 = sign_in(rig, new_code(rig, sid), truck).session
    assert live(s1)
    new_code(rig, sid)  # regenerate
    assert live(s1) is None
    assert rig.one("SELECT count(*) FROM portal_sessions WHERE shipment_id = :s AND revoked_at IS NULL", s=sid) == 0

    s2 = sign_in(rig, new_code(rig, sid), truck).session
    with rig.e.begin() as c:  # code revoked without the session being touched
        c.execute(text("UPDATE shipment_access_codes SET revoked_at = now() WHERE shipment_id = :s"), {"s": sid})
    assert live(s2) is None

    s3 = sign_in(rig, new_code(rig, sid), truck).session
    assert live(s3)
    with rig.e.begin() as c:  # planning swaps the truck
        other = c.execute(text("SELECT vehicle_id FROM vehicles WHERE vehicle_id <> (SELECT vehicle_id FROM shipments "
                               "WHERE shipment_id = :s) LIMIT 1"), {"s": sid}).scalar_one()
        c.execute(text("UPDATE shipments SET vehicle_id = :v WHERE shipment_id = :s"), {"v": other, "s": sid})
    assert live(s3) is None


def test_a_completed_shipment_without_gate_out_is_denied_whatever_updated_at_says(rig):
    sid = rig.w.shipments(1)[0]
    code = new_code(rig, sid)
    with rig.e.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'COMPLETED', updated_at = :t WHERE shipment_id = :s"),
                  {"s": sid, "t": rig.c.now()})
    assert sign_in(rig, code, reg_of(rig, sid)).outcome == "INVALID"
    with rig.e.connect() as c:
        until = handover.code_valid_until(c, rig.s, sid)
    assert until is not None and until < rig.c.now()


def test_redelivery_cannot_regress_a_done_message(rig):
    from setuhaul.channel import intake

    sid = rig.w.shipments(1)[0]
    res = send(rig, scripted(say("one")), sid, "hello", "cm-reg-1")
    intake._set_status(rig.e, rig.c, res.message_id, "RECEIVED", only_from=("FAILED", "RECEIVED"))
    assert rig.one("SELECT status FROM message_intake WHERE message_id = :m", m=res.message_id) == "DONE"


def test_rate_limit_holds_under_parallel_messages(rig):
    sid = rig.w.shipments(1)[0]
    s = rig.s.model_copy(update={"driver_msg_rate_per_min": 3})
    model = scripted(*[say(f"r{i}") for i in range(10)])
    out, gate = [], threading.Barrier(8)

    def go(i):
        gate.wait()
        out.append(send(rig, model, sid, f"m{i}", f"cm-par-{i}", settings=s).status)

    ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out.count("RATE_LIMITED") == 5 and rig.one("SELECT count(*) FROM message_intake WHERE driver_id = :d",
                                                      d=rig.driver(sid)) == 3


def test_the_same_client_message_id_on_another_shipment_is_a_different_message(rig):
    a, b = rig.w.shipments(2)
    with rig.e.begin() as c:
        c.execute(text("UPDATE shipments SET driver_id = (SELECT driver_id FROM shipments WHERE shipment_id = :a) "
                       "WHERE shipment_id = :b"), {"a": a, "b": b})
    d = rig.driver(a)

    def to(sid, reply):
        return submit(rig.e, rig.c, rig.s, runner(rig, scripted(say(reply))), driver_id=d, client_message_id="cm-same",
                      text="hello", shipment_id=sid)

    r1, r2 = to(a, "for A"), to(b, "for B")
    assert r1.status == r2.status == "OK" and r1.message_id != r2.message_id and r1.thread_id != r2.thread_id
    assert r2.reply == "for B"


def test_an_error_while_taking_the_thread_lock_never_leaves_the_thread_busy(rig):
    from sqlalchemy import create_engine

    from setuhaul.channel import intake

    class Boom:
        def __init__(self, conn):
            self.conn, self.n = conn, 0

        def execute(self, *a, **k):
            self.n += 1
            if self.n == 2:  # after pg_try_advisory_lock succeeded
                raise RuntimeError("db hiccup")
            return self.conn.execute(*a, **k)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    class FakeEngine:
        def connect(self):
            return Boom(rig.e.connect())

    with pytest.raises(RuntimeError):
        intake._acquire(FakeEngine(), rig.s, "THR-LEAK", 1, rig.c.now())
    fresh = create_engine(rig.e.url)  # a new pool: only a lock still held by a live session would show here
    try:
        with fresh.connect() as c:
            assert c.execute(text("SELECT pg_try_advisory_lock(hashtext('thread:THR-LEAK'))")).scalar_one()
    finally:
        fresh.dispose()


def test_a_new_thread_inherits_takeover_when_ops_closed_the_old_one(rig):
    sid = rig.w.shipments(1)[0]
    send(rig, scripted(say("hi")), sid, "hello", "cm-inh-0")
    old = rig.one("SELECT thread_id FROM chat_threads WHERE shipment_id = :s", s=sid)
    assert cmd.take_over_thread(rig.e, rig.c, user=OPS_USER, thread_id=old, idempotency_key=key("t")).outcome == "OK"
    with rig.e.begin() as c:
        c.execute(text("UPDATE chat_threads SET thread_status = 'CLOSED' WHERE thread_id = :t"), {"t": old})
    model = scripted()
    res = send(rig, model, sid, "anyone there?", "cm-inh-1")
    assert res.thread_id != old and model.calls_made == 0 and res.outcome == "TAKEOVER_FORWARDED"
    assert rig.one("SELECT takeover FROM thread_controls WHERE thread_id = :t", t=res.thread_id) is True


def test_known_and_unknown_truck_lock_at_the_same_attempt_number(rig):
    """No registration oracle: the cross-client truck cap counts the truck hash, so it bites a real truck and an
    invented one at the same attempt."""
    sid = rig.w.shipments(1)[0]
    code = new_code(rig, sid)
    wrong = "000000" if code != "000000" else "111111"
    s = rig.s.model_copy(update={"handover_shipment_max_attempts": 3})
    first_lock = {}
    for label, truck, net in (("known", reg_of(rig, sid), "10.31"), ("unknown", "ZZ99NOSUCH1", "10.32")):
        outs = [sign_in(rig, wrong, truck, ip=f"{net}.0.{i % 3}", settings=s).outcome for i in range(5)]
        first_lock[label] = outs.index("LOCKED")
    assert first_lock["known"] == first_lock["unknown"] == 3
