"""LOAD-TEST ONLY. A deterministic stand-in for the LLM with realistic latency, used to measure SetuHaul itself.

It is built only when LLM_PROVIDER=loadfake AND SETUHAUL_LOADFAKE_ENABLED=1 AND APP_ENV is not production (see
`factory.build_model`). It never decides capacity: it only calls the same tools a real model would, so the real
holds / requests / cancels run in code. It reads the driver's message by keyword and replays the correct tool path."""
from __future__ import annotations

import itertools
import json
import random
import re
import time
from typing import Any, Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from setuhaul.llm.base import LLMResult, LLMUsage

ENABLE_ENV = "SETUHAUL_LOADFAKE_ENABLED"
_ids = itertools.count(1)


def _since_last_human(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    idx = max((i for i, m in enumerate(messages)
               if isinstance(m, HumanMessage) and not str(m.content).startswith("[CHECK")), default=0)
    return list(messages[idx:])


def _results(messages: Sequence[BaseMessage]) -> list[tuple[str, dict]]:
    names = {c["id"]: c["name"] for m in messages if isinstance(m, AIMessage) for c in m.tool_calls}
    out = []
    for m in messages:
        if isinstance(m, ToolMessage):
            try:
                out.append((names.get(m.tool_call_id, "?"), json.loads(m.content)))
            except ValueError:
                out.append((names.get(m.tool_call_id, "?"), {}))
    return out


def _last_options(messages: Sequence[BaseMessage]) -> list[dict]:
    for name, out in reversed(_results(messages)):
        if name == "search_window_options" and out.get("options"):
            return out["options"]
    return []


class LoadFakeModel:
    provider = "loadfake"
    model_id = "loadfake-1"

    def __init__(self, min_s: float = 1.5, max_s: float = 4.0, sleep=time.sleep, rng: random.Random | None = None):
        self.min_s, self.max_s, self._sleep, self._rng = min_s, max_s, sleep, rng or random.Random()

    def _reply(self, text: str) -> tuple[str, list[tuple[str, dict]]]:
        return text, []

    def plan(self, messages: Sequence[BaseMessage]) -> tuple[str, list[tuple[str, dict]]]:
        """(text, tool calls) for the next LLM call of this turn."""
        human = [m for m in messages if isinstance(m, HumanMessage) and not str(m.content).startswith("[CHECK")]
        said = str(human[-1].content).lower() if human else ""
        res = _results(_since_last_human(messages))
        last = res[-1] if res else None
        if "cancel" in said and "yes" not in said and "send" not in said:
            if last is None:
                return "", [("prepare_cancel", {})]
            return "Cancelling would leave you without a slot. Do you want me to cancel it anyway? Reply yes.", []
        if said.strip().startswith("yes"):
            if last is None:
                return "", [("cancel_booking", {})]
            return "Your booking is cancelled.", []
        if "gate" in said and "delay" not in said:
            if last is None:
                return "", [("report_facility_status", {"status": "GATE_IN"})]
            return "Thanks, I noted that you are at the gate. The gate staff keep the official record.", []
        if "send" in said and "ops" in said:
            if last is None:
                return "", [("request_booking", {})]
            ok = last[1].get("outcome") == "REQUESTED"
            return ("Sent to ops, not confirmed yet." if ok else "There is nothing to send to ops yet."), []
        if "option" in said or "pick" in said:
            m = re.search(r"(\d+)", said)
            n = int(m.group(1)) if m else 1
            if last is None:
                if _last_options(messages):
                    opts = _last_options(messages)
                    return "", [("hold_window", {"option_id": opts[min(n, len(opts)) - 1]["option_id"]})]
                return "", [("search_window_options", {})]
            name, out = last
            holds = sum(1 for k, _ in res if k == "hold_window")
            if name == "search_window_options":
                opts = out.get("options") or []
                if not opts:
                    return "Sorry, no window is free right now. Do you want me to pass this to the ops team?", []
                return "", [("hold_window", {"option_id": opts[min(n, len(opts)) - 1]["option_id"]})]
            if name == "hold_window":
                if out.get("outcome") == "HELD":
                    return "Your window is held, not confirmed. Shall I send it to ops?", []
                if holds < 3:
                    return "", [("search_window_options", {})]
                return "Sorry, that window is no longer available. Do you want me to pass this to the ops team?", []
            return "Sorry, that window is no longer available.", []
        if "delay" in said or "late" in said or "eta" in said:
            mins = re.search(r"(\d+)\s*(?:min|m\b)", said)
            minutes = int(mins.group(1)) if mins else 30
            if last is None:
                return "", [("record_eta_update", {"delay_minutes": minutes, "delay_reason_code": "TRAFFIC"})]
            name, out = last
            if name == "record_eta_update":
                return "", [("search_window_options", {})]
            opts = out.get("options") or []
            if not opts:
                return "I could not find a free window now. Do you want me to pass this to the ops team?", []
            lines = [f"Option {i}: dock {o.get('dock')}, {str(o.get('window_start'))[11:16]} to {str(o.get('window_end'))[11:16]}, "
                     f"{o.get('slot_count')} slots" for i, o in enumerate(opts, 1)]
            return "Here are your options. Showing options reserves nothing. " + "; ".join(lines) + ". Which one?", []
        return "Please tell me if you are delayed, or which option you want.", []

    def invoke(self, messages: Sequence[BaseMessage], tools: Sequence[dict[str, Any]]) -> LLMResult:
        started = time.perf_counter()
        self._sleep(self._rng.uniform(self.min_s, self.max_s))
        text, calls = self.plan(messages)
        tool_calls = [{"name": n, "args": a, "id": f"call_lf{next(_ids)}", "type": "tool_call"} for n, a in calls]
        return LLMResult(message=AIMessage(content=text, tool_calls=tool_calls), usage=LLMUsage(900, 40 + len(text) // 4),
                         provider=self.provider, model=self.model_id,
                         finish_reason="tool_calls" if tool_calls else "stop",
                         latency_ms=(time.perf_counter() - started) * 1000)
