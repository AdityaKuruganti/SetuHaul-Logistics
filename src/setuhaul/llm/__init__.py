"""Provider-agnostic LLM adapter: the graph depends on `ChatModel` only."""
from setuhaul.llm.base import ChatModel, LLMError, LLMResult, LLMUsage
from setuhaul.llm.factory import build_model, llm_configured
from setuhaul.llm.fake import ScriptedFakeModel, Step, call, calls, last_tool_json, say

__all__ = ["ChatModel", "LLMError", "LLMResult", "LLMUsage", "ScriptedFakeModel", "Step", "build_model", "call",
           "calls", "last_tool_json", "llm_configured", "say"]
