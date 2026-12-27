"""Kind-specific adapter, compatibility, and shutdown wiring for the Cursor split."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tth_types.adapter import HarnessAdapter
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessCapabilities, VersionAdvisory

from tth_cursor.harness.adapter import CursorAdapter
from tth_cursor.harness.compatibility import comparable_probe_version, load_cursor_compatibility
from tth_cursor.harness.probe import shutdown_discovery
from tth_cursor.shared.compatibility import compare_cursor_date, version_advisory

KIND = HarnessKind.CURSOR


def default_adapter_factory() -> HarnessAdapter:
    return CursorAdapter()


def advisory(capabilities: HarnessCapabilities) -> VersionAdvisory:
    doc = load_cursor_compatibility()
    latest = doc.latest_verified.version if doc.latest_verified is not None else None
    return version_advisory(
        probed=comparable_probe_version(capabilities),
        floor=doc.floor.version,
        latest_verified=latest,
        compare=compare_cursor_date,
    )


extra_shutdown: Callable[[], Awaitable[None]] | None = shutdown_discovery
