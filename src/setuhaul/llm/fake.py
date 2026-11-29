"""ScriptedFakeModel: a list of scripted steps; each `invoke` consumes one. Records what it receives so tests can
assert on it. Raises AssertionError when the script runs out (the graph made more LLM calls than the test expected)."""
from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from setuhaul.llm.base import LLMResult, LLMUsage

Args = dict[str, Any] | Callable[[Sequence[BaseMessage]], dict[str, Any]]
_ids = itertools.count(1)


@dataclass
class Step:
    text: str = ""
    calls: list[tuple[str, Args]] = field(default_factory=list)
    expect: Callable[[Sequence[BaseMessage], Sequence[dict]], None] | None = None  # asserts on what the model receives
    usage: LLMUsage = field(default_factory=lambda: LLMUsage(100, 20))
    finish_reason: str | None = None


def say(text: str, **kw) -> Step:
    return Step(text=text, **kw)


def call(name: str, args: Args | None = None, **kw) -> Step:
    return Step(calls=[(name, args or {})], **kw)


def calls(*items: tuple[str, Args], **kw) -> Step:
    return Step(calls=list(items), **kw)


def last_tool_json(messages: Sequence[BaseMessage], tool_name: str | None = None) -> dict[str, Any]:
    """The newest tool message (optionally of a given tool) parsed as JSON, for scripted follow-up arguments."""
    names = {c["id"]: c["name"] for m in messages if isinstance(m, AIMessage) for c in m.tool_calls}
    for m in reversed(list(messages)):
        if isinstance(m, ToolMessage) and (tool_name is None or names.get(m.tool_call_id) == tool_name):
            return json.loads(m.content)
    raise AssertionError(f"no tool result for {tool_name!r} in the conversation")


class ScriptedFakeModel:
    provider = "fake"

    def __init__(self, steps: Sequence[Step], model_id: str = "scripted"):
        self.model_id = model_id
        self.steps = list(steps)
        self.received: list[tuple[list[BaseMessage], list[dict]]] = []

    @property
    def calls_made(self) -> int:
        return len(self.received)

    @property
    def remaining(self) -> int:
        return len(self.steps) - len(self.received)

    def invoke(self, messages: Sequence[BaseMessage], tools: Sequence[dict[str, Any]]) -> LLMResult:
        self.received.append((list(messages), list(tools)))
        if len(self.received) > len(self.steps):
            raise AssertionError("ScriptedFakeModel: the graph called the LLM more often than scripted")
        step = self.steps[len(self.received) - 1]
        if step.expect:
            step.expect(messages, tools)
        tool_calls = [{"name": n, "args": a(messages) if callable(a) else a, "id": f"call_{next(_ids)}",
                       "type": "tool_call"} for n, a in step.calls]
        return LLMResult(message=AIMessage(content=step.text, tool_calls=tool_calls), usage=step.usage,
                         provider=self.provider, model=self.model_id,
                         finish_reason=step.finish_reason or ("tool_calls" if tool_calls else "stop"))
