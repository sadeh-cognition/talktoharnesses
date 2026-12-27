"""Claude Code compatibility floor and probed-identity matching."""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources

from pydantic import BaseModel, ConfigDict, Field
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessCapabilities

from tth_claude.shared.compatibility import (
    CompatibilityFloor,
    LatestVerified,
    MatrixMode,
    ReleaseCapabilities,
    compare_dotted,
    enforce_operation,
    validate_floor_document,
)
from tth_claude.shared.sdk import require_version

_COMPAT = ConfigDict(extra="forbid", frozen=True)


class ClaudeFloor(CompatibilityFloor):
    sdk_version: str
    notes: str | None = None


class ClaudeReleaseRecord(BaseModel):
    model_config = _COMPAT

    id: str
    sdk_version: str
    cli_version: str
    platforms: list[str] = Field(default_factory=list)
    capabilities: ReleaseCapabilities = Field(default_factory=ReleaseCapabilities)
    notes: str | None = None

    def to_harness_capabilities(self) -> HarnessCapabilities:
        return HarnessCapabilities(
            kind=HarnessKind.CLAUDE,
            version=f"{self.sdk_version}+cli-{self.cli_version}",
            **self.capabilities.model_dump(),
        )


class ClaudeCompatibilityDoc(BaseModel):
    model_config = _COMPAT

    adapter_version: str
    floor: ClaudeFloor
    latest_verified: LatestVerified | None = None


@lru_cache(maxsize=1)
def load_claude_compatibility() -> ClaudeCompatibilityDoc:
    root = resources.files("tth_claude.data.compatibility")
    data = (root / "claude.json").read_text(encoding="utf-8")
    doc = ClaudeCompatibilityDoc.model_validate(json.loads(data))
    validate_floor_document(doc, kind=HarnessKind.CLAUDE, compare=compare_dotted)
    return doc


def match_release(
    *,
    sdk_version: str,
    cli_version: str,
) -> ClaudeReleaseRecord:
    doc = load_claude_compatibility()
    floor = doc.floor
    # The SDK is pinned and runs only the CLI it bundles: the floor is that exact pair.
    for package, installed, required in (
        ("claude-agent-sdk", sdk_version, floor.sdk_version),
        ("claude-code", cli_version, floor.version),
    ):
        require_version(
            package=package, installed=installed, required=required, kind=HarnessKind.CLAUDE
        )
    return ClaudeReleaseRecord(
        id=f"claude-agent-sdk-{sdk_version}-bundled-{cli_version}",
        sdk_version=sdk_version,
        cli_version=cli_version,
        platforms=list(floor.platforms),
        capabilities=floor.capabilities,
        notes=floor.notes,
    )


def enforce_published_operation(
    release: ClaudeReleaseRecord,
    *,
    mode: MatrixMode,
    platform: str | None = None,
    enforce_published: bool = True,
) -> None:
    enforce_operation(
        release.capabilities,
        mode=mode,
        platforms=release.platforms,
        kind=HarnessKind.CLAUDE,
        platform=platform,
        enforce=enforce_published,
    )


def comparable_probe_version(capabilities: HarnessCapabilities) -> str:
    """Extract the Claude CLI version from ``<sdk>+cli-<cli>``."""
    raw = capabilities.version
    return raw.split("+cli-", 1)[1] if "+cli-" in raw else raw
