"""Kind-specific adapter, compatibility, and shutdown wiring for the Grok split."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tth_types.adapter import HarnessAdapter
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessCapabilities, VersionAdvisory

from tth_grok.harness.adapter import GrokAdapter
from tth_grok.harness.compatibility import comparable_probe_version, load_grok_compatibility
from tth_grok.shared.compatibility import compare_dotted, version_advisory

KIND = HarnessKind.GROK


def default_adapter_factory() -> HarnessAdapter:
    return GrokAdapter()


def advisory(capabilities: HarnessCapabilities) -> VersionAdvisory:
    doc = load_grok_compatibility()
    latest = doc.latest_verified.version if doc.latest_verified is not None else None
    return version_advisory(
        probed=comparable_probe_version(capabilities),
        floor=doc.floor.version,
        latest_verified=latest,
        compare=compare_dotted,
    )


extra_shutdown: Callable[[], Awaitable[None]] | None = None
