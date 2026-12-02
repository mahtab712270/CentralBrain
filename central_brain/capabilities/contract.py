"""Capability-module contract skeleton.

A capability may declare required permissions, contribute MCP tools and HTTP
routes, register a sidebar entry, publish or subscribe to domain events, and
later ship its own Alembic revisions. It must not open a database session that
skips ACL, must not send memory text to cloud embedding APIs, and must not
auto-commit `developer_confirmed` facts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from starlette.routing import Route

# Host-enforced rules for every capability (Wave A+). Documented here so
# later modules have a single place to cite them.
MUST_ENFORCE_ACL = "Must apply project/org ACL in SQL; never open a session that skips it."
MUST_NOT_USE_CLOUD_EMBEDDINGS = "Must not send memory text to cloud embedding APIs."
MUST_NOT_AUTO_COMMIT_DEVELOPER_CONFIRMED = (
    "Must not auto-commit developer_confirmed facts."
)


@dataclass(frozen=True)
class SidebarEntry:
    id: str
    label: str
    href: str
    required_roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class CapabilityManifest:
    id: str
    version: str
    title: str
    description: str = ""
    required_permissions: tuple[str, ...] = ()
    migrations_package: str | None = None
    event_subscriptions: tuple[str, ...] = field(default_factory=tuple)


class Capability(Protocol):
    """Plug-in contract for company-brain capability modules."""

    manifest: CapabilityManifest

    def mcp_tools(self) -> list[Callable[..., Any]]: ...

    def http_routes(self) -> list[Route]: ...

    def sidebar_entries(self) -> list[SidebarEntry]: ...

    def event_handlers(self) -> dict[str, Callable[..., Any]]: ...


class CapabilityBase:
    """Helper base: contribute nothing unless a subclass overrides a hook."""

    manifest: CapabilityManifest

    def mcp_tools(self) -> list[Callable[..., Any]]:
        return []

    def http_routes(self) -> list[Route]:
        return []

    def sidebar_entries(self) -> list[SidebarEntry]:
        return []

    def event_handlers(self) -> dict[str, Callable[..., Any]]:
        return {}
