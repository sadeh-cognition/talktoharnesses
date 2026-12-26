"""Kind-specific adapter, compatibility, and shutdown wiring for the Antigravity split."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tth_types.adapter import HarnessAdapter
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessCapabilities, VersionAdvisory

from tth_antigravity.harness.adapter import AntigravityAdapter
from tth_antigravity.harness.compatibility import load_antigravity_compatibility
from tth_antigravity.harness.probe import shutdown_discovery
from tth_antigravity.shared.compatibility import compare_dotted, version_advisory

KIND = HarnessKind.ANTIGRAVITY


def default_adapter_factory() -> HarnessAdapter:
    return AntigravityAdapter()


def advisory(capabilities: HarnessCapabilities) -> VersionAdvisory:
    doc = load_antigravity_compatibility()
    latest = doc.latest_verified.version if doc.latest_verified is not None else None
    return version_advisory(
        probed=capabilities.version,
        floor=doc.floor.version,
        latest_verified=latest,
        compare=compare_dotted,
    )


extra_shutdown: Callable[[], Awaitable[None]] | None = shutdown_discovery
