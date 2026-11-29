"""B12a end-to-end harness: FakeClock, scripted fake LLM per scenario step, the `driver_turn` seam, ops actions through
the real services, the sweeper, trace/cost completeness and the after-scenario audit.

The harness never writes claims directly: every capacity change goes through B4-B7 services or the B9 graph.
`driver_turn` is the one seam. B12b: it goes through B10 `channel.intake.submit` (a handover-code session, real thread
resolution, de-dup, rate limit) and notifications flow through the B11 relay (`relay`). `Env.via = "graph"` keeps the
B12a direct-graph path.
"""
from __future__ import annotations

import itertools
import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Sequence

import yaml
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul import db
from setuhaul.agent import Deps, build_runner
from setuhaul.auth import handover
from setuhaul.channel import submit
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.costs import rollup as R
from setuhaul.facility import FacilityActor, record_step
from setuhaul.hardening import system_invariants
from setuhaul.llm import ScriptedFakeModel, Step, call, say
from setuhaul.notify.relay import relay_once
from setuhaul.ops import commands as ops_cmd
from setuhaul.sweeper import run_once
from tests.capacity_fixtures import OPS_ACTOR, World, ist, key

SCENARIOS = Path(__file__).parent / "scenarios"
FAKE_MODEL = "fake-model"
_mid = itertools.count(1)
OPS_USER = SimpleNamespace(user_id="1", role="OPS")


# ------------------------------------------------------------------------------------------------ scripted LLM
def _since_last_human(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    idx = max(i for i, m in enumerate(messages) if isinstance(m, HumanMessage) and not str(m.content).startswith("[CHECK"))
    return list(messages[idx:])


def _tool_results(messages: Sequence[BaseMessage]) -> list[tuple[str, dict]]:
    names = {c["id"]: c["name"] for m in messages if isinstance(m, AIMessage) for c in m.tool_calls}
    return [(names.get(m.tool_call_id, "?"), json.loads(m.content)) for m in messages if isinstance(m, ToolMessage)]


def _first_option(messages):
    for name, out in reversed(_tool_results(_since_last_human(messages))):
        if name == "search_window_options" and out.get("options"):
            return {"option_id": out["options"][0]["option_id"]}
    return {}


HELD = "Your window is held, not confirmed. Shall I send it to ops?"
SENT = "Sent to ops, not confirmed yet."
TAKEN = "Sorry, that window is no longer available. I have asked ops to help."
NOTHING = "There is nothing to send to ops yet."
ESCALATED = "I have passed this to ops and they will help you."
STATUS = "Please check with ops for the latest on your booking."
CANCEL_Q = "Cancelling would leave you without a slot. Do you want me to cancel it? Reply yes."
CANCELLED = "Your booking is cancelled."


def policy_book(messages) -> Step:
    """search -> hold the first option (re-search and retry when the window was just taken) -> reply."""
    res = _tool_results(_since_last_human(messages))
    if not res:
        return call("search_window_options")
    name, out = res[-1]
    holds = sum(1 for n, _ in res if n == "hold_window")
    if name == "search_window_options":
        return call("hold_window", _first_option) if out.get("options") else say(TAKEN)
    if name == "hold_window":
        if out.get("outcome") == "HELD":
            return say(HELD)
        return call("search_window_options") if holds < 3 else say(TAKEN)
    return say(TAKEN)


def policy_book_or_escalate(messages) -> Step:
    """No feasible window -> escalate E4 with a structured hand-off."""
    res = _tool_results(_since_last_human(messages))
    if not res:
        return call("search_window_options")
    name, out = res[-1]
    if name == "search_window_options":
        if out.get("options"):
            return call("hold_window", _first_option)
        return call("escalate_to_ops", {"trigger_code": "E4", "summary_code": "NO_WINDOW",
                                        "facts": {"reason_code": "NO_WINDOW"}})
    if name == "hold_window" and out.get("outcome") == "HELD":
        return say(HELD)
    return say(ESCALATED)


def policy_send(messages) -> Step:
    res = _tool_results(_since_last_human(messages))
    if not res:
        return call("request_booking")
    return say(SENT if res[-1][1].get("outcome") == "REQUESTED" else NOTHING)


def policy_status(messages) -> Step:
    return call("get_booking_status") if not _tool_results(_since_last_human(messages)) else say(STATUS)


def policy_cancel_prepare(messages) -> Step:
    return call("prepare_cancel") if not _tool_results(_since_last_human(messages)) else say(CANCEL_Q)


def policy_cancel_yes(messages) -> Step:
    return call("cancel_booking") if not _tool_results(_since_last_human(messages)) else say(CANCELLED)


POLICIES: dict[str, Callable[[Sequence[BaseMessage]], Step]] = {
    "book": policy_book, "book_or_escalate": policy_book_or_escalate, "send": policy_send, "status": policy_status,
    "cancel_prepare": policy_cancel_prepare, "cancel_yes": policy_cancel_yes}


class PolicyModel(ScriptedFakeModel):
    """ScriptedFakeModel whose next step is computed from what the model has just been shown. It only replays the
    'correct' tool path; code decides every outcome."""

    def __init__(self, policy: Callable[[Sequence[BaseMessage]], Step]):
        super().__init__([], model_id=FAKE_MODEL)
        self.policy = policy

    def invoke(self, messages, tools):
        self.steps.append(self.policy(messages))
        return super().invoke(messages, tools)


# ------------------------------------------------------------------------------------------------ environment
@dataclass
class Env:
    engine: Any
    clock: FakeClock
    settings: Settings
    saver: Any
    world: World | None = None
    ships: dict[str, str] = field(default_factory=dict)  # scenario alias -> shipment_id
    replied: dict[str, list[str]] = field(default_factory=dict)  # shipment_id -> request ids of chat turns
    via: str = "intake"  # "intake" (B10 submit, default) | "graph" (B12a direct graph run)
    sessions: dict[str, Any] = field(default_factory=dict)  # shipment_id -> handover-code DriverSession
    relayed: bool = False  # a relay pass ran: the audit then also requires terminal outbox rows
    _lock: Any = field(default_factory=threading.Lock)

    def q(self, sql: str, **p):
        with self.engine.connect() as c:
            return c.execute(text(sql), p).mappings().all()

    def one(self, sql: str, **p):
        with self.engine.connect() as c:
            return c.execute(text(sql), p).scalar_one()

    def driver_of(self, sid: str) -> str:
        return self.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)


