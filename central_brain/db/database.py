"""PostgreSQL persistence for coding memories and users (psycopg v3)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import psycopg
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row

from central_brain.db.analytics import AnalyticsMixin
from central_brain.db.bots import BotsMixin
from central_brain.db.clients import ClientsMixin
from central_brain.db.code_graph import CodeGraphMixin
from central_brain.db.code_graph_read import CodeGraphReadMixin
from central_brain.db.code_links import CodeLinksMixin
from central_brain.db.connectors import ConnectorsMixin
from central_brain.db.decisions import DecisionsMixin
from central_brain.db.drafts import DraftsMixin
from central_brain.db.evals import EvalMixin
from central_brain.db.governance import GovernanceMixin
from central_brain.db.learning import LearningMixin
from central_brain.db.links import LinksMixin
from central_brain.db.logs import LogsMixin
from central_brain.db.meetings import MeetingsMixin
from central_brain.db.memories import MemoriesMixin
from central_brain.db.modules import ModulesMixin
from central_brain.db.notifications import NotificationsMixin
from central_brain.db.people import PeopleMixin
from central_brain.db.playbooks import PlaybooksMixin
from central_brain.db.projects import ProjectsMixin
from central_brain.db.schema import SCHEMA_SQL as SCHEMA_SQL
from central_brain.db.schema import SchemaMixin
from central_brain.db.search import SearchMixin
from central_brain.db.teams import TeamsMixin
from central_brain.db.users import UsersMixin
from central_brain.db.util import utc_now as utc_now
from central_brain.embeddings.service import (
    EmbeddingService,
    get_embedding_service,
)

logger = logging.getLogger(__name__)

DEFAULT_DIR = Path.home() / ".centralbrain"
DEFAULT_ADMIN_TOKEN_PATH = DEFAULT_DIR / "admin.token"






def default_database_url() -> str:
    from central_brain.settings import load_settings

    return load_settings().require_database_url()


def default_db_path() -> Path:
    """Deprecated: SQLite paths are no longer supported."""
    raise ValueError(
        "SQLite paths are no longer supported; set CENTRALBRAIN_DATABASE_URL "
        "and use Database() / default_database_url()"
    )


def default_admin_token_path() -> Path:
    from central_brain.settings import load_settings

    return load_settings().resolved_admin_token_path()


def _is_sqlite_path(dsn: str | Path) -> bool:
    if isinstance(dsn, Path):
        return True
    s = str(dsn).strip()
    if s.endswith(".db"):
        return True
    return False


class Database(ProjectsMixin, TeamsMixin, BotsMixin, ConnectorsMixin, GovernanceMixin, ClientsMixin, CodeGraphMixin, CodeGraphReadMixin, CodeLinksMixin, UsersMixin, SchemaMixin, MemoriesMixin, DraftsMixin, LinksMixin, LearningMixin, SearchMixin, LogsMixin, EvalMixin, ModulesMixin, PeopleMixin, DecisionsMixin, MeetingsMixin, PlaybooksMixin, NotificationsMixin, AnalyticsMixin):
    def __init__(
        self,
        dsn: str | Path | None = None,
        *,
        bootstrap: bool = True,
        admin_token_path: Path | str | None = None,
        embedding_service: EmbeddingService | None = None,
    ) -> None:
        if dsn is not None and _is_sqlite_path(dsn):
            raise ValueError(
                "SQLite file paths are no longer supported. "
                "Pass a PostgreSQL URL or set CENTRALBRAIN_DATABASE_URL "
                "(e.g. postgresql://user:pass@host:5432/dbname)."
            )
        self.dsn = str(dsn) if dsn is not None else default_database_url()
        self.path = self.dsn
        self.admin_token_path = (
            Path(admin_token_path)
            if admin_token_path is not None
            else default_admin_token_path()
        )
        self._embedding_service = embedding_service
        self._write_listeners: list[Any] = []
        from pgvector.psycopg import register_vector

        from central_brain.db.migrate import apply_migrations

        apply_migrations(self.dsn)
        with self.connect() as conn:
            register_vector(conn)
        self.bootstrap_info: dict[str, str] | None = None
        if bootstrap:
            self.bootstrap_info = self.ensure_super_admin()

    def add_write_listener(self, fn: Any) -> None:
        """Register fn(memory_id, change_kind), called after save/update/supersede commit."""
        if fn not in self._write_listeners:
            self._write_listeners.append(fn)

    def remove_write_listener(self, fn: Any) -> None:
        if fn in self._write_listeners:
            self._write_listeners.remove(fn)

    def _notify_write(self, memory_id: int, change_kind: str) -> None:
        for fn in list(self._write_listeners):
            try:
                fn(int(memory_id), change_kind)
            except Exception as exc:
                logger.warning("write listener failed: %s", type(exc).__name__)

    @property
    def embeddings(self) -> EmbeddingService:
        if self._embedding_service is None:
            self._embedding_service = get_embedding_service()
        return self._embedding_service

    def connect(self) -> psycopg.Connection:
        conn = psycopg.connect(self.dsn, row_factory=dict_row)
        try:
            register_vector(conn)
        except Exception:
            # Extension may not exist yet on first connect before schema init.
            pass
        return conn

    def _insert_returning_id(
        self, conn: psycopg.Connection, sql: str, params: tuple[Any, ...] | list[Any]
    ) -> int:
        row = conn.execute(sql + " RETURNING id", params).fetchone()
        assert row is not None
        return int(row["id"])

