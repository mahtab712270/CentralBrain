"""Capability-module contract and registry.

Company features plug in through this package. Feature-pack `modules` /
`module_*` tools are a different product store and are not this mechanism.
"""

from central_brain.capabilities.contract import (
    Capability,
    CapabilityBase,
    CapabilityManifest,
    SidebarEntry,
)
from central_brain.capabilities.registry import (
    clear_registry,
    contributed_routes,
    contributed_sidebar_entries,
    contributed_tools,
    register_capability,
    registered_capabilities,
)

__all__ = [
    "Capability",
    "CapabilityBase",
    "CapabilityManifest",
    "SidebarEntry",
    "clear_registry",
    "contributed_routes",
    "contributed_sidebar_entries",
    "contributed_tools",
    "register_capability",
    "registered_capabilities",
]
