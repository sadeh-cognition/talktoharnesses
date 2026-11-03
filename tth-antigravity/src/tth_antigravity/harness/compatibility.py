"""Antigravity compatibility floor and probed-identity matching."""

from __future__ import annotations

import json
import re
import sys
from functools import lru_cache
from importlib import resources

from pydantic import BaseModel, ConfigDict, Field
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessCapabilities

from tth_antigravity.shared.compatibility import (
    CompatibilityFloor,
    LatestVerified,
    MatrixMode,
    ReleaseCapabilities,
    assert_supported_platform,
    compare_dotted,
    enforce_operation,
    reject_below_floor,
    validate_floor_document,
)

_COMPAT = ConfigDict(extra="forbid", frozen=True)


class AntigravityFloor(CompatibilityFloor):
    agent_name: str
    acp_protocol_version: int = 1
    required_agent_methods: list[str] = Field(default_factory=list)
    allowlisted_extensions: list[str] = Field(default_factory=list)
    notes: str | None = None


class AntigravityReleaseRecord(BaseModel):
    model_config = _COMPAT

    id: str
    cli_version: str
    version_stdout_prefix: str
    agent_name: str
    acp_protocol_version: int = 1
    platforms: list[str] = Field(default_factory=list)
    capabilities: ReleaseCapabilities = Field(default_factory=ReleaseCapabilities)
    required_agent_methods: list[str] = Field(default_factory=list)
    allowlisted_extensions: list[str] = Field(default_factory=list)
    notes: str | None = None

    def to_harness_capabilities(self) -> HarnessCapabilities:
        return HarnessCapabilities(
            kind=HarnessKind.ANTIGRAVITY,
            version=self.cli_version,
            **self.capabilities.model_dump(),
        )


class AntigravityCompatibilityDoc(BaseModel):
    model_config = _COMPAT

    adapter_version: str
    floor: AntigravityFloor
    latest_verified: LatestVerified | None = None


@lru_cache(maxsize=1)
def load_antigravity_compatibility() -> AntigravityCompatibilityDoc:
    root = resources.files("tth_antigravity.data.compatibility")
    data = (root / "antigravity.json").read_text(encoding="utf-8")
    doc = AntigravityCompatibilityDoc.model_validate(json.loads(data))
    validate_floor_document(doc, harness_label="antigravity", compare=compare_dotted)
    return doc


_VERSION = re.compile(r"(?<![\w.])(\d+\.\d+\.\d+)(?![\w.])")


def parse_version_stdout(version_stdout: str) -> str:
    """The dotted version ``agy --version`` prints (``1.4.12``)."""
    complete = version_stdout.strip()
    match = _VERSION.search(complete) if complete and "\n" not in complete else None
    if match is None:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "malformed agy version output",
            details={"version_stdout": complete[:200]},
        )
    return match.group(1)


def match_release(
    version_stdout: str,
    *,
    platform: str | None = None,
) -> AntigravityReleaseRecord:
    version = parse_version_stdout(version_stdout)
    plat = platform or sys.platform
    doc = load_antigravity_compatibility()
    floor = doc.floor
    assert_supported_platform(plat, floor.platforms, harness_label="antigravity")
    reject_below_floor(
        probed=version,
        floor=floor.version,
        compare=compare_dotted,
        harness_label="antigravity",
        details={"cli_version": version},
    )
    return AntigravityReleaseRecord(
        id=f"antigravity-{version}",
        cli_version=version,
        version_stdout_prefix=version,
        agent_name=floor.agent_name,
        acp_protocol_version=floor.acp_protocol_version,
        platforms=list(floor.platforms),
        capabilities=floor.capabilities,
        required_agent_methods=list(floor.required_agent_methods),
        allowlisted_extensions=list(floor.allowlisted_extensions),
        notes=floor.notes,
    )


def enforce_published_operation(
    release: AntigravityReleaseRecord,
    *,
    mode: MatrixMode,
    platform: str | None = None,
    enforce_published: bool = True,
) -> None:
    enforce_operation(
        release.capabilities,
        mode=mode,
        platforms=release.platforms,
        harness_label="antigravity",
        platform=platform,
        enforce=enforce_published,
    )
