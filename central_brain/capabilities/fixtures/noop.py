"""No-op fixture capability. Registers, contributes nothing."""

from __future__ import annotations

from central_brain.capabilities.contract import CapabilityBase, CapabilityManifest


class NoOpCapability(CapabilityBase):
    manifest = CapabilityManifest(
        id="fixture.noop",
        version="0.0.0",
        title="No-op fixture",
        description="Phase 2 fixture plugin used to prove the capability hook works.",
    )


def get_capability() -> NoOpCapability:
    return NoOpCapability()