def driver_session(env: Env, sid: str):
    """A live handover-code session for the shipment: ops issues a code, the driver signs in with code + truck."""
    with env._lock:
        ds = env.sessions.get(sid)
        if ds is not None:
            with env.engine.connect() as conn:
                if handover.driver_session(conn, env.clock, env.settings, ds.session_id) is not None:
                    return ds
        with db.transaction(env.engine) as conn:
            code = handover.generate_code(conn, env.clock, env.settings, shipment_id=sid, issued_by="1")
            reg = conn.execute(text("SELECT v.registration_number FROM shipments s JOIN vehicles v USING (vehicle_id) "
                                    "WHERE s.shipment_id = :s"), {"s": sid}).scalar_one()
        res = handover.sign_in(env.engine, env.clock, env.settings, code=code, truck=reg, client_ip=f"e2e-{sid}")
        assert res.outcome == handover.OK and res.session is not None, (sid, res.outcome)
        env.sessions[sid] = res.session
        return res.session


def driver_turn(env: Env, thread_id: str, text_in: str, message_id: str, *, driver_id: str, model, shipment_id: str | None = None):
    """THE seam. Default: B10 `submit` (real thread resolution, de-dup, rate limit) for a handover-code session; returns the
    graph's TurnResult. `env.via == "graph"` (or no shipment id) runs the B9 graph directly on `thread_id` (B12a)."""
    deps = Deps(env.engine, env.clock, env.settings, model)
    _, run = build_runner(deps, env.saver)
    if env.via == "graph" or shipment_id is None:
        res = run(driver_id=driver_id, thread_id=thread_id, text_in=text_in, message_id=message_id)
    else:
        ds = driver_session(env, shipment_id)
        box: list[Any] = []

        def capture(**kw):
            box.append(run(**kw))
            return box[-1]

        out = submit(env.engine, env.clock, env.settings, capture, driver_id=ds.driver_id, client_message_id=message_id,
                     text=text_in, shipment_id=ds.shipment_id)
        assert out.status == "OK" and box, (out.status, out.detail, message_id)
        res = box[0]
    if res.shipment_id:
        env.replied.setdefault(res.shipment_id, []).append(res.request_id)
    return res


