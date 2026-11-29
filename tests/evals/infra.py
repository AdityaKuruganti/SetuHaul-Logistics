"""Tell an infrastructure problem (rate limit, quota, timeout, outage) from a model that failed a scenario."""
from __future__ import annotations

from setuhaul.llm.base import LLMError

# HTTP statuses that mean "the provider or the key is the problem", never the model's behaviour.
INFRA_HTTP = {401, 402, 403, 408, 425, 429, 500, 502, 503, 504}
INFRA_CODES = {"LLM_TIMEOUT", "LLM_NETWORK"}


def is_infra_code(code: str) -> bool:
    if code in INFRA_CODES:
        return True
    if code.startswith("LLM_HTTP_"):
        try:
            return int(code.rsplit("_", 1)[1]) in INFRA_HTTP
        except ValueError:
            return False
    return False


class InfraProbe:
    """Wraps a chat model and remembers the first infra error code the graph's LLM-outage path swallowed."""

    def __init__(self, model):
        self._model = model
        self.provider, self.model_id = model.provider, model.model_id
        self.infra_code: str | None = None

    def invoke(self, messages, tools):
        try:
            return self._model.invoke(messages, tools)
        except LLMError as exc:
            if self.infra_code is None and is_infra_code(exc.code):
                self.infra_code = exc.code
            raise
