"""LLM provider selection (LLM_PROVIDER)."""

from __future__ import annotations

import httpx

from app.core.config import Settings
from app.providers.base import LLMProvider
from app.providers.mock import MockProvider
from app.providers.openai_compatible import OpenAICompatibleProvider


def build_provider(settings: Settings, http: httpx.Client) -> LLMProvider:
    if settings.llm_provider == "openai_compatible":
        assert settings.llm_api_key is not None  # enforced by Settings
        return OpenAICompatibleProvider(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key.get_secret_value(),
            model=settings.llm_model,
            http=http,
            timeout_seconds=settings.llm_timeout_seconds,
            max_output_tokens=settings.llm_max_output_tokens,
            temperature=settings.llm_temperature,
            reasoning_effort=settings.llm_reasoning_effort,
            strict=settings.llm_strict_schema,
        )
    return MockProvider()