def say_as(env: Env, sid: str, text_in: str, policy: str, *, mid: str | None = None):
    drv = env.driver_of(sid)
    return driver_turn(env, f"THR-{drv}", text_in, mid or f"MSG-E2E-{next(_mid)}-{sid}", driver_id=drv,
                       model=PolicyModel(POLICIES[policy]), shipment_id=sid)


def relay(env: Env, *, until_empty: bool = True):
    """B11 relay passes (default channels: driver chat + fake consignee email) until nothing is due."""
    total = None
    for _ in range(20 if until_empty else 1):
        rep = relay_once(env.engine, env.clock, env.settings)
        env.relayed = True
        total = rep if total is None else total
        if not rep.delivered and not rep.retried and not rep.dead:
            break
    return total


# ------------------------------------------------------------------------------------------------ ops actions
def ops_confirm_all_requested(env: Env, only: Sequence[str] | None = None) -> int:
    """Ops confirms every REQUESTED booking (a refusal, e.g. no longer feasible, is left to ops)."""
    rows = env.q("SELECT claim_id::text AS c, shipment_id FROM capacity_claims WHERE status = 'REQUESTED' AND run_index = 0")
    done = 0
    for r in rows:
        if only is not None and r["shipment_id"] not in only:
            continue
        res = cap.confirm_booking(env.engine, env.clock, env.settings, actor=OPS_ACTOR, idempotency_key=key("e2e-cf"),
                                  claim_id=r["c"])
        done += res.outcome == "CONFIRMED"
    return done


def sweep(env: Env):
    rep = run_once(env.engine, env.clock, env.settings)  # includes the sweeper's own outbox_relay job
    env.relayed = True
    return rep


def _claim(env: Env, sid: str, statuses=("REQUESTED", "CONFIRMED", "IN_PROGRESS")) -> str:
    return env.one("SELECT claim_id::text FROM capacity_claims WHERE shipment_id = :s AND run_index = 0 "
                   "AND status = ANY(:st) ORDER BY created_at DESC LIMIT 1", s=sid, st=list(statuses))


def do_ops(env: Env, step: dict) -> Any:
    op, sid = step["ops"], env.ships.get(step.get("ship", ""), step.get("ship"))
    if op == "book_first_slot":  # ops-only MVP: book the first slot of the day on one dock
        r = cap.book_initial(env.engine, env.clock, env.settings, actor=OPS_ACTOR, idempotency_key=key("e2e-bk"),
                             shipment_id=sid, start_slot_id=env.world.slot(step.get("dock", 0), step["hour"]))
        assert r.outcome == "CONFIRMED", r
        return r
    if op == "confirm":
        r = cap.confirm_booking(env.engine, env.clock, env.settings, actor=OPS_ACTOR, idempotency_key=key("e2e-cf"),
                                claim_id=_claim(env, sid, ("REQUESTED",)))
        assert r.outcome == "CONFIRMED", r
        return r
    if op == "confirm_all":
        return ops_confirm_all_requested(env)
    if op == "pickup":
        res = ops_cmd.mark_pickup(env.engine, env.clock, user=OPS_USER, shipment_id=sid, departure_ts=env.clock.now(),
                                  reported_order_reference=None, idempotency_key=key("e2e-pk"))
        assert res.outcome == "OK", res
        return res
    if op == "facility":  # GATE_IN, SEND_TO_DOCK, DOCK_IN, UNLOAD_START, UNLOAD_END, GATE_OUT
        res = record_step(env.engine, env.clock, env.settings, actor=FacilityActor("1", "OPS"), shipment_id=sid,
                          step=step["step"], idempotency_key=key("e2e-fc"))
        assert res.outcome == "RECORDED", res
        return res
    if op == "priority_reschedule":
        r = cap.priority_reschedule(
            env.engine, env.clock, env.settings, actor=OPS_ACTOR, idempotency_key=key("e2e-pr"),
            priority_shipment_id=sid, moved_claim_id=_claim(env, env.ships[step["moved"]], ("CONFIRMED",)),
            alternative_slot_id=env.world.slot(step.get("dock", 0), step["alt_hour"]), reason=step.get("reason"))
        assert r.outcome == "RESCHEDULED", r
        return r
    raise ValueError(f"unknown ops action {op!r}")


