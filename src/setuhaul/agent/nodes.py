"""The nine graph nodes. Every node is deterministic code except `agent`, which is the only place the LLM is called.
No booking rules live here: feasibility, holds, priority and cancel rules stay in the capacity code behind the B8 tools.

Tracing / metering: `Nodes.wrap` opens a span `agent_node.<name>` per node and meters one `graph_node` usage row.
Guard decisions get their own `guard.<name>` span; LLM calls a `llm.call` span; tool calls get their span from B8.
No message text or argument values go into spans or usage rows.
"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from opentelemetry import trace
from pydantic import ValidationError
from sqlalchemy import text

from setuhaul import db, offers as OFF
from setuhaul.agent import guards as G
from setuhaul.agent.state import AgentState
from setuhaul.agent_tools import TOOLS, ToolContext, call_tool, decode_option_id, is_explicit_yes, json_schemas, llm_view
from setuhaul.agent_tools import common as C
from setuhaul.agent_tools import schemas as S
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.ledger import write_outbox
from setuhaul.llm.base import ChatModel, LLMError, safe_token
from setuhaul.metering import record_usage
from setuhaul.tracing import start_span

log = logging.getLogger(__name__)
SYSTEM_PROMPT = (Path(__file__).parent / "prompts" / "system.md").read_text(encoding="utf-8")
CHECK_PREFIX = "[CHECK, not from the driver]"
NO_SHIPMENT_TOOLS = {"get_driver_context", "escalate_to_ops"}  # work without a chosen load
FACT_LISTS = ("times", "docks", "statuses")


@dataclass
class Deps:
    engine: Any
    clock: Clock
    settings: Settings
    model: ChatModel


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def swap_clock_time(reply: str, old_hm: str, new_hm: str) -> str:
    """Replace the hold-expiry clock time only; a time that is part of a range ("10:30-11:30", "10:30 to 11:30") is a
    window time and stays."""
    import re
    pat = re.compile(r"(?<![\d:])" + re.escape(old_hm) + r"(?![\d:])")
    rng = re.compile(r"(?:[-–—]\s*|\bto\s+)$")
    rng_after = re.compile(r"^\s*(?:[-–—]|to\s)\s*\d{1,2}:\d{2}")

    def sub(m: "re.Match[str]") -> str:
        before, after = reply[:m.start()], reply[m.end():]
        return m.group(0) if (rng.search(before) or rng_after.match(after)) else new_hm
    return pat.sub(sub, reply)


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _set_attr(**attrs: Any) -> None:
    span = trace.get_current_span()
    if span.is_recording():
        for k, v in attrs.items():
            if v is not None:
                span.set_attribute(k, v)


def _facts_to_lists(facts: dict[str, set[str]]) -> dict[str, list[str]]:
    return {k: sorted(facts[k]) for k in FACT_LISTS}


class Nodes:
    def __init__(self, deps: Deps):
        self.d = deps
        self.s = deps.settings

    # ------------------------------------------------------------------------------------ plumbing
    def wrap(self, name: str, fn: Callable[[AgentState], dict[str, Any]]) -> Callable[[AgentState], dict[str, Any]]:
        def run(state: AgentState) -> dict[str, Any]:
            with start_span(f"agent_node.{name}", shipment_id=state.get("shipment_id"), node=name) as span:
                out = fn(state)
                span.set_attribute("route", str(out.get("route") or ""))
                self._meter(state, "graph_node", 1, node=name)
                return out

        run.__name__ = name
        return run

    def _trace_shipment(self, state: AgentState) -> str | None:
        return state.get("shipment_id")

    def _request_id(self) -> str | None:
        return (trace.get_current_span().attributes or {}).get("request_id")

    def _meter(self, state: AgentState, unit: str, quantity: float, *, component: str = "agent_graph",
               provider: str | None = None, model: str | None = None, **attrs: Any) -> None:
        """One usage_events row, own transaction; a metering failure never breaks a run. No text, tokens only."""
        try:
            rid = self._request_id()
            attributes = {k: v for k, v in attrs.items() if v is not None}
            if rid:
                attributes.setdefault("graph_run_id", rid)
                attributes.setdefault("request_id", rid)
            with db.transaction(self.d.engine) as conn:
                record_usage(conn, self.d.clock, component=component, unit=unit, quantity=quantity,
                             shipment_id=self._trace_shipment(state), thread_id=state.get("thread_id"),
                             provider=provider, model=model, attributes=attributes)
        except Exception:  # noqa: BLE001 - never breaks a run, but never silent: error with the trace id (shipment id)
            log.error("graph metering failed for %s (trace_id=%s request_id=%s thread_id=%s)", unit,
                      self._trace_shipment(state), self._request_id(), state.get("thread_id"), exc_info=True)

    def _guard_span(self, name: str, state: AgentState, passed: bool, reason: str | None = None):
        with start_span(f"guard.{name}", shipment_id=state.get("shipment_id"), guard=name,
                        decision="pass" if passed else "block", reason_code=reason):
            pass
        if not passed:
            self._meter(state, "guard_block", 1, component="agent_guard", node=name)

    def _ctx(self, state: AgentState, *, explicit_yes: bool = False, token: str | None = None,
             index: int = 0) -> ToolContext:
        return ToolContext(
            engine=self.d.engine, clock=self.d.clock, settings=self.s, driver_id=state["driver_id"],
            thread_id=state["thread_id"], message_id=state["message_id"], turn_call_index=index,
            explicit_yes=explicit_yes, pending_cancel_token=token, shipment_id=state.get("shipment_id"),
            recent_tool_results=tuple(state.get("tool_results_this_turn") or ()))

    # ------------------------------------------------------------------------------------ load_context
    def load_context(self, state: AgentState) -> dict[str, Any]:
        s, now = self.s, self.d.clock.now()
        thread_id, driver_id = state["thread_id"], state["driver_id"]
        with db.transaction(self.d.engine) as conn:
            conn.execute(text(
                "INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, sender_reference, message_text, "
                "message_ts, external_message_id) VALUES (:m, :t, 'DRIVER', :d, :txt, :now, :m) "
                "ON CONFLICT (chat_message_id) DO NOTHING"),
                {"m": state["message_id"], "t": thread_id, "d": driver_id, "txt": state["driver_text"], "now": now})
            row = conn.execute(text(
                "SELECT t.shipment_id, coalesce(c.takeover, false) AS takeover FROM chat_threads t "
                "LEFT JOIN thread_controls c ON c.thread_id = t.thread_id WHERE t.thread_id = :t"),
                {"t": thread_id}).mappings().one()
        bound = row["shipment_id"]
        base = {**state, "shipment_id": bound}
        listing = call_tool(self._ctx(base), "get_driver_context", {})
        loads = [json.loads(sh.model_dump_json()) for sh in listing.shipments]
        open_ids = [ld["shipment_id"] for ld in loads]
        if bound not in open_ids:
            bound = None
        effective = bound or (open_ids[0] if len(open_ids) == 1 else None)
        needs_choice = len(open_ids) > 1 and bound is None
        update: dict[str, Any] = {"takeover": bool(row["takeover"]), "loads": loads, "shipment_id": effective,
                                  "needs_shipment_choice": needs_choice}
        if effective != state.get("shipment_id"):  # a different load than last turn: drop state tied to the old one
            update.update(shown_options={}, active_hold=None, pending_cancel=None)
        facts = G.collect_facts({"loads": loads})
        context: dict[str, Any] = {"now_local": None, "open_loads": loads, "chosen_shipment_id": effective,
                                   "needs_shipment_choice": needs_choice}
        detail = None
        if effective:
            detail = json.loads(call_tool(self._ctx({**base, "shipment_id": effective}), "get_booking_status",
                                          {}).model_dump_json())
            G.collect_facts(detail, facts)
            eta = detail.get("latest_eta")
            if eta:
                with self.d.engine.connect() as conn:
                    orig = conn.execute(text("SELECT original_eta_ts FROM shipments WHERE shipment_id = :s"),
                                        {"s": effective}).scalar_one_or_none()
                point = _parse(eta["point"])
                context["current_eta"] = eta["point"]
                if orig is not None and point is not None:
                    context["original_eta"] = _iso(orig.astimezone(point.tzinfo))
                    context["current_eta_minutes_after_original"] = int((point - orig).total_seconds() // 60)
                    G.collect_facts({"x": context["original_eta"]}, facts)
            context["waitlist"] = detail.get("waitlist")
            context["booking"] = detail.get("booking")
        local = _parse(context.get("current_eta")) or next(
            (_parse(ld["booking"]["window_start"]) for ld in loads if ld["booking"].get("window_start")), None)
        context["now_local"] = _iso(now.astimezone(local.tzinfo)) if local else _iso(now)
        # stale state against DB truth
        pc = state.get("pending_cancel") if effective == state.get("shipment_id") else None
        db_expiry = _parse((detail or {}).get("pending_cancel_expires_at"))
        if pc and (db_expiry is None or db_expiry <= now or (_parse(pc.get("expires_at")) or now) <= now):
            pc = None
        update["pending_cancel"] = pc
        booking = (detail or {}).get("booking") or {}
        update["active_hold"] = ({"claim_id": booking["claim_id"], "expires_at": booking.get("expires_at") or ""}
                                 if booking.get("state") == "HELD" and booking.get("claim_id") else None)
        max_age = timedelta(minutes=s.agent_option_max_age_min)
        shown = {} if "shown_options" in update else dict(state.get("shown_options") or {})
        update["shown_options"] = {k: v for k, v in shown.items() if (_parse(v) or now) + max_age > now}
        last = [] if effective != state.get("shipment_id") else [
            o for o in (state.get("last_offered_options") or []) if o["option_id"] in update["shown_options"]]
        update["last_offered_options"] = last
        if last:
            context["options_last_offered"] = [f"{o['n']} -> {o['option_id']} ({OFF.describe(o)})" for o in last]
        update["context"] = context
        update["snapshot_facts"] = _facts_to_lists(facts)
        _set_attr(takeover=bool(row["takeover"]), needs_shipment_choice=needs_choice)
        root = _root_span()
        if root is not None and effective:
            root.set_attribute("shipment_id", effective)
        update["route"] = "takeover" if row["takeover"] else "input_guard"
        return update

    # ------------------------------------------------------------------------------------ forward_to_ops
    def forward_to_ops(self, state: AgentState) -> dict[str, Any]:
        clean, _ = G.neutralise(state["driver_text"][: self.s.agent_input_max_chars])
        with db.transaction(self.d.engine) as conn:
            conn.execute(text("UPDATE chat_messages SET requires_human_review = true WHERE chat_message_id = :m"),
                         {"m": state["message_id"]})
            write_outbox(conn, self.d.clock, event_type="TAKEOVER_MESSAGE", aggregate_type="chat_message",
                         aggregate_id=state["message_id"], shipment_id=state.get("shipment_id"),
                         payload={"thread_id": state["thread_id"], "chat_message_id": state["message_id"]},
                         dedupe_key=f"takeover:{state['message_id']}")
        return {"messages": [HumanMessage(content=clean)], "outcome": "TAKEOVER_FORWARDED", "reply": None,
                "route": "end"}

    # ------------------------------------------------------------------------------------ input_guard
    def input_guard(self, state: AgentState) -> dict[str, Any]:
        raw = state["driver_text"]
        if len(raw) > self.s.agent_input_max_chars:
            self._guard_span("input", state, False, "INPUT_TOO_LONG")
            return {"messages": [HumanMessage(content="[message too long, not read]")], "reply": self.s.agent_reply_input_too_long,
                    "reply_is_template": True, "outcome": "INPUT_TOO_LONG", "route": "respond"}
        if G.safety_hit(raw, self.s.agent_safety_words):
            self._guard_span("input", state, False, "SAFETY_KEYWORD")
            return {"messages": [HumanMessage(content="[safety message passed to operations]")],
                    "escalation": {"trigger_code": "E5", "summary_code": "SAFETY_KEYWORD", "facts": {}},
                    "route": "escalate"}
        if G.safety_hit(raw, self.s.agent_human_request_phrases):
            self._guard_span("input", state, False, "HUMAN_REQUESTED")
            return {"messages": [HumanMessage(content="[driver asked for a person: passed to operations]")],
                    "escalation": {"trigger_code": "E10", "summary_code": "DRIVER_ASKED_FOR_PERSON", "facts": {}},
                    "route": "escalate"}
        clean, flagged = G.neutralise(raw)
        self._guard_span("input", state, True, "INJECTION_MARKER_REMOVED" if flagged else None)
        return {"messages": [HumanMessage(content=clean or "[empty message]")], "route": "agent"}

    # ------------------------------------------------------------------------------------ agent (the only LLM call)
    def agent(self, state: AgentState) -> dict[str, Any]:
        iteration = state.get("agent_iterations", 0) + 1
        if iteration > self.s.agent_max_iterations:
            self._guard_span("loop_limit", state, False, "MAX_ITERATIONS")
            return {"agent_iterations": iteration, "route": "escalate",
                    "escalation": {"trigger_code": "AGENT_UNRESOLVED", "summary_code": "LOOP_LIMIT", "facts": {}}}
        messages = self._llm_messages(state)
        with start_span("llm.call", shipment_id=state.get("shipment_id"), provider=safe_token(self.d.model.provider),
                        model=safe_token(self.d.model.model_id)) as span:
            try:
                result = self.d.model.invoke(messages, json_schemas())
            except LLMError as exc:
                span.set_attribute("error_code", exc.code)
                span.set_attribute("retries", exc.retries)
                self._meter(state, "llm_error", 1, component="llm", provider=safe_token(self.d.model.provider),
                            model=safe_token(self.d.model.model_id), retry=exc.retries, status=safe_token(exc.code))
                return {"agent_iterations": iteration, "route": "escalate",
                        "escalation": {"trigger_code": "AGENT_UNRESOLVED", "summary_code": "LLM_UNAVAILABLE", "facts": {}}}
            span.set_attribute("input_tokens", result.usage.input_tokens)
            span.set_attribute("output_tokens", result.usage.output_tokens)
            span.set_attribute("latency_ms", round(result.latency_ms, 1))
            span.set_attribute("retries", result.retries)
            span.set_attribute("finish_reason", safe_token(result.finish_reason))
            span.set_attribute("guardrail_intervened", bool(result.guardrail_intervened))
            span_id = format(span.get_span_context().span_id, "016x")
            provider, model = safe_token(result.provider), safe_token(result.model)
            for unit, qty in (("LLM_INPUT_TOKENS", result.usage.input_tokens), ("LLM_OUTPUT_TOKENS", result.usage.output_tokens)):
                self._meter(state, unit, qty, component="llm", provider=provider, model=model, node="agent",
                            retry=result.retries, span_id=span_id, finish_reason=safe_token(result.finish_reason))
        ai = result.message
        calls = [{**c, "id": c.get("id") or f"call_{uuid.uuid4().hex[:12]}"} for c in ai.tool_calls]
        ai = AIMessage(content=G.strip_reasoning(str(ai.content or "")), tool_calls=calls)  # reasoning blocks never reach the guard or the driver
        return {"messages": [ai], "agent_iterations": iteration, "route": "tool_guard" if calls else "output_guard"}

    def _clean_history(self, messages: list) -> list:
        """Hide what a small model would copy into new replies: earlier turns that ended in the hand-off template,
        earlier escalate_to_ops calls, drafts the output guard blocked and the [CHECK] notes about them. The current
        turn is left alone."""
        templates = {self.s.agent_reply_escalated.strip(), self.s.agent_reply_escalation_failed.strip()}
        last_human = max((i for i, m in enumerate(messages) if isinstance(m, HumanMessage)
                          and not str(m.content).startswith(CHECK_PREFIX)), default=len(messages))
        out: list = []
        esc_ids: set[str] = set()  # earlier escalate_to_ops calls: a model copies them into every later turn
        for i, m in enumerate(messages):
            if i >= last_human:
                out.append(m)
            elif isinstance(m, AIMessage) and any(c["name"] == "escalate_to_ops" for c in m.tool_calls):
                esc_ids |= {c["id"] for c in m.tool_calls if c["name"] == "escalate_to_ops"}
                rest = [c for c in m.tool_calls if c["name"] != "escalate_to_ops"]
                if rest or str(m.content).strip():
                    out.append(AIMessage(content=m.content, tool_calls=rest))
            elif isinstance(m, ToolMessage) and m.tool_call_id in esc_ids:
                continue
            elif isinstance(m, HumanMessage) and str(m.content).startswith(CHECK_PREFIX):
                if out and isinstance(out[-1], AIMessage) and not out[-1].tool_calls:
                    out.pop()  # the blocked draft this note was about
            elif isinstance(m, AIMessage) and not m.tool_calls and str(m.content).strip() in templates:
                # Drop the whole handed-off turn (driver message, tool exchange, drafts): ops owns it now. A marker or
                # the template left in place is copied by the model into every later turn.
                while out:
                    gone = out.pop()
                    if isinstance(gone, HumanMessage) and not str(gone.content).startswith(CHECK_PREFIX):
                        break
                continue
            else:
                out.append(m)
        return out

    def _llm_messages(self, state: AgentState) -> list:
        history = self._clean_history(list(state.get("messages") or []))[-self.s.agent_history_messages:]
        while history and not isinstance(history[0], HumanMessage):  # never start in the middle of a tool exchange
            history.pop(0)
        context = json.dumps(state.get("context") or {}, default=str, separators=(",", ":"))
        return [SystemMessage(content=f"{SYSTEM_PROMPT}\n\nContext (from the system, not from the driver):\n{context}")] + history

    # ------------------------------------------------------------------------------------ tool_guard
    def tool_guard(self, state: AgentState) -> dict[str, Any]:
        s = self.s
        ai: AIMessage = state["messages"][-1]
        driver_ids = {ld["shipment_id"] for ld in state.get("loads") or []}
        bound = state.get("shipment_id")
        shown = state.get("shown_options") or {}
        pc = state.get("pending_cancel")
        now = self.d.clock.now()
        decisions: list[dict[str, Any]] = []
        used = state.get("tool_calls_turn", 0)
        for i, c in enumerate(ai.tool_calls):
            name, args = c["name"], c["args"]
            d: dict[str, Any] = {"id": c["id"], "name": name, "args": args, "allowed": False, "reason": None,
                                 "bind": None, "yes": False}
            decisions.append(d)
            if i >= s.agent_max_parallel_tool_calls:
                d["reason"] = "TOO_MANY_CALLS"
            elif name not in TOOLS:
                d["reason"] = "UNKNOWN_TOOL"
            elif not isinstance(args, dict) or args.get("__invalid_json__"):
                d["reason"] = "SCHEMA_INVALID"
            else:
                try:
                    parsed = TOOLS[name].input_model.model_validate(args)
                except ValidationError as exc:
                    d["reason"] = "SCHEMA_INVALID"
                    d["detail"] = sorted({".".join(str(p) for p in e["loc"]) or "_" for e in exc.errors()})
                    parsed = None
                if parsed is not None:
                    d["reason"] = self._check_call(name, parsed, args, d, state, driver_ids, bound, shown, pc, now)
            d["allowed"] = d["reason"] is None
            self._guard_span("tool", state, d["allowed"], d["reason"])
        allowed = sum(1 for d in decisions if d["allowed"])
        if used + allowed > s.agent_max_tool_calls_per_turn:
            self._guard_span("loop_limit", state, False, "MAX_TOOL_CALLS")
            return {"pending_calls": decisions, "route": "escalate",
                    "escalation": {"trigger_code": "AGENT_UNRESOLVED", "summary_code": "LOOP_LIMIT", "facts": {}}}
        return {"pending_calls": decisions, "route": "tools"}

    def _check_call(self, name, parsed, args, d, state, driver_ids, bound, shown, pc, now) -> str | None:
        named = getattr(parsed, "shipment_id", None)
        if named:
            if named not in driver_ids:
                return "NOT_YOUR_SHIPMENT"
            if named != bound:  # the driver chose one of their own loads: bind it (the tool re-verifies ownership)
                d["bind"] = named
        elif name not in NO_SHIPMENT_TOOLS and state.get("needs_shipment_choice") and not bound:
            return "NEEDS_SHIPMENT_CHOICE"
        if name in ("hold_window", "join_waitlist"):
            oid = getattr(parsed, "option_id", None)
            if oid not in shown or decode_option_id(oid) is None:
                return "OPTION_NOT_SHOWN"
        if name == "cancel_booking":
            if not pc or not pc.get("token"):
                return "CANCEL_NOT_PREPARED"
            if (_parse(pc.get("expires_at")) or now) <= now:
                return "CANCEL_TOKEN_EXPIRED"
            if pc.get("message_id") == state["message_id"]:
                return "CANCEL_SAME_TURN"
            if not is_explicit_yes(state["driver_text"], self.s):
                return "CANCEL_NEEDS_EXPLICIT_YES"
            d["yes"] = True
        if name == "record_eta_update":
            self._cumulative_delay(parsed, d, state)
        return None

    def _cumulative_delay(self, parsed, d, state) -> None:
        """"another 30 min" means 30 minutes after the CURRENT ETA, but delay_minutes counts from the ORIGINAL ETA
        (B8). Convert to an absolute declared_eta_ts here, in code, when the driver's words say it is cumulative."""
        if parsed.delay_minutes is None or not G.CUMULATIVE_CUE.search(state["driver_text"]):
            return
        current = _parse((state.get("context") or {}).get("current_eta"))
        if current is None:
            return
        args = {k: v for k, v in d["args"].items() if k != "delay_minutes"}
        args["declared_eta_ts"] = _iso(current + timedelta(minutes=parsed.delay_minutes))
        d["args"] = args
        d["converted"] = "CUMULATIVE_DELAY"

    # ------------------------------------------------------------------------------------ tools
    def tools(self, state: AgentState) -> dict[str, Any]:
        facts = G.merge_facts(state.get("turn_facts"))
        shown = dict(state.get("shown_options") or {})
        hold, pc = state.get("active_hold"), state.get("pending_cancel")
        shipment_id = state.get("shipment_id")
        results = list(state.get("tool_results_this_turn") or [])
        log_ = list(state.get("tool_log") or [])
        escalation_id = state.get("escalation_id")
        count = state.get("tool_calls_turn", 0)
        out_messages: list[ToolMessage] = []
        now_iso = _iso(self.d.clock.now())
        offered = list(state.get("offered_options") or [])
        tz_cache: dict[str, str] = {}

        def tz_of(facility_id: str) -> str:
            if facility_id not in tz_cache:
                tz_cache[facility_id] = C.facility_tz(self.d.engine, facility_id).key
            return tz_cache[facility_id]
        for d in state["pending_calls"]:
            if not d["allowed"]:
                body = {"outcome": "BLOCKED_BY_GUARD", "reasons": [d["reason"]], **({"fields": d["detail"]} if d.get("detail") else {})}
                out_messages.append(ToolMessage(content=json.dumps(body), tool_call_id=d["id"], name=d["name"]))
                log_.append({"tool": d["name"], "outcome": "BLOCKED_BY_GUARD", "blocked": True, "reason": d["reason"]})
                results.append({"tool": d["name"], "outcome": "BLOCKED_BY_GUARD", "reasons": [d["reason"]]})
                continue
            if d["bind"] and d["bind"] != shipment_id:
                shipment_id = d["bind"]
                shown, hold, pc = {}, None, None
            ctx = ToolContext(
                engine=self.d.engine, clock=self.d.clock, settings=self.s, driver_id=state["driver_id"],
                thread_id=state["thread_id"], message_id=state["message_id"], turn_call_index=count,
                explicit_yes=bool(d["yes"]), pending_cancel_token=(pc or {}).get("token") if d["yes"] else None,
                shipment_id=shipment_id, recent_tool_results=tuple(results))
            out = call_tool(ctx, d["name"], d["args"])
            count += 1
            view = llm_view(d["name"], out)
            G.collect_facts(view, facts)
            out_messages.append(ToolMessage(content=json.dumps(view, default=str), tool_call_id=d["id"], name=d["name"]))
            log_.append({"tool": d["name"], "outcome": out.outcome, "blocked": False})
            results.append({"tool": d["name"], "outcome": out.outcome, "reasons": list(out.reasons)[:5]})
            # state is updated from tool OUTPUTS only
            found = list(getattr(out, "options", []) or []) + list(getattr(out, "alternatives", []) or [])
            for opt in found:
                shown[opt.option_id] = now_iso
            offered = OFF.add_offers(offered, found, tz_of)
            status = getattr(out, "status", None)
            if d["name"] in ("hold_window", "accept_offer"):
                hold = ({"claim_id": out.claim_id, "expires_at": _iso(out.expires_at) if out.expires_at else ""}
                        if status == "HELD" and out.claim_id else hold)
            elif d["name"] in ("request_booking", "release_hold", "cancel_booking") and status is not None:
                hold = None
            if d["name"] == "prepare_cancel" and getattr(out, "token", None) and out.token_expires_at:
                pc = {"token": out.token, "expires_at": _iso(out.token_expires_at), "message_id": state["message_id"]}
            elif d["name"] == "cancel_booking" and (status == "CANCELLED" or "TOKEN" in " ".join(out.reasons)):
                pc = None
            if d["bind"] and getattr(out, "shipment_id", None) == d["bind"] and out.outcome not in (
                    "NOT_YOUR_SHIPMENT", "SHIPMENT_MISMATCH", "SCHEMA_ERROR", "UNKNOWN_TOOL"):
                self._persist_binding(state["thread_id"], d["bind"])
            if d["name"] == "escalate_to_ops" and out.outcome == "ESCALATED":
                escalation_id = getattr(out, "escalation_id", None)
        update: dict[str, Any] = {
            "messages": out_messages, "tool_calls_turn": count, "tool_results_this_turn": results, "tool_log": log_,
            "turn_facts": _facts_to_lists(facts), "shown_options": shown, "active_hold": hold, "pending_cancel": pc,
            "offered_options": offered, "shipment_id": shipment_id, "pending_calls": [], "route": "agent", "escalation_id": escalation_id}
        if offered:
            update["last_offered_options"] = offered
        return update

    def _persist_binding(self, thread_id: str, shipment_id: str) -> None:
        try:
            with db.transaction(self.d.engine) as conn:
                conn.execute(text("UPDATE chat_threads SET shipment_id = :s WHERE thread_id = :t"),
                             {"s": shipment_id, "t": thread_id})
        except Exception:  # noqa: BLE001
            log.warning("could not bind thread to shipment", exc_info=True)

    # ------------------------------------------------------------------------------------ output_guard
    def output_guard(self, state: AgentState) -> dict[str, Any]:
        reply = G.strip_option_ids(G.strip_reasoning(str(state["messages"][-1].content or "")))
        facts = G.merge_facts(state.get("snapshot_facts"), state.get("turn_facts"))
        escalated = any(t.get("tool") == "escalate_to_ops" and t.get("outcome") == "ESCALATED"
                        for t in (state.get("tool_log") or []))
        if not escalated and "REQUESTED" not in facts["statuses"]:
            trimmed = G.drop_false_escalation(reply)
            reply = trimmed or reply  # all of it was the false hand-off line: leave it for the check to block
        reasons = G.check_reply(reply, facts=facts, driver_text=state["driver_text"], driver_id=state.get("driver_id"),
                                escalated=escalated)
        if not reasons:
            self._guard_span("output", state, True)
            return {"reply": reply.strip(), "route": "respond"}
        self._guard_span("output", state, False, reasons[0])
        fails = state.get("guard_fails", 0) + 1
        log.info("output_guard blocked shipment=%s attempt=%d reasons=%s searched=%s", state.get("shipment_id"), fails,
                 ",".join(reasons), any(t.get("tool") == "search_window_options" for t in (state.get("tool_log") or [])))
        if fails > self.s.agent_output_guard_retries:
            return {"guard_fails": fails, "route": "escalate",
                    "escalation": {"trigger_code": "AGENT_UNRESOLVED", "summary_code": "OUTPUT_GUARD",
                                   "facts": {"reason_code": reasons[0]}}}
        note = " ".join(G.REASON_TEXT[r] for r in reasons)
        searched = any(t.get("tool") == "search_window_options" for t in (state.get("tool_log") or []))
        if not searched and {"TIME_NOT_IN_TOOL_RESULTS", "DOCK_NOT_IN_TOOL_RESULTS"} & set(reasons):
            note += (" Options from earlier messages are out of date: call search_window_options now and quote only "
                     "the options it returns.")
        return {"guard_fails": fails, "route": "agent",
                "messages": [HumanMessage(content=f"{CHECK_PREFIX} Your last reply was blocked. {note} "
                                                  "Write the reply again using only facts from the tool results.")]}

    # ------------------------------------------------------------------------------------ respond
    def respond(self, state: AgentState) -> dict[str, Any]:
        reply = state.get("reply") or ""
        marker = f"reply-to:{state['message_id']}"
        reply = self._restart_hold_ttl(state, reply)
        with db.transaction(self.d.engine) as conn:
            existing = conn.execute(text("SELECT chat_message_id FROM chat_messages WHERE external_message_id = :e "
                                         "AND thread_id = :t AND sender_type = 'AGENT'"),
                                    {"e": marker, "t": state["thread_id"]}).scalar_one_or_none()
            if existing is None:
                mid = f"MSG-A-{uuid.uuid4().hex}"
                conn.execute(text(
                    "INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, sender_reference, message_text, "
                    "message_ts, external_message_id) VALUES (:m, :t, 'AGENT', 'setuhaul-agent', :txt, :now, :e)"),
                    {"m": mid, "t": state["thread_id"], "txt": reply, "now": self.d.clock.now(), "e": marker})
                write_outbox(conn, self.d.clock, event_type="DRIVER_REPLY", aggregate_type="chat_message",
                             aggregate_id=mid, shipment_id=state.get("shipment_id"),
                             payload={"thread_id": state["thread_id"], "chat_message_id": mid,
                                      "in_reply_to": state["message_id"]},
                             dedupe_key=f"reply:{state['message_id']}")
                offers = state.get("offered_options") or []
                held_now = any(t.get("tool") == "hold_window" and t.get("outcome") == "HELD" for t in (state.get("tool_log") or []))
                if offers and not state.get("reply_is_template") and not held_now:
                    OFF.persist(conn, mid, offers)
        update: dict[str, Any] = {"route": "end", "outcome": state.get("outcome") or "REPLIED"}
        if state.get("reply_is_template"):
            update["messages"] = [AIMessage(content=reply)]
        return update

    def _restart_hold_ttl(self, state: AgentState, reply: str) -> str:
        """Bug 5: a hold placed THIS turn gets its full TTL from now (when the driver is told). Code does it in the
        locked capacity path; a failure leaves the hold as it was. Returns the reply with the old expiry clock time
        (as the tool showed it) replaced by the new one, so the text matches the card."""
        hold = state.get("active_hold")
        placed = any(t.get("tool") in ("hold_window", "accept_offer") and t.get("outcome") == "HELD"
                     for t in (state.get("tool_log") or []))
        if not (hold and hold.get("claim_id") and placed) or state.get("reply_is_template"):
            return reply
        try:
            from setuhaul.capacity import extend_hold_after_reply
            new = extend_hold_after_reply(self.d.engine, self.d.clock, self.s, claim_id=hold["claim_id"])
            old = _parse(hold.get("expires_at"))
            if new is not None and old is not None:
                old_hm, new_hm = old.strftime("%H:%M"), new.astimezone(old.tzinfo).strftime("%H:%M")
                if old_hm != new_hm:
                    reply = swap_clock_time(reply, old_hm, new_hm)
        except Exception:  # noqa: BLE001
            log.warning("could not restart the hold TTL", exc_info=True)
        return reply

    # ------------------------------------------------------------------------------------ escalate
    def escalate(self, state: AgentState) -> dict[str, Any]:
        esc = state.get("escalation") or {"trigger_code": "AGENT_UNRESOLVED", "summary_code": "UNSPECIFIED", "facts": {}}
        out = call_tool(self._ctx(state, index=state.get("tool_calls_turn", 0)), "escalate_to_ops",
                        {"trigger_code": esc["trigger_code"], "summary_code": esc["summary_code"],
                         "facts": esc.get("facts") or {}})
        ok = out.outcome == "ESCALATED"
        log_ = list(state.get("tool_log") or []) + [{"tool": "escalate_to_ops", "outcome": out.outcome, "blocked": False}]
        return {"reply": self.s.agent_reply_escalated if ok else self.s.agent_reply_escalation_failed,
                "reply_is_template": True, "outcome": "ESCALATED" if ok else "ESCALATION_FAILED", "route": "respond",
                "escalation_id": getattr(out, "escalation_id", None), "tool_log": log_}


def _root_span():
    """The chat.run root span of this run (the first ancestor with kind=chat), when recording."""
    from setuhaul.tracing import _root_span as holder
    root = holder.get()
    return root if root is not None and root.is_recording() else None
