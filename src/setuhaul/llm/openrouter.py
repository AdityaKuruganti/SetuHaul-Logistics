"""OpenRouter: OpenAI-compatible chat completions over httpx. Model id, base URL, timeouts and retries come from
Settings; the key comes from OPENROUTER_API_KEY and is never logged or put in an error."""
from __future__ import annotations

import json
import time
from typing import Any, Sequence

import httpx
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from setuhaul.config import Settings
from setuhaul.llm.base import LLMError, LLMResult, LLMUsage

RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


def to_openai_messages(messages: Sequence[BaseMessage]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        if isinstance(m, SystemMessage):
            out.append({"role": "system", "content": str(m.content)})
        elif isinstance(m, HumanMessage):
            out.append({"role": "user", "content": str(m.content)})
        elif isinstance(m, ToolMessage):
            out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": str(m.content)})
        elif isinstance(m, AIMessage):
            msg: dict[str, Any] = {"role": "assistant", "content": str(m.content) or None}
            if m.tool_calls:
                msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                      "function": {"name": c["name"], "arguments": json.dumps(c["args"])}}
                                     for c in m.tool_calls]
            out.append(msg)
    return out


def to_openai_tools(tools: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                              "parameters": t["parameters"]}} for t in tools]


class OpenRouterModel:
    provider = "openrouter"

    def __init__(self, settings: Settings, *, model_id: str | None = None, api_key: str | None = None,
                 transport: httpx.BaseTransport | None = None, sleep=time.sleep):
        self.model_id = model_id or settings.llm_model_id or ""
        if not self.model_id:
            raise ValueError("no model id: set LLM_MODEL_ID")
        key = api_key or (settings.openrouter_api_key.get_secret_value() if settings.openrouter_api_key else None)
        if not key:
            raise ValueError("no OpenRouter key: set OPENROUTER_API_KEY")
        self._key = key
        self.s = settings
        self._sleep = sleep
        self._client = httpx.Client(base_url=settings.openrouter_base_url.rstrip("/"), transport=transport,
                                    timeout=settings.llm_timeout_s)

    def invoke(self, messages: Sequence[BaseMessage], tools: Sequence[dict[str, Any]]) -> LLMResult:
        body: dict[str, Any] = {"model": self.model_id, "messages": to_openai_messages(messages),
                                "max_tokens": self.s.llm_max_output_tokens, "temperature": self.s.llm_temperature}
        if tools:
            body["tools"] = to_openai_tools(tools)
        started = time.perf_counter()
        retries = 0
        while True:
            try:
                resp = self._client.post("/chat/completions", json=body,
                                         headers={"Authorization": f"Bearer {self._key}"})
            except httpx.TransportError as exc:
                code = "LLM_TIMEOUT" if isinstance(exc, httpx.TimeoutException) else "LLM_NETWORK"
            else:
                if resp.status_code == 200:
                    return self._parse(resp.json(), retries, (time.perf_counter() - started) * 1000)
                code = f"LLM_HTTP_{resp.status_code}"
                if resp.status_code not in RETRY_STATUS:
                    raise LLMError(code, retries)
            if retries >= self.s.llm_max_retries:
                raise LLMError(code, retries)
            retries += 1
            self._sleep(self.s.llm_retry_backoff_s * (2 ** (retries - 1)))

    def _parse(self, data: dict[str, Any], retries: int, latency_ms: float) -> LLMResult:
        try:
            choice = data["choices"][0]
            msg = choice["message"]
            calls = []
            for c in msg.get("tool_calls") or []:
                raw = c["function"].get("arguments") or "{}"
                try:
                    args = json.loads(raw) if isinstance(raw, str) else dict(raw)
                    if not isinstance(args, dict):
                        raise ValueError
                except ValueError:
                    args = {"__invalid_json__": True}  # tool_guard turns this into a schema block
                calls.append({"name": c["function"]["name"], "args": args, "id": c["id"], "type": "tool_call"})
            usage = data.get("usage") or {}
            return LLMResult(
                message=AIMessage(content=msg.get("content") or "", tool_calls=calls),
                usage=LLMUsage(int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)),
                provider=self.provider, model=self.model_id, finish_reason=str(choice.get("finish_reason") or "stop"),
                retries=retries, latency_ms=latency_ms)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMError("LLM_BAD_RESPONSE", retries) from exc
