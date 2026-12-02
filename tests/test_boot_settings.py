"""Fail-fast boot settings and optional-LLM startup (no database required)."""

from __future__ import annotations

import pytest
from central_brain.settings import SettingsError, load_and_validate_boot_settings, load_settings
from pydantic import ValidationError


def _clear_boot_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CENTRALBRAIN_DATABASE_URL",
        "CENTRALBRAIN_PORT",
        "MEMORY_EMBEDDING_PROVIDER",
        "MEMORY_EMBEDDING_MODEL",
        "MEMORY_EMBEDDING_DIMENSION",
        "MEMORY_LLM_API_KEY",
        "MEMORY_LLM_BASE_URL",
        "MEMORY_LLM_TIMEOUT_SEC",
        "MEMORY_LLM_REASON_TIMEOUT_SEC",
        "MEMORY_LLM_CONNECT_TIMEOUT_SEC",
    ):
        monkeypatch.delenv(name, raising=False)


def test_boot_fails_fast_when_database_url_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_boot_env(monkeypatch)
    with pytest.raises(SettingsError, match="DATABASE_URL is required"):
        load_and_validate_boot_settings()


def test_boot_fails_fast_on_invalid_embedding_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_boot_env(monkeypatch)
    monkeypatch.setenv("CENTRALBRAIN_DATABASE_URL", "postgresql://u:p@localhost:55432/db")
    monkeypatch.setenv("MEMORY_EMBEDDING_PROVIDER", "openai")
    with pytest.raises(SettingsError, match="MEMORY_EMBEDDING_PROVIDER"):
        load_and_validate_boot_settings()
    with pytest.raises(ValidationError, match="MEMORY_EMBEDDING_PROVIDER"):
        load_settings()


def test_boot_fails_fast_on_invalid_embedding_dimension(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_boot_env(monkeypatch)
    monkeypatch.setenv("CENTRALBRAIN_DATABASE_URL", "postgresql://u:p@localhost:55432/db")
    monkeypatch.setenv("MEMORY_EMBEDDING_DIMENSION", "not-a-number")
    with pytest.raises(SettingsError):
        load_and_validate_boot_settings()


def test_boot_fails_fast_on_invalid_llm_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_boot_env(monkeypatch)
    monkeypatch.setenv("CENTRALBRAIN_DATABASE_URL", "postgresql://u:p@localhost:55432/db")
    monkeypatch.setenv("MEMORY_LLM_TIMEOUT_SEC", "0")
    with pytest.raises(SettingsError, match="timeout"):
        load_and_validate_boot_settings()


def test_boot_fails_fast_on_invalid_llm_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_boot_env(monkeypatch)
    monkeypatch.setenv("CENTRALBRAIN_DATABASE_URL", "postgresql://u:p@localhost:55432/db")
    monkeypatch.setenv("MEMORY_LLM_CONNECT_TIMEOUT_SEC", "0")
    with pytest.raises(SettingsError, match="timeout"):
        load_and_validate_boot_settings()


def test_boot_succeeds_without_llm_or_ollama(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unset LLM key is valid. Reachability of Ollama is not checked at boot."""
    _clear_boot_env(monkeypatch)
    monkeypatch.setenv("CENTRALBRAIN_DATABASE_URL", "postgresql://u:p@localhost:55432/db")
    monkeypatch.setenv("MEMORY_LLM_BASE_URL", "http://127.0.0.1:1/v1")
    settings = load_and_validate_boot_settings()
    assert settings.embedding_provider == "fastembed"
    assert settings.llm_configured is False
    assert settings.require_database_url().startswith("postgresql://")


def test_create_app_boots_without_ollama(monkeypatch: pytest.MonkeyPatch) -> None:
    """create_app with an injected database must not require a reachable LLM."""
    from unittest.mock import MagicMock

    from central_brain.db.database import Database
    from central_brain.server import create_app

    _clear_boot_env(monkeypatch)
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    db = MagicMock(spec=Database)
    app = create_app(db=db)
    routes = {getattr(r, "path", None) for r in app.routes}
    assert "/mcp" in routes
    assert "/login" in routes or any((path or "").endswith("/login") or path == "/" for path in routes)