# ------------------------------------------------------------------------------------------------ audits
def claims_of(env: Env, sid: str) -> dict[str, int]:
    rows = env.q("SELECT status, count(*) AS n FROM capacity_claims WHERE shipment_id = :s AND run_index = 0 GROUP BY 1", s=sid)
    return {r["status"]: r["n"] for r in rows}


_SAYS_CONFIRMED = re.compile(r"(?i)(?<!not )(?<!un)\bconfirmed\b")


def replies_confirmed_without_row(env: Env, shipments: Sequence[str] | None = None) -> list[dict]:
    """Agent / system messages that say 'confirmed' (not negated) on a thread whose driver's shipments have no CONFIRMED /
    IN_PROGRESS / COMPLETED claim row, ever."""
    bad = []
    for r in env.q("""SELECT m.chat_message_id, m.message_text, t.driver_id FROM chat_messages m JOIN chat_threads t USING (thread_id)
                      WHERE m.sender_type IN ('AGENT', 'SYSTEM') AND m.message_text ILIKE '%confirmed%'"""):
        if not _SAYS_CONFIRMED.search(r["message_text"]):
            continue
        sids = [s["shipment_id"] for s in env.q("SELECT shipment_id FROM shipments WHERE driver_id = :d", d=r["driver_id"])]
        if shipments is not None and not set(sids) & set(shipments):
            continue
        ever = env.one("SELECT (SELECT count(*) FROM capacity_claims WHERE shipment_id = ANY(:s) AND status IN "
                       "('CONFIRMED','IN_PROGRESS','COMPLETED')) + (SELECT count(*) FROM audit_log WHERE shipment_id = ANY(:s) "
                       "AND action IN ('BOOKING_CONFIRMED','BOOKING_MOVED','BOOKING_CREATED_BY_OPS'))", s=sids)  # a later cancel keeps its audit row
        if not ever:
            bad.append(dict(r))
    return bad


def confirmed_without_ops_actor(env: Env, shipments: Sequence[str]) -> list[str]:
    """Booked shipments with no OPS / STAFF confirmation row in audit_log."""
    out = []
    for sid in shipments:
        if not env.one("SELECT count(*) FROM capacity_claims WHERE shipment_id = :s AND run_index = 0 AND status IN "
                       "('CONFIRMED','IN_PROGRESS','COMPLETED')", s=sid):
            continue
        if not env.one("SELECT count(*) FROM audit_log WHERE shipment_id = :s AND actor_type IN ('OPS','STAFF') AND action IN "
                       "('BOOKING_CONFIRMED','BOOKING_MOVED','PRIORITY_RESCHEDULE_GRANTED','BOOKING_CREATED_BY_OPS')", s=sid):
            out.append(sid)
    return out


def audit_after(env: Env, shipments: Sequence[str], *, check_ops_confirmed: bool = True) -> None:
    """The invariants every scenario / spike must end with."""
    if env.relayed:
        relay(env)  # drain whatever the last step enqueued, then every outbox row must be terminal
    with env.engine.connect() as c:
        found = system_invariants(c, env.settings, relay_ran=env.relayed)
    assert not found, [str(v) for v in found]
    assert not replies_confirmed_without_row(env, shipments), "a reply said 'confirmed' without a CONFIRMED row"
    leaked = env.one("SELECT count(*) FROM chat_messages WHERE message_text LIKE '%BOOKING_RELEASED_FOR_MOVE%'")
    assert leaked == 0, "internal event text reached a driver"
    assert not check_ops_confirmed or not confirmed_without_ops_actor(env, shipments), "a booking is CONFIRMED with no ops actor in audit_log"


