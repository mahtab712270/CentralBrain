"""Phase 4 hybrid extractor tests (rules + mocked LLM)."""

from __future__ import annotations

import pytest
from central_brain.intelligence.extractor import MemoryExtractor
from central_brain.intelligence.ingest_policy import clear_policy_caches
from central_brain.intelligence.llm_judge import FakeLlmExtractor


@pytest.fixture(autouse=True)
def _reset_policy(monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_USE_LLM", "false")
    clear_policy_caches()
    yield
    clear_policy_caches()


def test_extract_architecture_decision():
    text = "We decided to use PostgreSQL 16 for this project."
    cands, rejected, meta = MemoryExtractor().extract(text, "Acme")
    assert meta["rules_used"] or meta["engine"] in ("rules", "llm_fallback_rules")
    assert any("PostgreSQL" in c.content or "postgresql" in c.content.lower() for c in cands)
    assert all(c.importance >= 3 for c in cands)


def test_extract_api_contract():
    text = "The API requires project_id on every orders request."
    cands, _, _ = MemoryExtractor().extract(text, "Acme")
    assert cands
    assert any(c.category == "api" or "project_id" in c.content for c in cands)


def test_extract_business_rule():
    text = "The business rule is PSRs can only access outlets assigned to their route."
    cands, _, _ = MemoryExtractor().extract(text, "Acme")
    assert cands


def test_extract_confirmed_workaround():
    text = (
        "We confirmed connection pool exhaustion caused the PostgreSQL failures. "
        "Increasing the pool to 20 resolved it."
    )
    cands, _, _ = MemoryExtractor().extract(text, "centralbrain")
    assert cands


def test_reject_casual_and_speculation():
    for text in (
        "Okay.",
        "Thanks.",
        "Maybe SQLite would be easier.",
        "I think this is the issue.",
        "Let's try changing the timeout.",
        "Still getting the error.",
    ):
        cands, rejected, _ = MemoryExtractor().extract(text, "Acme")
        assert cands == [], f"should reject: {text!r}"


def test_reject_stack_trace():
    text = "Traceback (most recent call last):\n  File foo.py line 1"
    cands, _, _ = MemoryExtractor().extract(text, "Acme")
    assert cands == []


def test_reject_secret_conversation():
    text = "We decided password=SuperSecret123 for the DB."
    cands, rejected, meta = MemoryExtractor().extract(text, "Acme")
    assert cands == []
    assert meta.get("secret_blocked") or any("secret" in r.get("reason", "") for r in rejected)


def test_llm_extract_mocked(monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_USE_LLM", "true")
    fake = FakeLlmExtractor(
        [
            {
                "content": "The project uses local BGE embeddings for semantic retrieval.",
                "category": "architecture",
                "importance": 4,
                "confidence": 0.9,
                "reason": "tech decision",
            }
        ]
    )
    cands, _, meta = MemoryExtractor(llm=fake).extract(
        "We are using local BGE embeddings.", "centralbrain"
    )
    assert meta["llm_extracted"] is True
    assert meta["engine"] == "llm"
    assert len(cands) == 1
    assert "BGE" in cands[0].content or "embeddings" in cands[0].content.lower()
    assert fake.calls


def test_llm_failure_falls_back_to_rules(monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_USE_LLM", "true")
    fake = FakeLlmExtractor(fail=True)
    cands, _, meta = MemoryExtractor(llm=fake).extract(
        "We decided to use PostgreSQL 16 for this project.",
        "Acme",
    )
    assert meta.get("llm_error") or meta["engine"] == "llm_fallback_rules"
    assert cands  # rules salvage


def test_llm_secret_in_output_dropped(monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_USE_LLM", "true")
    fake = FakeLlmExtractor(
        [
            {
                "content": "Deploy uses api_key=sk-ABC1234567890xyz",
                "category": "api",
                "importance": 5,
                "confidence": 0.9,
                "reason": "bad",
            }
        ]
    )
    cands, rejected, meta = MemoryExtractor(llm=fake).extract(
        "Some conversation about keys.", "Acme"
    )
    assert cands == []
    assert rejected
