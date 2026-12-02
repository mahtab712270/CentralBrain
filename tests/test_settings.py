"""Unit tests for central_brain.settings (no database required)."""

from __future__ import annotations

from pathlib import Path

import pytest
from central_brain.settings import load_settings
from pydantic import ValidationError


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    prefixes = (
        "CENTRALBRAIN_",
    )
    names = (
        "HOST",
        "PORT",
        "DATABASE_URL",
        "ADMIN_USER",
        "ADMIN_TOKEN",
        "ADMIN_TOKEN_PATH",
        "COOKIE_SECURE",
        "REDIS_URL",
    )
    for prefix in prefixes:
        for name in names:
            monkeypatch.delenv(prefix + name, raising=False)
    for name in (
        "MEMORY_EMBEDDING_PROVIDER",
        "MEMORY_EMBEDDING_MODEL",
        "MEMORY_EMBEDDING_DIMENSION",
        "MEMORY_EMBEDDING_VERSION",
        "MEMORY_LLM_BASE_URL",
        "MEMORY_LLM_API_KEY",
        "MEMORY_LLM_MODEL",
        "MEMORY_LLM_TIMEOUT_SEC",
        "MEMORY_LLM_REASON_TIMEOUT_SEC",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = load_settings()
    assert settings.host == "127.0.0.1"
    assert settings.port == 8765
    assert settings.database_url == ""
    assert settings.admin_user == "admin"
    assert settings.admin_token == ""
    assert settings.cookie_secure_enabled is False
    assert settings.redis_url == ""
    assert settings.embedding_provider == "fastembed"
    assert settings.embedding_model == "nomic-ai/nomic-embed-text-v1.5"
    assert settings.embedding_dimension == 768
    assert settings.llm_configured is False
    assert settings.resolved_admin_token_path() == Path.home() / ".centralbrain" / "admin.token"
    with pytest.raises(ValueError, match="DATABASE_URL is required"):
        settings.require_database_url()


def test_centralbrain_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CENTRALBRAIN_HOST", "0.0.0.0")
    monkeypatch.setenv("CENTRALBRAIN_PORT", "9000")
    monkeypatch.setenv("CENTRALBRAIN_DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    monkeypatch.setenv("CENTRALBRAIN_COOKIE_SECURE", "true")
    settings = load_settings()
    assert settings.host == "0.0.0.0"
    assert settings.port == 9000
    assert settings.require_database_url().startswith("postgresql://")
    assert settings.cookie_secure_enabled is True


def test_empty_host_and_admin_user_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CENTRALBRAIN_HOST", "  ")
    monkeypatch.setenv("CENTRALBRAIN_ADMIN_USER", "  ")
    settings = load_settings()
    assert settings.host == "127.0.0.1"
    assert settings.admin_user == "admin"


def test_invalid_port_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CENTRALBRAIN_PORT", "not-a-port")
    with pytest.raises(ValidationError):
        load_settings()


def test_admin_token_path_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "admin.token"
    monkeypatch.setenv("CENTRALBRAIN_ADMIN_TOKEN_PATH", str(path))
    settings = load_settings()
    assert settings.resolved_admin_token_path() == path


def test_redis_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CENTRALBRAIN_REDIS_URL", "redis://:new@redis:6379/1")
    settings = load_settings()
    assert settings.redis_url == "redis://:new@redis:6379/1"
