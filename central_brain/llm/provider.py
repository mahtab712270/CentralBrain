"""Formal LLM provider interface (OpenAI-compatible chat completions).

Existing judge/extract/reasoner helpers keep working. This module is the
stable contract for later callers. An unset API key yields an unconfigured
provider; constructing it does not contact Ollama or any network.
"""

from __future__ import annotations

from typing import Any, Protocol

from central_brain.intelligence.llm_judge import (
    llm_api_configured,
    llm_api_key,
    llm_base_url,
    llm_model,
    llm_timeout_sec,
    post_chat_completion,
)
from central_brain.models import ValidationError


class LlmProvider(Protocol):
    """Optional chat-completion backend."""

    def is_configured(self) -> bool: ...

    def complete_json(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        timeout: float | None = None,
    ) -> Any: ...


class OpenAICompatProvider:
    """OpenAI-compatible `/chat/completions` client (Ollama or similar)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else llm_api_key()
        self.base_url = (base_url if base_url is not None else llm_base_url()).rstrip("/")
        self.model = model or llm_model()

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def complete_json(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        timeout: float | None = None,
    ) -> Any:
        if not self.is_configured():
            raise ValidationError("MEMORY_LLM_API_KEY not configured")
        return post_chat_completion(
            messages=messages,
            model=model or self.model,
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=timeout if timeout is not None else llm_timeout_sec(),
        )


class UnconfiguredLlmProvider:
    """Stand-in used when no LLM API key is set. Does not open a network connection."""

    def is_configured(self) -> bool:
        return False

    def complete_json(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        timeout: float | None = None,
    ) -> Any:
        raise ValidationError("MEMORY_LLM_API_KEY not configured")


def get_llm_provider() -> LlmProvider:
    """Return a configured OpenAI-compatible provider, or an unconfigured stand-in."""
    if llm_api_configured():
        return OpenAICompatProvider()
    return UnconfiguredLlmProvider()
