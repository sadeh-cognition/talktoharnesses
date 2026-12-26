"""Prime Agent compatibility floor and probed-identity matching."""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources

from pydantic import BaseModel, ConfigDict, Field
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessCapabilities, HarnessEffortInfo

from tth_prime_agent.harness.argv import THINKING_LEVELS
from tth_prime_agent.shared.compatibility import (
    CompatibilityFloor,
    LatestVerified,
    MatrixMode,
    ReleaseCapabilities,
    compare_dotted,
    enforce_operation,
    reject_below_floor,
    validate_floor_document,
    version_unreadable,
)

_COMPAT = ConfigDict(extra="forbid", frozen=True)


class PrimeAgentFloor(CompatibilityFloor):
    notes: str | None = None


class PrimeAgentReleaseRecord(BaseModel):
    model_config = _COMPAT

    id: str
    cli_version: str
    platforms: list[str] = Field(default_factory=list)
    capabilities: ReleaseCapabilities = Field(default_factory=ReleaseCapabilities)
    notes: str | None = None

    def to_harness_capabilities(self) -> HarnessCapabilities:
        return HarnessCapabilities(
            kind=HarnessKind.PRIME_AGENT,
            version=self.cli_version,
            **self.capabilities.model_dump(),
            efforts=tuple(
                HarnessEffortInfo(id=level, label=level.title()) for level in THINKING_LEVELS
            ),
        )


class PrimeAgentCompatibilityDoc(BaseModel):
    model_config = _COMPAT

    adapter_version: str
    floor: PrimeAgentFloor
    latest_verified: LatestVerified | None = None


@lru_cache(maxsize=1)
def load_prime_agent_compatibility() -> PrimeAgentCompatibilityDoc:
    root = resources.files("tth_prime_agent.data.compatibility")
    data = (root / "prime_agent.json").read_text(encoding="utf-8")
    doc = PrimeAgentCompatibilityDoc.model_validate(json.loads(data))
    validate_floor_document(doc, kind=HarnessKind.PRIME_AGENT, compare=compare_dotted)
    return doc


def parse_version_stdout(version_stdout: str) -> str:
    version = version_stdout.strip()
    if not version or "\n" in version:
        raise version_unreadable(HarnessKind.PRIME_AGENT, version)
    if version.startswith("prime-agent "):
        version = version.removeprefix("prime-agent ").strip()
    return version.removeprefix("v")


def match_release(version_stdout: str) -> PrimeAgentReleaseRecord:
    version = parse_version_stdout(version_stdout)
    doc = load_prime_agent_compatibility()
    floor = doc.floor
    reject_below_floor(
        probed=version,
        floor=floor.version,
        compare=compare_dotted,
        kind=HarnessKind.PRIME_AGENT,
        details={"cli_version": version},
    )
    return PrimeAgentReleaseRecord(
        id=f"prime-agent-{version}",
        cli_version=version,
        platforms=list(floor.platforms),
        capabilities=floor.capabilities,
        notes=floor.notes,
    )


def enforce_published_operation(
    release: PrimeAgentReleaseRecord,
    *,
    mode: MatrixMode,
    platform: str | None = None,
    enforce_published: bool = True,
) -> None:
    enforce_operation(
        release.capabilities,
        mode=mode,
        platforms=release.platforms,
        kind=HarnessKind.PRIME_AGENT,
        platform=platform,
        enforce=enforce_published,
    )
