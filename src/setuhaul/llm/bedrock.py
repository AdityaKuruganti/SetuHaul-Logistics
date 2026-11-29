"""Amazon Bedrock Converse API (boto3): tool use, token usage from the response. Region and model id come from
Settings; credentials from the standard AWS chain (never in code). An optional Bedrock guardrail is attached and its
intervention is reported on the result."""
from __future__ import annotations

import time
from typing import Any, Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from setuhaul.config import Settings
from setuhaul.llm.base import LLMError, LLMResult, LLMUsage

RETRY_CODES = {"ThrottlingException", "ModelTimeoutException", "ServiceUnavailableException",
               "InternalServerException", "ModelNotReadyException"}


def to_converse(messages: Sequence[BaseMessage]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """-> (system blocks, messages). Tool results ride in a user message; consecutive ones are merged. A SystemMessage
    after the first turn (a guard note) is sent as user text."""
    system: list[dict[str, Any]] = []
    out: list[dict[str, Any]] = []

    def add(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})

    for m in messages:
        text = str(m.content)
        if isinstance(m, SystemMessage) and not out:
            system.append({"text": text})
        elif isinstance(m, (HumanMessage, SystemMessage)):
            add("user", [{"text": text}] if text else [])
        elif isinstance(m, ToolMessage):
            add("user", [{"toolResult": {"toolUseId": m.tool_call_id, "content": [{"text": text or "{}"}]}}])
        elif isinstance(m, AIMessage):
            blocks: list[dict[str, Any]] = [{"text": text}] if text else []
            blocks += [{"toolUse": {"toolUseId": c["id"], "name": c["name"], "input": c["args"]}} for c in m.tool_calls]
            add("assistant", blocks)
    return system, out


def _intervention(node: Any) -> bool:
    """Best effort over the guardrail trace (shape varies by policy): any finding with action BLOCKED / ANONYMIZED."""
    if isinstance(node, dict):
        if node.get("action") in ("BLOCKED", "ANONYMIZED"):
            return True
        return any(_intervention(v) for v in node.values())
    if isinstance(node, list):
        return any(_intervention(v) for v in node)
    return False


class BedrockModel:
    provider = "bedrock"

    def __init__(self, settings: Settings, *, model_id: str | None = None, client: Any = None, sleep=time.sleep):
        self.model_id = model_id or settings.llm_model_id or ""
        if not self.model_id:
            raise ValueError("no model id: set LLM_MODEL_ID")
        self.s = settings
        self._sleep = sleep
        if client is None:
            import boto3
            from botocore.config import Config
            client = boto3.client("bedrock-runtime", region_name=settings.bedrock_region,
                                  config=Config(read_timeout=settings.llm_timeout_s, retries={"max_attempts": 1}))
        self._client = client

    def invoke(self, messages: Sequence[BaseMessage], tools: Sequence[dict[str, Any]]) -> LLMResult:
        system, msgs = to_converse(messages)
        kwargs: dict[str, Any] = {
            "modelId": self.model_id, "messages": msgs,
            "inferenceConfig": {"maxTokens": self.s.llm_max_output_tokens, "temperature": self.s.llm_temperature}}
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["toolConfig"] = {"tools": [{"toolSpec": {"name": t["name"], "description": t["description"],
                                                            "inputSchema": {"json": t["parameters"]}}} for t in tools]}
        if self.s.bedrock_guardrail_id:
            kwargs["guardrailConfig"] = {"guardrailIdentifier": self.s.bedrock_guardrail_id,
                                         "guardrailVersion": self.s.bedrock_guardrail_version, "trace": "enabled"}
        started = time.perf_counter()
        retries = 0
        while True:
            try:
                data = self._client.converse(**kwargs)
            except Exception as exc:  # botocore ClientError and friends: keep only the error code
                response = getattr(exc, "response", None)
                code = (response or {}).get("Error", {}).get("Code") if isinstance(response, dict) else None
                timeout = type(exc).__name__ in ("ReadTimeoutError", "ConnectTimeoutError")
                if code not in RETRY_CODES and not timeout:
                    raise LLMError(f"LLM_BEDROCK_{code or 'ERROR'}", retries) from None
                if retries >= self.s.llm_max_retries:
                    raise LLMError(f"LLM_BEDROCK_{code or 'TIMEOUT'}", retries) from None
                retries += 1
                self._sleep(self.s.llm_retry_backoff_s * (2 ** (retries - 1)))
            else:
                return self._parse(data, retries, (time.perf_counter() - started) * 1000)

    def _parse(self, data: dict[str, Any], retries: int, latency_ms: float) -> LLMResult:
        try:
            blocks = data["output"]["message"]["content"]
            text = "".join(b["text"] for b in blocks if "text" in b)
            calls = [{"name": b["toolUse"]["name"], "args": b["toolUse"].get("input") or {},
                      "id": b["toolUse"]["toolUseId"], "type": "tool_call"} for b in blocks if "toolUse" in b]
            usage = data.get("usage") or {}
            stop = str(data.get("stopReason") or "end_turn")
            intervened = stop == "guardrail_intervened" or _intervention((data.get("trace") or {}).get("guardrail"))
            return LLMResult(
                message=AIMessage(content=text, tool_calls=calls),
                usage=LLMUsage(int(usage.get("inputTokens") or 0), int(usage.get("outputTokens") or 0)),
                provider=self.provider, model=self.model_id, finish_reason=stop, retries=retries,
                latency_ms=latency_ms, guardrail_intervened=intervened)
        except (KeyError, TypeError, ValueError) as exc:
            raise LLMError("LLM_BAD_RESPONSE", retries) from exc
