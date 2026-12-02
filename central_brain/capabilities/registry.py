"""In-process registry for capability modules."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from starlette.routing import Route

from central_brain.capabilities.contract import Capability, SidebarEntry

_registry: dict[str, Capability] = {}


def register_capability(capability: Capability) -> None:
    cap_id = capability.manifest.id
    if not cap_id.strip():
        raise ValueError("capability manifest id must not be empty")
    if cap_id in _registry:
        raise ValueError(f"capability {cap_id!r} is already registered")
    _registry[cap_id] = capability


def registered_capabilities() -> list[Capability]:
    return list(_registry.values())


def clear_registry() -> None:
    """Remove all registrations. Intended for tests."""
    _registry.clear()


def contributed_routes() -> list[Route]:
    routes: list[Route] = []
    for cap in registered_capabilities():
        routes.extend(cap.http_routes())
    return routes


def contributed_tools() -> list[Callable[..., Any]]:
    tools: list[Callable[..., Any]] = []
    for cap in registered_capabilities():
        tools.extend(cap.mcp_tools())
    return tools


def contributed_sidebar_entries() -> list[SidebarEntry]:
    entries: list[SidebarEntry] = []
    for cap in registered_capabilities():
        entries.extend(cap.sidebar_entries())
    return entries
