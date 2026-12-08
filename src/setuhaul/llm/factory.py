"""Build the configured ChatModel. Nothing here knows a model id or a key: both come from Settings / the environment."""
from __future__ import annotations

from setuhaul.config import Settings
from setuhaul.llm.base import ChatModel


def build_model(settings: Settings, *, model_id: str | None = None) -> ChatModel:
    provider = settings.llm_provider
    if provider == "openrouter":
        from setuhaul.llm.openrouter import OpenRouterModel
        return OpenRouterModel(settings, model_id=model_id)
    if provider == "bedrock":
        from setuhaul.llm.bedrock import BedrockModel
        return BedrockModel(settings, model_id=model_id)
    if provider == "loadfake":  # load tests only: needs its own env switch and is refused in production
        import os
        from setuhaul.llm.loadfake import ENABLE_ENV, LoadFakeModel
        if os.environ.get(ENABLE_ENV) != "1" or settings.app_env == "production":
            raise ValueError("llm_provider 'loadfake' is disabled: it needs " + ENABLE_ENV + "=1 and a non-production APP_ENV")
        return LoadFakeModel()
    raise ValueError(f"llm_provider {provider!r} has no real model; use ScriptedFakeModel in tests")


def llm_configured(settings: Settings) -> bool:
    """True when a real model could be built (used to skip the real-model evals)."""
    if settings.llm_provider == "openrouter":
        return bool(settings.openrouter_api_key and settings.openrouter_api_key.get_secret_value())
    return settings.llm_provider == "bedrock"
