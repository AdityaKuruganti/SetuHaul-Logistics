"""B12b regression check for the B11 Q12 change (internal / non-routed events are no longer enqueued): the flows that used
to lean on those rows still work end to end, through B10 intake + the B11 relay, with the fake model and real PostgreSQL.

(a) an ops message sent during takeover reaches the driver's thread; (b) an escalation reaches ops (console queue data);
(c) the driver is told confirmed / moved only after ops decides; a cancel is told in the chat; (d) no message text in
usage_events (nor in outbox payloads / spans)."""
from __future__ import annotations

import pytest

from setuhaul.channel import view
from setuhaul.ops import commands as ops_cmd
from setuhaul.ops_views.queues import escalation_queue
from tests.capacity_fixtures import key
from tests.e2e import harness as H

pytestmark = pytest.mark.e2e

NOT_ROUTED = ("TAKEOVER_MESSAGE", "ESCALATION_RAISED", "SLOT_FREED", "HOLD_CREATED", "BOOKING_RELEASED_FOR_MOVE")


def system_texts(env, sid):
    return [r["message_text"] for r in env.q(
        "SELECT m.message_text FROM chat_messages m JOIN chat_threads t USING (thread_id) "
        "WHERE t.shipment_id = :s AND m.sender_type = 'SYSTEM' ORDER BY m.message_ts, m.chat_message_id", s=sid)]


def no_unrouted_outbox(env, sids):
    assert env.one("SELECT count(*) FROM outbox WHERE shipment_id = ANY(:s) AND event_type = ANY(:t)", s=list(sids),
                   t=list(NOT_ROUTED)) == 0


def test_a_ops_message_during_takeover_reaches_the_driver_thread_and_driver_text_reaches_ops(env, make_world):
    H.build_world(env, make_world, {"shipments": [{"alias": "a", "eta_hour": 7.5}]})
    sid = env.ships["a"]
    env.clock.set(H._hhmm("06:00"))
    H.say_as(env, sid, "I will be late, I need a new slot", "book")  # opens the thread through intake
    thread = env.one("SELECT thread_id FROM chat_threads WHERE shipment_id = :s", s=sid)
    assert ops_cmd.take_over_thread(env.engine, env.clock, user=H.OPS_USER, thread_id=thread,
                                    idempotency_key=key("e2e-to")).outcome == "OK"
    before = env.one("SELECT count(*) FROM usage_events WHERE component = 'llm' AND shipment_id = :s", s=sid)
    res = H.say_as(env, sid, "SECRETDRIVERTEXT-77 where is my slot?", "status")
    assert res.outcome == "TAKEOVER_FORWARDED" and res.reply is None  # no bot reply, no LLM call
    assert env.one("SELECT count(*) FROM usage_events WHERE component = 'llm' AND shipment_id = :s", s=sid) == before
    # ops sees the driver's message in the thread, flagged for a human (the ops console reads chat_messages)
    assert env.one("SELECT requires_human_review FROM chat_messages WHERE thread_id = :t "
                   "AND message_text LIKE 'SECRETDRIVERTEXT-77%'", t=thread)
    sent = ops_cmd.ops_send_message(env.engine, env.clock, env.settings, user=H.OPS_USER, thread_id=thread,
                                    message="SECRETOPSTEXT-88 truck 2 goes to dock 3", idempotency_key=key("e2e-om"))
    assert sent.outcome == "OK"
    H.relay(env)
    with env.engine.connect() as conn:  # what the driver app shows
        shown = view.messages(conn, thread)
    assert any(m["sender"] == "OPERATIONS" and "SECRETOPSTEXT-88" in m["text"] for m in shown)
    no_unrouted_outbox(env, [sid])
    for marker in ("SECRETDRIVERTEXT-77", "SECRETOPSTEXT-88"):  # (d) no message text in metering, outbox or spans
        assert env.one("SELECT count(*) FROM usage_events WHERE usage_events::text LIKE :m", m=f"%{marker}%") == 0
        assert env.one("SELECT count(*) FROM outbox WHERE outbox::text LIKE :m", m=f"%{marker}%") == 0
        assert env.one("SELECT count(*) FROM trace_spans WHERE trace_spans::text LIKE :m", m=f"%{marker}%") == 0
    H.audit_after(env, [sid], check_ops_confirmed=False)


