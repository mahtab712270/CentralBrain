"""Capability-module contract and fixture plugin registration."""

from __future__ import annotations

from typing import Any, Iterator

import pytest
from central_brain.capabilities import (
    CapabilityBase,
    CapabilityManifest,
    SidebarEntry,
    clear_registry,
    contributed_routes,
    contributed_sidebar_entries,
    contributed_tools,
    register_capability,
    registered_capabilities,
)
from central_brain.capabilities.fixtures.noop import NoOpCapability, get_capability
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    clear_registry()
    yield
    clear_registry()


def test_noop_fixture_registers_and_contributes_nothing() -> None:
    cap = get_capability()
    assert isinstance(cap, NoOpCapability)
    assert cap.manifest.id == "fixture.noop"
    register_capability(cap)
    ids = [c.manifest.id for c in registered_capabilities()]
    assert ids == ["fixture.noop"]
    assert cap.mcp_tools() == []
    assert cap.http_routes() == []
    assert cap.sidebar_entries() == []
    assert cap.event_handlers() == {}
    assert contributed_routes() == []
    assert contributed_tools() == []
    assert contributed_sidebar_entries() == []


def test_duplicate_capability_id_is_rejected() -> None:
    register_capability(get_capability())
    with pytest.raises(ValueError, match="already registered"):
        register_capability(get_capability())


class _PingCapability(CapabilityBase):
    manifest = CapabilityManifest(
        id="fixture.ping",
        version="0.0.1",
        title="Ping fixture",
        required_permissions=("project.read",),
    )

    def http_routes(self) -> list[Route]:
        async def ping(_request: Request) -> PlainTextResponse:
            return PlainTextResponse("pong")

        return [Route("/__capability_ping", ping, methods=["GET"])]

    def sidebar_entries(self) -> list[SidebarEntry]:
        return [SidebarEntry(id="ping", label="Ping", href="/__capability_ping")]

    def mcp_tools(self) -> list[Any]:
        def cap_ping() -> str:
            return "pong"

        return [cap_ping]


def test_fixture_plugin_routes_are_mounted_on_the_app() -> None:
    from unittest.mock import MagicMock

    from central_brain.db.database import Database
    from central_brain.server import create_app

    register_capability(_PingCapability())
    routes = contributed_routes()
    assert any(r.path == "/__capability_ping" for r in routes)
    assert contributed_tools()[0]() == "pong"
    assert contributed_sidebar_entries()[0].href == "/__capability_ping"

    app = create_app(db=MagicMock(spec=Database))
    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/__capability_ping" in paths
    assert "/mcp" in paths


def test_create_app_has_no_capability_routes_when_registry_empty() -> None:
    from unittest.mock import MagicMock

    from central_brain.db.database import Database
    from central_brain.server import create_app

    app = create_app(db=MagicMock(spec=Database))
    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/__capability_ping" not in paths
    assert "/mcp" in paths
