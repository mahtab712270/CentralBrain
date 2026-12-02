"""Facade checks for the Database split (no database required)."""

from __future__ import annotations

from central_brain.db.database import Database
from central_brain.db.drafts import DraftsMixin
from central_brain.db.evals import EvalMixin
from central_brain.db.learning import LearningMixin
from central_brain.db.links import LinksMixin
from central_brain.db.logs import LogsMixin
from central_brain.db.memories import MemoriesMixin
from central_brain.db.modules import ModulesMixin
from central_brain.db.projects import ProjectsMixin
from central_brain.db.schema import SchemaMixin
from central_brain.db.search import SearchMixin
from central_brain.db.users import UsersMixin


def test_database_keeps_user_and_project_methods() -> None:
    assert issubclass(Database, UsersMixin)
    assert issubclass(Database, ProjectsMixin)
    assert issubclass(Database, SchemaMixin)
    assert issubclass(Database, MemoriesMixin)
    assert issubclass(Database, SearchMixin)
    assert issubclass(Database, ModulesMixin)
    assert issubclass(Database, DraftsMixin)
    assert issubclass(Database, LinksMixin)
    assert issubclass(Database, LearningMixin)
    assert issubclass(Database, LogsMixin)
    assert issubclass(Database, EvalMixin)
    for name in (
        "get_user_by_token",
        "create_user",
        "assign_project",
        "allowed_projects",
        "ensure_project",
        "create_project",
        "list_projects",
        "delete_project",
        "list_project_users",
        "get",
        "save",
        "_init_schema",
        "search",
        "record_search_log",
        "save_module",
        "search_modules",
        "create_memory_draft",
        "create_memory_link",
        "list_learning_proposals",
        "record_llm_usage",
        "save_eval_question",
        "list_eval_runs",
    ):
        assert callable(getattr(Database, name)), name
