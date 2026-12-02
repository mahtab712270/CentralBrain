"""Typed process settings for CentralBrain.

Reads the process environment only (no implicit .env file load), matching
historical boot behaviour. Settings are read from `CENTRALBRAIN_*`
environment variables.

Embedding default is fastembed. LLM settings are optional: the process must
boot when they are unset or Ollama is not running. Invalid values fail fast.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import AliasChoices, Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_TRUTHY = {"1", "true", "yes", "on"}

_DEFAULT_ADMIN_TOKEN_PATH = Path.home() / ".centralbrain" / "admin.token"

EMBEDDING_PROVIDERS = frozenset({"fastembed", "ollama"})
DEFAULT_EMBEDDING_PROVIDER = "fastembed"
DEFAULT_EMBEDDING_MODEL = "nomic-ai/nomic-embed-text-v1.5"
DEFAULT_EMBEDDING_DIMENSION = 768
DEFAULT_EMBEDDING_VERSION = "2"
DEFAULT_LLM_BASE_URL = "http://127.0.0.1:11434/v1"


class SettingsError(ValueError):
    """Invalid process configuration. Raised at boot with a short message."""


class Settings(BaseSettings):
    """Boot and runtime settings. Construction does not require a database URL."""

    model_config = SettingsConfigDict(
        extra="ignore",
        case_sensitive=False,
        env_file=None,
        env_file_encoding="utf-8",
    )

    host: str = Field(
        default="127.0.0.1",
        validation_alias="CENTRALBRAIN_HOST",
    )
    port: int = Field(
        default=8765,
        validation_alias="CENTRALBRAIN_PORT",
    )
    database_url: str = Field(
        default="",
        validation_alias="CENTRALBRAIN_DATABASE_URL",
    )
    admin_user: str = Field(
        default="admin",
        validation_alias="CENTRALBRAIN_ADMIN_USER",
    )
    admin_token: str = Field(
        default="",
        validation_alias="CENTRALBRAIN_ADMIN_TOKEN",
    )
    admin_token_path: Path | None = Field(
        default=None,
        validation_alias="CENTRALBRAIN_ADMIN_TOKEN_PATH",
    )
    cookie_secure: str = Field(
        default="",
        validation_alias="CENTRALBRAIN_COOKIE_SECURE",
    )
    redis_url: str = Field(
        default="",
        validation_alias="CENTRALBRAIN_REDIS_URL",
    )
    embedding_provider: str = Field(
        default=DEFAULT_EMBEDDING_PROVIDER,
        validation_alias=AliasChoices("MEMORY_EMBEDDING_PROVIDER"),
    )
    embedding_model: str = Field(
        default=DEFAULT_EMBEDDING_MODEL,
        validation_alias=AliasChoices("MEMORY_EMBEDDING_MODEL"),
    )
    embedding_dimension: int = Field(
        default=DEFAULT_EMBEDDING_DIMENSION,
        validation_alias=AliasChoices("MEMORY_EMBEDDING_DIMENSION"),
    )
    embedding_version: str = Field(
        default=DEFAULT_EMBEDDING_VERSION,
        validation_alias=AliasChoices("MEMORY_EMBEDDING_VERSION"),
    )
    llm_base_url: str = Field(
        default=DEFAULT_LLM_BASE_URL,
        validation_alias=AliasChoices("MEMORY_LLM_BASE_URL"),
    )
    llm_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("MEMORY_LLM_API_KEY"),
    )
    llm_model: str = Field(
        default="qwen3:14b",
        validation_alias=AliasChoices("MEMORY_LLM_MODEL"),
    )
    llm_timeout_sec: float = Field(
        default=60.0,
        validation_alias=AliasChoices("MEMORY_LLM_TIMEOUT_SEC"),
    )
    llm_reason_timeout_sec: float = Field(
        default=180.0,
        validation_alias=AliasChoices("MEMORY_LLM_REASON_TIMEOUT_SEC"),
    )
    llm_connect_timeout_sec: float = Field(
        default=2.0,
        validation_alias=AliasChoices("MEMORY_LLM_CONNECT_TIMEOUT_SEC"),
    )

    @field_validator("host", mode="before")
    @classmethod
    def _strip_host(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or "127.0.0.1"
        return value

    @field_validator("admin_user", mode="before")
    @classmethod
    def _strip_admin_user(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or "admin"
        return value

    @field_validator(
        "database_url",
        "admin_token",
        "cookie_secure",
        "redis_url",
        "embedding_model",
        "embedding_version",
        "llm_base_url",
        "llm_api_key",
        "llm_model",
        mode="before",
    )
    @classmethod
    def _strip_optional(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("embedding_provider", mode="before")
    @classmethod
    def _normalize_embedding_provider(cls, value: object) -> object:
        if value is None:
            return DEFAULT_EMBEDDING_PROVIDER
        if isinstance(value, str):
            text = value.strip().lower()
            if not text:
                return DEFAULT_EMBEDDING_PROVIDER
            return text
        return value

    @field_validator("embedding_provider")
    @classmethod
    def _check_embedding_provider(cls, value: str) -> str:
        if value not in EMBEDDING_PROVIDERS:
            allowed = ", ".join(sorted(EMBEDDING_PROVIDERS))
            raise ValueError(
                f"MEMORY_EMBEDDING_PROVIDER must be one of: {allowed} "
                f"(cloud embedding APIs are not supported), got {value!r}"
            )
        return value

    @field_validator("embedding_dimension")
    @classmethod
    def _check_embedding_dimension(cls, value: int) -> int:
        if value < 8 or value > 4096:
            raise ValueError(
                f"MEMORY_EMBEDDING_DIMENSION must be between 8 and 4096, got {value}"
            )
        return value

    @field_validator("embedding_model")
    @classmethod
    def _check_embedding_model(cls, value: str) -> str:
        return value or DEFAULT_EMBEDDING_MODEL

    @field_validator("embedding_version")
    @classmethod
    def _check_embedding_version(cls, value: str) -> str:
        return value or "1"

    @field_validator("llm_base_url")
    @classmethod
    def _check_llm_base_url(cls, value: str) -> str:
        return (value or DEFAULT_LLM_BASE_URL).rstrip("/")

    @field_validator("llm_timeout_sec", "llm_reason_timeout_sec", "llm_connect_timeout_sec")
    @classmethod
    def _check_positive_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("LLM timeout must be a positive number of seconds")
        return value

    @property
    def cookie_secure_enabled(self) -> bool:
        return self.cookie_secure.lower() in _TRUTHY

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_api_key)

    def resolved_admin_token_path(self) -> Path:
        if self.admin_token_path is not None:
            return Path(self.admin_token_path)
        return _DEFAULT_ADMIN_TOKEN_PATH

    def require_database_url(self) -> str:
        url = (self.database_url or "").strip()
        if not url:
            raise SettingsError(
                "CENTRALBRAIN_DATABASE_URL is required "
                "(e.g. postgresql://user:pass@host:5432/dbname)"
            )
        return url


def load_settings() -> Settings:
    """Build settings from the current process environment."""
    return Settings()


def format_settings_error(exc: Exception) -> str:
    """Short, boot-friendly message for an invalid settings object."""
    if isinstance(exc, ValidationError):
        parts: list[str] = []
        for err in exc.errors():
            loc = ".".join(str(x) for x in err.get("loc") or ())
            msg = err.get("msg") or "invalid value"
            parts.append(f"{loc}: {msg}" if loc else msg)
        return "; ".join(parts) if parts else str(exc)
    return str(exc)


def load_and_validate_boot_settings() -> Settings:
    """Load settings and fail fast if boot-required values are missing or invalid.

    Does not contact Postgres, Redis, or an LLM. An unset LLM API key is valid.
    """
    try:
        settings = load_settings()
    except ValidationError as exc:
        raise SettingsError(format_settings_error(exc)) from exc
    settings.require_database_url()
    return settings
