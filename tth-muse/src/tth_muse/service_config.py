"""Kind-specific adapter, compatibility, and shutdown wiring for the Muse split."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tth_types.adapter import HarnessAdapter
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessCapabilities, VersionAdvisory

from tth_muse.harness.adapter import MuseAdapter
from tth_muse.harness.compatibility import compare_versions, load_muse_compatibility
from tth_muse.shared.compatibility import version_advisory

KIND = HarnessKind.MUSE


def default_adapter_factory() -> HarnessAdapter:
    return MuseAdapter()


def advisory(capabilities: HarnessCapabilities) -> VersionAdvisory:
    doc = load_muse_compatibility()
    latest = doc.latest_verified.version if doc.latest_verified is not None else None
    return version_advisory(
        probed=capabilities.version,
        floor=doc.floor.version,
        latest_verified=latest,
        compare=compare_versions,
    )


extra_shutdown: Callable[[], Awaitable[None]] | None = None
