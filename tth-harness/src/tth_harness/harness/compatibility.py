"""Compatibility metadata loader for ``tth-harness``."""

from __future__ import annotations

import json
import sys
from functools import lru_cache
from importlib.resources import files

from pydantic import BaseModel, ConfigDict
from tth_types.enums import HarnessKind
from tth_types.harness import (
    HarnessCapabilities,
    HarnessEffortInfo,
    HarnessModeInfo,
    HarnessModelInfo,
    HarnessProviderInfo,
    HarnessServiceTierInfo,
)

from tth_harness.shared.compatibility import (
    CompatibilityFloor,
    LatestVerified,
    assert_supported_platform,
    compare_dotted,
    validate_floor_document,
)

_COMPAT = ConfigDict(extra="forbid", frozen=True)


class HarnessFloor(CompatibilityFloor):
    notes: str | None = None


class HarnessCompatibility(BaseModel):
    model_config = _COMPAT

    adapter_version: str
    floor: HarnessFloor
    latest_verified: LatestVerified | None = None

    def to_capabilities(
        self,
        *,
        models: tuple[HarnessModelInfo, ...],
        providers: tuple[HarnessProviderInfo, ...],
        modes: tuple[HarnessModeInfo, ...],
        efforts: tuple[HarnessEffortInfo, ...] = (),
        service_tiers: tuple[HarnessServiceTierInfo, ...] = (),
    ) -> HarnessCapabilities:
        assert_supported_platform(
            sys.platform,
            self.floor.platforms,
            harness_label="tth-harness",
        )
        caps = self.floor.capabilities
        return HarnessCapabilities(
            kind=HarnessKind.HARNESS,
            command_guard="pre_execution",
            version=self.floor.version,
            supports_resume=caps.supports_resume,
            supports_interrupt=caps.supports_interrupt,
            supports_steer=caps.supports_steer,
            supports_multi_interaction=caps.supports_multi_interaction,
            supports_nested_activity=caps.supports_nested_activity,
            supports_mcp_servers=caps.supports_mcp_servers,
            models=models,
            providers=providers,
            modes=modes,
            efforts=efforts,
            service_tiers=service_tiers,
        )


@lru_cache(maxsize=1)
def load_harness_compatibility() -> HarnessCompatibility:
    raw = json.loads(
        files("tth_harness.data.compatibility").joinpath("harness.json").read_text(encoding="utf-8")
    )
    doc = HarnessCompatibility.model_validate(raw)
    validate_floor_document(doc, harness_label="tth-harness", compare=compare_dotted)
    return doc
