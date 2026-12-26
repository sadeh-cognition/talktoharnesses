"""Kind-specific adapter, compatibility, and shutdown wiring for the Prime Agent split."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tth_types.adapter import HarnessAdapter
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessCapabilities, VersionAdvisory

from tth_prime_agent.harness.adapter import PrimeAgentAdapter
from tth_prime_agent.harness.compatibility import load_prime_agent_compatibility
from tth_prime_agent.shared.compatibility import compare_dotted, version_advisory

KIND = HarnessKind.PRIME_AGENT


def default_adapter_factory() -> HarnessAdapter:
    return PrimeAgentAdapter()


def advisory(capabilities: HarnessCapabilities) -> VersionAdvisory:
    doc = load_prime_agent_compatibility()
    latest = doc.latest_verified.version if doc.latest_verified is not None else None
    return version_advisory(
        probed=capabilities.version,
        floor=doc.floor.version,
        latest_verified=latest,
        compare=compare_dotted,
    )


extra_shutdown: Callable[[], Awaitable[None]] | None = None