def test_b_escalation_reaches_ops_console_queue_with_handoff_and_thread(env, make_world):
    spec = H.load_scenario("critical_no_window_e4")
    H.build_world(env, make_world, spec)
    H.run_steps(env, spec)
    sid = env.ships["a"]
    env.clock.set(H._hhmm("06:30"))
    with env.engine.connect() as conn:
        queue = [e for e in escalation_queue(conn, env.clock.now()) if e["shipment_id"] == sid]
    assert len(queue) == 1 and queue[0]["trigger_code"] == "E4" and queue[0]["status"] == "OPEN"
    assert queue[0]["handoff"]["summary_code"] == "NO_WINDOW"
    assert queue[0]["thread_id"] and queue[0]["driver_id"] == env.driver_of(sid)
    no_unrouted_outbox(env, [sid])  # ESCALATION_RAISED is not enqueued; the console reads the escalations table
    H.audit_after(env, [sid])


def test_c_driver_hears_confirmed_only_after_ops_confirms_and_exactly_once(env, make_world):
    spec = H.load_scenario("delay_hold_request_confirm")
    H.build_world(env, make_world, spec)
    sid = env.ships["a"]
    env.clock.set(H._hhmm("06:00"))
    H.say_as(env, sid, "I need a new slot", "book")
    H.relay(env)
    assert system_texts(env, sid) == []  # a hold is shown by the bot only; no system message, nothing confirmed
    env.clock.advance(minutes=2)
    H.say_as(env, sid, "send it", "send")
    H.relay(env)
    texts = system_texts(env, sid)
    assert len(texts) == 1 and "NOT confirmed" in texts[0]  # BOOKING_REQUESTED: sent to ops, not confirmed
    env.clock.advance(minutes=2)
    H.do_ops(env, {"ops": "confirm", "ship": sid})
    assert not any("Ops has confirmed" in t for t in system_texts(env, sid))  # nothing before the relay runs
    H.relay(env)
    assert sum("Ops has confirmed your unloading slot" in t for t in system_texts(env, sid)) == 1
    H.relay(env)
    assert sum("Ops has confirmed your unloading slot" in t for t in system_texts(env, sid)) == 1  # exactly once
    no_unrouted_outbox(env, [sid])
    H.audit_after(env, [sid])


def test_c_moved_and_unload_messages_in_the_ops_only_flow(env, make_world):
    spec = H.load_scenario("ops_only_mvp")
    H.build_world(env, make_world, spec)
    H.run_steps(env, spec)
    H.relay(env)
    a, b, p = env.ships["a"], env.ships["b"], env.ships["p"]
    moved = system_texts(env, b)
    assert any("Ops has confirmed your unloading slot" in t for t in moved)  # initial booking
    assert any("Your unloading slot was moved. Your new confirmed slot" in t and "12:00" in t for t in moved)
    assert not any("moved" in t for t in system_texts(env, a))  # only the moved driver is told
    assert any("proceed to dock" in t for t in system_texts(env, a))
    assert any("Unloading is finished" in t for t in system_texts(env, a))
    assert not any("moved" in t for t in system_texts(env, p))
    no_unrouted_outbox(env, [a, b, p])
    H.audit_after(env, [a, b, p])


def test_c_cancel_after_ops_confirm_is_told_in_the_driver_chat(env, make_world):
    spec = H.load_scenario("breakdown_cancel_swap_yes")
    H.build_world(env, make_world, spec)
    H.run_steps(env, spec)
    sid = env.ships["a"]
    replies = [r["message_text"] for r in env.q(
        "SELECT m.message_text FROM chat_messages m JOIN chat_threads t USING (thread_id) WHERE t.shipment_id = :s "
        "AND m.sender_type = 'AGENT' ORDER BY m.message_ts", s=sid)]
    assert H.CANCELLED in replies
    assert env.one("SELECT count(*) FROM outbox WHERE shipment_id = :s AND event_type IN ('BOOKING_CANCELLED','SLOT_FREED')",
                   s=sid) == 0
    H.audit_after(env, [sid])


def test_graph_variant_still_replays_a_scenario_without_intake(env, make_world):
    env.via = "graph"  # the B12a direct-graph seam, kept as a cheap variant
    spec = H.load_scenario("delay_hold_request_confirm")
    H.build_world(env, make_world, spec)
    H.run_steps(env, spec)
    H.check_end_state(env, spec)
    assert env.sessions == {}
    H.audit_after(env, list(env.ships.values()))
