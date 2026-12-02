"""Tests for robust LLM JSON extraction (Qwen CoT / think markup)."""

from __future__ import annotations

import pytest
from central_brain.intelligence.llm_judge import _extract_json_value
from central_brain.models import ValidationError


def test_extract_plain_json_object():
    out = _extract_json_value(
        '{"answer":"ok","supporting_memory_ids":[1],"confidence":0.5,'
        '"grounded":true,"unsupported_claims":[]}'
    )
    assert out["answer"] == "ok"
    assert out["supporting_memory_ids"] == [1]


def test_extract_after_think_close_and_cot():
    text = (
        "Okay, let's tackle this. The format is {\"answer\": ...} as shown.\n"
        "</think>\n\n"
        '{"answer":"from memories","supporting_memory_ids":[42],'
        '"confidence":0.7,"grounded":true,"unsupported_claims":[]}'
    )
    out = _extract_json_value(text)
    assert out["answer"] == "from memories"
    assert out["supporting_memory_ids"] == [42]


def test_extract_strips_think_block():
    text = (
        "<think>\nI will emit {\"answer\": \"draft\"} later.\n</think>\n"
        '{"answer":"final","supporting_memory_ids":[],'
        '"confidence":0.9,"grounded":false,"unsupported_claims":["x"]}'
    )
    out = _extract_json_value(text)
    assert out["answer"] == "final"
    assert out["grounded"] is False


def test_extract_fenced_json():
    text = (
        "Here is the result:\n```json\n"
        '{"answer":"fenced","supporting_memory_ids":[3],'
        '"confidence":0.5,"grounded":true,"unsupported_claims":[]}\n'
        "```\n"
    )
    out = _extract_json_value(text)
    assert out["answer"] == "fenced"
    assert out["supporting_memory_ids"] == [3]


def test_extract_prefers_last_balanced_object_over_early_brace():
    text = (
        'Example shape {"answer": ...} is incomplete.\n'
        '{"answer":"real","supporting_memory_ids":[9],'
        '"confidence":0.8,"grounded":true,"unsupported_claims":[]}'
    )
    out = _extract_json_value(text)
    assert out["answer"] == "real"
    assert out["supporting_memory_ids"] == [9]


def test_extract_empty_raises_validation_error():
    with pytest.raises(ValidationError, match="empty"):
        _extract_json_value("   ")


def test_extract_non_json_raises_validation_error():
    with pytest.raises(ValidationError, match="not valid JSON"):
        _extract_json_value("no braces here at all")
