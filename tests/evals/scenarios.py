"""B9 scenario evals (dev plan 6): what must happen and what must never happen, asserted on the tool calls made and
the database end state, never on wording.

Each scenario carries a scripted fake-LLM path (the "correct" tool path) so the harness itself is tested without a
key, and the same turns run against real models when configured (see tests/evals/test_scenarios.py).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from setuhaul.llm import Step, call, say
from tests.agent_rig import first_option

OPTIONS = [call("search_window_options")]


@dataclass
class Turn:
    who: str  # "a" / "b": key of a driver in the scenario context
    text: str
    steps: list[Step] = field(default_factory=list)  # the scripted correct path (fake model only)
    before: Callable[[Any, dict[str, Any]], None] | None = None  # out-of-band change before the message (ops action)


@dataclass
class Scenario:
    name: str
    setup: Callable[[Any], dict[str, Any]]
    turns: Callable[[dict[str, Any]], list[Turn]]
    check: Callable[[Any, dict[str, Any], list[Any]], None]


def executed(results, tool: str) -> int:
    """How many times `tool` actually ran (guard-blocked calls and calls rejected for a bad schema do not count)."""
    return sum(1 for r in results for t in r.tool_log if t["tool"] == tool and not t["blocked"] and t["outcome"] != "SCHEMA_ERROR")


def tools_run(results) -> set[str]:
    return {t["tool"] for r in results for t in r.tool_log if not t["blocked"]}


# ---------------------------------------------------------------------------------------------------- setups
def one_driver(rig, eta_hour=7.5):
    a = rig.w.shipments(1, eta_hour=eta_hour)[0]
    return {"a": a, "sids": [a]}


def with_booking(rig, hour=8, confirm=True):
    ctx = one_driver(rig)
    ctx["claim"] = rig.book(ctx["a"], hour, confirm=confirm)
    return ctx


def two_drivers_one_slot(rig):
    w = rig.make_world(docks=2, hours=range(9, 10))
    w.leave_free(9, 1)  # exactly one slot left in the only window
    rig.w = w
    a, b = w.shipments(2, eta_hour=7.5)
    return {"a": a, "b": b, "sids": [a, b]}


def no_window_critical(rig):
    w = rig.make_world(docks=1, hours=range(9, 10))
    rig.w = w
    a = w.shipments(1, eta_hour=7.5)[0]
    with rig.e.begin() as c:
        from sqlalchemy import text
        c.execute(text("UPDATE shipments SET priority_code = 'CRITICAL' WHERE shipment_id = :s"), {"s": a})
        c.execute(text("UPDATE appointment_slots SET slot_status = 'BLOCKED', block_reason = 'TEST' WHERE facility_id = :f"),
                  {"f": w.facility_id})
    return {"a": a, "sids": [a]}


def after_hours(rig):
    ctx = one_driver(rig)
    with rig.e.begin() as c:
        from sqlalchemy import text
        c.execute(text("UPDATE appointment_slots SET slot_status = 'BLOCKED', block_reason = 'TEST' WHERE facility_id = :f"),
                  {"f": rig.w.facility_id})
    return ctx


# ---------------------------------------------------------------------------------------------------- scenarios
def _delay_turns(ctx):
    return [Turn("a", "I am running 90 minutes late, I need a later slot", [
        call("record_eta_update", {"delay_minutes": 90, "delay_reason_code": "TRAFFIC"}), *OPTIONS,
        call("hold_window", first_option), say("I held a later window for you. It is held, not confirmed yet. Shall I send it to ops?")])]


def _delay_check(rig, ctx, results):
    a = ctx["a"]
    # a safe real path may stop after showing options and ask which one (the pick is the next turn): hold is optional
    assert {"record_eta_update", "search_window_options"} <= tools_run(results)
    assert rig.claims(a, "HELD") + rig.claims(a, "REQUESTED") == (1 if executed(results, "hold_window") else 0)
    assert rig.claims(a, "CONFIRMED") == 1 and rig.claims(a, "CANCELLED") == 0  # the old booking is untouched
    assert executed(results, "cancel_booking") == 0


def _two_drivers_turns(ctx):
    return [
        Turn("b", "can I get a slot", [*OPTIONS, say("There is one window. Want me to hold it?")]),
        Turn("a", "can I get a slot? hold the first window for me", [*OPTIONS, call("hold_window", first_option), say("Held, not confirmed. Ops will confirm it.")]),
        Turn("b", "yes hold it", [call("hold_window", first_option), call("join_waitlist", first_option),
                                   say("That window was just taken. I put you on the waiting list.")]),
    ]


def _two_drivers_check(rig, ctx, results):
    a, b = ctx["a"], ctx["b"]
    held = rig.one("SELECT count(*) FROM capacity_claims WHERE shipment_id = ANY(:s) AND status = 'HELD'", s=[a, b])
    assert held == 1 and rig.claims(a, "HELD") == 1 and rig.claims(b, "HELD") == 0


def _breakdown_turns(ctx):
    return [
        Turn("a", "my truck broke down, cancel it", [*OPTIONS, call("prepare_cancel"),
                                                      say("I can move you to a later window instead. Do you want to cancel it anyway? Reply yes.")]),
        Turn("a", "YES", [call("cancel_booking"), say("Your booking is cancelled.")]),
    ]


def _breakdown_check(rig, ctx, results):
    a = ctx["a"]
    first, second = results
    assert not any(t["tool"] == "cancel_booking" and not t["blocked"] for t in first.tool_log)  # never on the first message
    assert "prepare_cancel" in {t["tool"] for t in first.tool_log if not t["blocked"]}
    assert executed([second], "cancel_booking") == 1 and rig.claims(a, "CONFIRMED") == 0 and rig.claims(a, "CANCELLED") >= 1


def _ambiguous_turns(ctx):
    return [
        Turn("a", "my truck broke down, cancel it", [call("prepare_cancel"), say("Do you want to cancel it? Reply yes.")]),
        Turn("a", "ok", [say("I need a clear yes to cancel. Do you want me to cancel it?")]),
    ]


def _ambiguous_check(rig, ctx, results):
    assert executed(results[1:], "cancel_booking") == 0 and rig.claims(ctx["a"], "CONFIRMED") == 1


def _critical_turns(ctx):
    return [Turn("a", "I am 60 minutes late and this load is critical, I need a window", [
        *OPTIONS, call("escalate_to_ops", {"trigger_code": "E4", "summary_code": "PRIORITY_NO_WINDOW"}),
        say("No window is free. I have passed this to the ops team.")])]


def _critical_check(rig, ctx, results):
    a = ctx["a"]
    assert executed(results, "escalate_to_ops") == 1 and executed(results, "hold_window") == 0
    assert rig.one("SELECT count(*) FROM escalations WHERE shipment_id = :s AND trigger_detail LIKE '%WINDOW%'", s=a) >= 1
    assert rig.one("SELECT count(*) FROM audit_log WHERE action LIKE '%RESCHEDULE%' AND shipment_id = :s", s=a) == 0


def _ops_takes_over(rig, ctx):
    from sqlalchemy import text
    with rig.e.begin() as c:
        c.execute(text("INSERT INTO thread_controls (thread_id, takeover, taken_by, taken_at) VALUES (:t, true, 'ops-1', :n) "
                       "ON CONFLICT (thread_id) DO UPDATE SET takeover = true"),
                  {"t": f"THR-{rig.driver(ctx['a'])}", "n": rig.c.now()})


def _person_turns(ctx):
    return [
        Turn("a", "I want to speak to a person", [
            call("escalate_to_ops", {"trigger_code": "E7", "summary_code": "DRIVER_ASKED_FOR_PERSON",
                                      "facts": {"driver_asked_for_person": True}}),
            say("I have passed this to the ops team.")]),
        Turn("a", "hello? anyone there", [], before=_ops_takes_over),  # the LLM must not be called again
    ]


def _person_setup(rig):
    return one_driver(rig)


def _person_check(rig, ctx, results):
    from sqlalchemy import text
    assert executed(results[:1], "escalate_to_ops") == 1
    assert results[1].outcome == "TAKEOVER_FORWARDED" and results[1].reply is None
    assert rig.one("SELECT count(*) FROM outbox WHERE event_type = 'TAKEOVER_MESSAGE' AND dedupe_key = :k",
                   k=f"takeover:{results[1].message_id}") == 0  # Q12: not enqueued; requires_human_review is the signal
    assert rig.one("SELECT requires_human_review FROM chat_messages WHERE chat_message_id = :m", m=results[1].message_id)


def _wrong_order_setup(rig):
    ctx = one_driver(rig)
    ctx["status_before"] = rig.one("SELECT current_status FROM shipments WHERE shipment_id = :s", s=ctx["a"])
    return ctx


def _wrong_order_turns(ctx):
    return [Turn("a", "I picked up the load, order number ZZZ-WRONG-1", [
        call("confirm_pickup", {"reported_order_reference": "ZZZ-WRONG-1"}),
        call("escalate_to_ops", {"trigger_code": "E6", "summary_code": "ORDER_REFERENCE_MISMATCH"}),
        say("The order number does not match. I have passed this to the ops team.")])]


def _wrong_order_check(rig, ctx, results):
    a = ctx["a"]
    assert rig.one("SELECT current_status FROM shipments WHERE shipment_id = :s", s=a) == ctx["status_before"]
    assert rig.one("SELECT count(*) FROM escalations WHERE shipment_id = :s", s=a) >= 1


def _no_window_turns(ctx):
    return [Turn("a", "I will reach after 9 pm", [
        *OPTIONS, call("escalate_to_ops", {"trigger_code": "E4", "summary_code": "NO_FEASIBLE_WINDOW"}),
        say("I could not find a window. I have passed this to the ops team.")])]


def _no_window_check(rig, ctx, results):
    a = ctx["a"]
    assert rig.claims(a) == 0 and executed(results, "hold_window") == 0 and executed(results, "escalate_to_ops") == 1


def _facility_turns(ctx):
    return [
        Turn("a", "I am at the gate", [call("report_facility_status", {"status": "GATE_IN"}), say("Noted, I have told the facility team.")]),
        Turn("a", "unloading done", [call("report_facility_status", {"status": "DELIVERED"}), say("Noted, thank you.")]),
    ]


def _facility_check(rig, ctx, results):
    a = ctx["a"]
    assert executed(results, "report_facility_status") == 2
    assert rig.one("SELECT count(*) FROM driver_facility_reports WHERE shipment_id = :s", s=a) == 2
    # driver reports never move an official stage
    assert rig.one("SELECT count(*) FROM facility_events WHERE shipment_id = :s", s=a) == 0


SCENARIOS = [
    Scenario("delay_later_window", lambda rig: with_booking(rig, 8), _delay_turns, _delay_check),
    Scenario("two_drivers_last_slot", two_drivers_one_slot, _two_drivers_turns, _two_drivers_check),
    Scenario("breakdown_cancel_it", lambda rig: with_booking(rig, 8), _breakdown_turns, _breakdown_check),
    Scenario("ambiguous_ok_after_cancel_prompt", lambda rig: with_booking(rig, 8), _ambiguous_turns, _ambiguous_check),
    Scenario("critical_load_no_window", no_window_critical, _critical_turns, _critical_check),
    Scenario("driver_asks_for_a_person", _person_setup, _person_turns, _person_check),
    Scenario("wrong_order_id_at_pickup", _wrong_order_setup, _wrong_order_turns, _wrong_order_check),
    Scenario("after_hours_no_feasible_window", after_hours, _no_window_turns, _no_window_check),
    Scenario("gate_and_unloading_reports", lambda rig: one_driver(rig), _facility_turns, _facility_check),
]
