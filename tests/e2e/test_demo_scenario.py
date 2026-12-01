"""Submission demo (item 4): one run, two orders, ends in exactly ONE escalation.

Order A: driver reports a delay -> options -> hold -> request -> ops confirms (no escalation).
Order B: a CRITICAL load whose ETA is after the last free slot -> no feasible window -> escalate_to_ops (E4).

Uses the scripted fake LLM (no network). Run with `-s` (or scripts/demo_scenario.py) to print the transcript.
"""
from __future__ import annotations

import json

import pytest

from tests.e2e import harness as H

pytestmark = pytest.mark.e2e


def _tools(env, request_id):
    rows = env.q("SELECT name, status, attributes FROM trace_spans WHERE request_id = :r AND name LIKE 'agent_tool.%' "
                 "ORDER BY started_at", r=request_id)
    return [f"{r['name'].split('.', 1)[1]} [{r['status']}]" for r in rows]


def _show(env, label, text_in, res):
    print(f"\n[{env.clock.now():%H:%M}] {label}")
    print(f"  DRIVER : {text_in}")
    tools = _tools(env, res.request_id)
    print(f"  TOOLS  : {', '.join(tools) if tools else '(none)'}")
    print(f"  BOT    : {res.reply}   (outcome={res.outcome})")


def test_demo_delay_to_one_escalation(env, make_world, capsys):
    spec = {"world": {"docks": 2, "hours": [8, 12]},
            "shipments": [{"alias": "a", "eta_hour": 7.5}, {"alias": "b", "eta_hour": 12.5, "priority": "CRITICAL"}],
            "start": "06:00"}
    H.build_world(env, make_world, spec)
    sa, sb = env.ships["a"], env.ships["b"]
    env.clock.set(H._hhmm("06:00"))
    print("\n=== SetuHaul demo scenario (fake LLM, real PostgreSQL, code decides capacity) ===")
    print(f"Order A = {sa} (NORMAL, ETA 07:30), Order B = {sb} (CRITICAL, ETA 12:30). Free slots: 08:00-12:00, 2 docks.")

    t = "I will be late, I need a new slot"
    res = H.say_as(env, sa, t, "book"); _show(env, "A: driver reports delay", t, res)
    assert res.outcome == "REPLIED" and H.claims_of(env, sa) == {"HELD": 1}
    print(f"  STATE  : claims A = {H.claims_of(env, sa)} (held 10 min, not confirmed)")

    env.clock.advance(__import__("datetime").timedelta(minutes=2))
    t = "yes send it to ops"
    res = H.say_as(env, sa, t, "send"); _show(env, "A: driver asks ops to book it", t, res)
    assert H.claims_of(env, sa) == {"REQUESTED": 1}
    print(f"  STATE  : claims A = {H.claims_of(env, sa)}")

    env.clock.advance(__import__("datetime").timedelta(minutes=3))
    r = H.do_ops(env, {"ops": "confirm", "ship": "a"})
    H.relay(env)
    print(f"\n[{env.clock.now():%H:%M}] OPS confirms A -> outcome={r.outcome}; claims A = {H.claims_of(env, sa)}")
    notes = env.q("SELECT m.message_text FROM chat_messages m JOIN chat_threads t USING (thread_id) "
                  "WHERE t.driver_id = :d AND m.sender_type = 'SYSTEM' ORDER BY m.message_ts", d=env.driver_of(sa))
    for n in notes:
        print(f"  DRIVER NOTIFIED: {n['message_text']}")

    t = "I am 6 hours late and I need a slot, this load is critical"
    res = H.say_as(env, sb, t, "book_or_escalate"); _show(env, "B: critical driver reports delay", t, res)
    assert H.claims_of(env, sb) == {}
    H.relay(env)

    rows = env.q("SELECT escalation_id, shipment_id, trigger_code, trigger_detail, status, handoff, opened_at FROM escalations "
                 "WHERE shipment_id = ANY(:s)", s=[sa, sb])
    print("\n=== ESCALATION ROWS FOR THIS RUN ===")
    for e in rows:
        print(f"  escalation_id={e['escalation_id']} shipment={e['shipment_id']} trigger={e['trigger_code']} "
              f"detail={e['trigger_detail']} status={e['status']}")
        print("  hand-off record: " + json.dumps(e["handoff"], indent=2, default=str).replace("\n", "\n  "))
    print(f"  total escalations for this run: {len(rows)}")
    assert len(rows) == 1 and rows[0]["shipment_id"] == sb and rows[0]["trigger_code"] == "E4"

    H.audit_after(env, [sa, sb])
    print("\nAfter-run audit passed: no double claim, nothing said 'confirmed' without an ops-confirmed row, "
          "every order has a trace and cost summary.")
