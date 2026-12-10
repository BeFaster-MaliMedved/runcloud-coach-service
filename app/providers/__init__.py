"""Coach LLM provider selection (COACH_LLM_PROVIDER)."""

from __future__ import annotations

import httpx

from app.core.config import Settings
from app.providers.base import CoachProvider
from app.providers.mock import MockCoachProvider
from app.providers.openai_compatible import OpenAICompatibleProvider


def build_provider(settings: Settings, http: httpx.Client) -> CoachProvider:
    if settings.coach_llm_provider == "openai_compatible":
        assert settings.coach_llm_api_key is not None  # enforced by Settings
        return OpenAICompatibleProvider(
            base_url=settings.coach_llm_base_url,
            api_key=settings.coach_llm_api_key.get_secret_value(),
            model=settings.coach_llm_model,
            http=http,
            timeout_seconds=settings.coach_llm_timeout_seconds,
            max_output_tokens=settings.coach_llm_max_output_tokens,
            temperature=settings.coach_llm_temperature,
            reasoning_effort=settings.coach_llm_reasoning_effort,
            strict=settings.coach_llm_strict_schema,
        )
    return MockCoachProvider()
