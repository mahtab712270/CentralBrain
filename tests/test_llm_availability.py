"""Search must not stall when the LLM is unconfigured or unreachable."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import httpx
import pytest
from central_brain.intelligence.context_pack import rewrite_query
from central_brain.intelligence.enrich import maybe_run_reason
from central_brain.intelligence.llm_judge import post_chat_completion
from central_brain.llm.availability import (
    availability_snapshot,
    llm_http_timeout,
    llm_is_available,
    mark_llm_unreachable,
    reset_llm_availability,
)


@pytest.fixture(autouse=True)
def _reset_availability(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    monkeypatch.delenv("MEMORY_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("MEMORY_LLM_CONNECT_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("MEMORY_AI_QUERY_REWRITE", raising=False)
    reset_llm_availability()
    yield
    reset_llm_availability()


def test_rewrite_skipped_when_llm_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMORY_AI_QUERY_REWRITE", "true")
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    calls = {"n": 0}

    def _boom(*_a, **_k):
        calls["n"] += 1
        raise AssertionError("LLM must not be contacted when unconfigured")

    monkeypatch.setattr(
        "central_brain.intelligence.context_pack.post_chat_completion",
        _boom,
    )
    out = rewrite_query("why postgres?")
    assert out["llm_rewritten"] is False
    assert out["query"] == "why postgres?"
    assert calls["n"] == 0


def test_rewrite_skipped_when_llm_unreachable_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMORY_AI_QUERY_REWRITE", "true")
    monkeypatch.setenv("MEMORY_LLM_API_KEY", "ollama")
    monkeypatch.setenv("MEMORY_LLM_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MEMORY_LLM_CONNECT_TIMEOUT_SEC", "0.2")
    monkeypatch.setenv("MEMORY_LLM_TIMEOUT_SEC", "60")

    t0 = time.perf_counter()
    out = rewrite_query("Acme search")
    elapsed = time.perf_counter() - t0

    assert out["llm_rewritten"] is False
    assert out["query"] == "Acme search"
    assert out["reason"] == "llm_unavailable"
    assert elapsed < 3.0
    snap = availability_snapshot()
    assert snap["state"] == "down"


def test_rewrite_uses_backoff_after_failed_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMORY_AI_QUERY_REWRITE", "true")
    monkeypatch.setenv("MEMORY_LLM_API_KEY", "ollama")
    monkeypatch.setenv("MEMORY_LLM_BASE_URL", "http://127.0.0.1:1/v1")
    probes = {"n": 0}

    def _fail() -> bool:
        probes["n"] += 1
        return False

    monkeypatch.setattr("central_brain.llm.availability._probe", _fail)
    first = rewrite_query("one")
    second = rewrite_query("two")
    assert first["reason"] == "llm_unavailable"
    assert second["reason"] == "llm_unavailable"
    assert probes["n"] == 1


def test_injected_rewriter_still_used_when_llm_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMORY_AI_QUERY_REWRITE", "true")
    monkeypatch.setenv("MEMORY_LLM_API_KEY", "ollama")
    mark_llm_unreachable("test")

    class _Fake:
        def rewrite(self, question: str) -> dict:
            return {
                "query": "expanded " + question,
                "intent": "factual",
                "categories": [],
                "reason": "expanded",
                "llm_rewritten": True,
            }

    out = rewrite_query("auth?", rewriter=_Fake())
    assert out["llm_rewritten"] is True
    assert "expanded" in out["query"]


def test_http_timeout_uses_short_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMORY_LLM_TIMEOUT_SEC", "60")
    monkeypatch.setenv("MEMORY_LLM_CONNECT_TIMEOUT_SEC", "2")
    timeout = llm_http_timeout(60)
    assert isinstance(timeout, httpx.Timeout)
    assert timeout.connect == 2.0
    assert timeout.read == 60.0


def test_post_chat_marks_unreachable_on_connect_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMORY_LLM_API_KEY", "ollama")
    monkeypatch.setenv("MEMORY_LLM_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MEMORY_LLM_CONNECT_TIMEOUT_SEC", "0.2")
    reset_llm_availability()

    class _BoomClient:
        def post(self, *args, **kwargs):
            request = httpx.Request("POST", "http://127.0.0.1:1/v1/chat/completions")
            raise httpx.ConnectError("refused", request=request)

    t0 = time.perf_counter()
    with pytest.raises(httpx.ConnectError):
        post_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            client=_BoomClient(),
            log_usage=False,
        )
    assert time.perf_counter() - t0 < 1.0
    assert availability_snapshot()["state"] == "down"

    # Follow-up rewrite must not contact the network again.
    monkeypatch.setenv("MEMORY_AI_QUERY_REWRITE", "true")
    probes = {"n": 0}
    monkeypatch.setattr(
        "central_brain.llm.availability._probe",
        lambda: probes.__setitem__("n", probes["n"] + 1) or False,
    )
    out = rewrite_query("again")
    assert out["reason"] == "llm_unavailable"
    assert probes["n"] == 0


def test_maybe_run_reason_skips_when_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMORY_LLM_API_KEY", "ollama")
    mark_llm_unreachable("test")
    called = {"n": 0}

    def _boom(**_k):
        called["n"] += 1
        raise AssertionError("run_reason must be skipped")

    monkeypatch.setattr("central_brain.intelligence.reasoner.run_reason", _boom)
    cog, err = maybe_run_reason(MagicMock(), None, "Acme", "why?")
    assert cog is None
    assert err is None
    assert called["n"] == 0


def test_llm_is_available_false_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    assert llm_is_available() is False


def test_warm_embedding_service_invokes_embed(monkeypatch: pytest.MonkeyPatch) -> None:
    from central_brain.embeddings.service import warm_embedding_service

    fake = MagicMock()
    monkeypatch.setattr(
        "central_brain.embeddings.service.get_embedding_service",
        lambda: fake,
    )
    warm_embedding_service()
    fake.embed.assert_called_once_with("warmup")
