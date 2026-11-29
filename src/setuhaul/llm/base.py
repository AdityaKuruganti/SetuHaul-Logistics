"""The one LLM interface the graph depends on. Provider code lives in the sibling modules."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence

from langchain_core.messages import AIMessage, BaseMessage


class LLMError(Exception):
    """The provider failed after its retries. The message never contains keys, headers or prompt text."""

    def __init__(self, code: str, retries: int = 0):
        super().__init__(code)
        self.code = code
        self.retries = retries


@dataclass(frozen=True)
class LLMUsage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class LLMResult:
    message: AIMessage  # content + tool_calls ([{"name", "args", "id", "type": "tool_call"}])
    usage: LLMUsage = field(default_factory=LLMUsage)
    provider: str = ""
    model: str = ""
    finish_reason: str = "stop"
    retries: int = 0
    latency_ms: float = 0.0
    guardrail_intervened: bool = False  # a Bedrock guardrail blocked or changed the exchange


class ChatModel(Protocol):
    provider: str
    model_id: str

    def invoke(self, messages: Sequence[BaseMessage], tools: Sequence[dict[str, Any]]) -> LLMResult:
        """`tools` are provider-neutral {name, description, parameters (JSON schema)} definitions."""
        ...


def safe_token(value: str | None, default: str = "unknown") -> str:
    """Provider / model ids go into usage_events and spans: keep them to the allowed token alphabet."""
    cleaned = re.sub(r"[^A-Za-z0-9_.:/-]", "_", value or "")[:64]
    return cleaned or default
