"""Alembic environment.

Online migrations read CENTRALBRAIN_DATABASE_URL
(no implicit .env load). Connections to the host Postgres on localhost port
5432 are refused so this project cannot accidentally migrate the owner's
existing instance. Use a throwaway port such as 55432 instead.
"""

from __future__ import annotations

from logging.config import fileConfig
from urllib.parse import urlparse

from alembic import context
from central_brain.settings import load_settings
from sqlalchemy import engine_from_config, pool

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Raw-SQL baseline; no SQLAlchemy metadata autogenerate yet.
target_metadata = None

_PLACEHOLDER = "postgresql+psycopg://alembic:alembic@127.0.0.1:55432/alembic_offline"
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def _is_local_5432(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else 5432
    return host in _LOCAL_HOSTS and int(port) == 5432


def get_database_url(*, offline: bool = False) -> str:
    """Resolve a DSN without reading .env files.

    A programmatically set Config sqlalchemy.url wins so Database/tests can
    target a throwaway DSN. Online mode rejects host localhost:5432 unless
    running inside Docker (see central_brain.db.migrate.refuse_host_5432).
    """
    from central_brain.db.migrate import refuse_host_5432, sqlalchemy_url

    ini_url = (config.get_main_option("sqlalchemy.url") or "").strip()
    settings_url = (load_settings().database_url or "").strip()
    if ini_url.startswith("postgresql"):
        url = ini_url
    else:
        url = settings_url or ini_url
    if not url:
        if offline:
            return _PLACEHOLDER
        raise RuntimeError(
            "Set CENTRALBRAIN_DATABASE_URL before "
            "running an online Alembic command. Do not use the host Postgres on 5432."
        )
    if not offline:
        refuse_host_5432(url)
    return sqlalchemy_url(url) if url.startswith("postgresql") else url


def run_migrations_offline() -> None:
    url = get_database_url(offline=True)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = get_database_url(offline=False)
    configuration = config.get_section(config.config_ini_section, {}) or {}
    configuration["sqlalchemy.url"] = url
    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
