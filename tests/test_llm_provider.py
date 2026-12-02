"""Formal LLM and embedding provider contracts (no database, no network)."""

from __future__ import annotations

import pytest
from central_brain.embeddings.providers import (
    EmbeddingProvider,
    FakeEmbeddingProvider,
    FastEmbedProvider,
    OllamaEmbeddingProvider,
)
from central_brain.llm import UnconfiguredLlmProvider, get_llm_provider
from central_brain.models import ValidationError


def test_unconfigured_llm_provider_does_not_require_ollama(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    provider = get_llm_provider()
    assert isinstance(provider, UnconfiguredLlmProvider)
    assert provider.is_configured() is False
    with pytest.raises(ValidationError, match="MEMORY_LLM_API_KEY not configured"):
        provider.complete_json([{"role": "user", "content": "hello"}])


def test_configured_llm_provider_reports_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMORY_LLM_API_KEY", "test-key")
    provider = get_llm_provider()
    assert provider.is_configured() is True


def test_embedding_provider_contract_is_exported() -> None:
    assert issubclass(FakeEmbeddingProvider, object)
    fake = FakeEmbeddingProvider(dimension=8)
    vectors = fake.embed_documents(["alpha", "beta"])
    assert len(vectors) == 2
    assert len(vectors[0]) == 8
    for cls in (FakeEmbeddingProvider, FastEmbedProvider, OllamaEmbeddingProvider):
        assert hasattr(cls, "embed_documents")
    assert hasattr(EmbeddingProvider, "embed_documents")