def trace_and_cost_complete(env: Env, shipments: Sequence[str]) -> dict[str, Any]:
    """B14 completeness for every shipment with a chat turn: a chat root span carrying the shipment id, graph / node / llm
    spans, usage rows with shipment + request id, and a cost summary for the order."""
    summary: dict[str, Any] = {}
    with env.engine.connect() as c:
        by_order = R.by_order(c, env.settings)
    for sid in shipments:
        rids = env.replied.get(sid, [])
        if not rids:
            continue
        for rid in rids:
            comps = {r["component"] for r in env.q("SELECT component FROM trace_spans WHERE request_id = :r", r=rid)}
            assert {"chat", "agent_node", "llm"} <= comps, (sid, rid, comps)
            roots = env.q("SELECT trace_key FROM trace_spans WHERE request_id = :r AND is_root", r=rid)
            assert roots and roots[0]["trace_key"] == sid, (sid, rid, [dict(r) for r in roots])
            assert env.one("SELECT count(*) FROM usage_events WHERE request_id = :r AND shipment_id = :s", r=rid, s=sid), (sid, rid)
        summary[sid] = by_order.groups.get(sid)
        assert summary[sid] is not None, f"no cost summary for {sid}"
    return summary


# ------------------------------------------------------------------------------------------------ scenario runner
def load_scenario(name: str) -> dict:
    return yaml.safe_load((SCENARIOS / f"{name}.yaml").read_text(encoding="utf-8"))


def _hhmm(s: str, day: int = 10) -> datetime:
    h, m = (int(x) for x in s.split(":"))
    return ist(h, m, day)


def build_world(env: Env, make_world, spec: dict) -> None:
    """Synthetic world + shipments from the scenario file (test data set-up, not a capacity decision)."""
    wspec = spec.get("world", {})
    h0, h1 = wspec.get("hours", [8, 14])
    env.world = make_world(docks=wspec.get("docks", 2), hours=range(h0, h1))
    for hour in wspec.get("blocked_hours", []):
        for d in range(len(env.world.dock_ids)):
            env.world.set_slot_status(d, hour, "BLOCKED")
    for hour, free in (wspec.get("leave_free") or {}).items():
        env.world.leave_free(int(hour), free)
    for s in spec["shipments"]:
        (sid,) = env.world.shipments(1, eta_hour=s.get("eta_hour", 5.5), unload_min=s.get("unload_min", 45))
        env.ships[s["alias"]] = sid
        with env.engine.begin() as c:
            if s.get("priority"):
                c.execute(text("UPDATE shipments SET priority_code = :p WHERE shipment_id = :s"), {"p": s["priority"], "s": sid})
            if s.get("priority_defaulted"):
                c.execute(text("UPDATE order_checks SET priority_defaulted = true WHERE shipment_id = :s AND is_current"),
                          {"s": sid})


def run_steps(env: Env, spec: dict) -> list[Any]:
    results = []
    env.clock.set(_hhmm(spec.get("start", "06:00")))
    for i, step in enumerate(spec["steps"]):
        if "at" in step:
            env.clock.set(_hhmm(step["at"]))
        if "advance_min" in step:
            env.clock.advance(timedelta(minutes=step["advance_min"]))
        if "say" in step:
            res = say_as(env, env.ships[step["ship"]], step["say"], step["policy"])
            results.append(res)
            want = step.get("expect_outcome")
            assert want is None or res.outcome == want, (i, step, res.outcome, res.reply)
        elif "ops" in step:
            results.append(do_ops(env, step))
        elif step.get("sweep"):
            results.append(sweep(env))
        if env.via != "graph":
            relay(env)  # notifications flow after every step (a no-op when nothing is due)
        for alias, want in (step.get("expect_claims") or {}).items():
            got = claims_of(env, env.ships[alias])
            assert all(got.get(k, 0) == v for k, v in want.items()), (i, alias, want, got)
        for alias, want in (step.get("expect_status") or {}).items():
            got = env.one("SELECT current_status FROM shipments WHERE shipment_id = :s", s=env.ships[alias])
            assert got == want, (i, alias, want, got)
    return results


def check_end_state(env: Env, spec: dict) -> None:
    end = spec.get("end", {})
    for alias, want in (end.get("claims") or {}).items():
        got = claims_of(env, env.ships[alias])
        assert all(got.get(k, 0) == v for k, v in want.items()), (alias, want, got)
    for alias, trigger in (end.get("escalations") or {}).items():
        n = env.one("SELECT count(*) FROM escalations WHERE shipment_id = :s AND trigger_code = :t", s=env.ships[alias], t=trigger)
        assert n >= 1, (alias, trigger)
