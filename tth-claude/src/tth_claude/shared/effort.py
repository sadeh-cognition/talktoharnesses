"""Provider-neutral effort capability resolution and validation."""

from __future__ import annotations

from tth_types.enums import HarnessKind, HarnessSetting
from tth_types.errors import unsupported_setting
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
)


def effective_efforts(
    capabilities: HarnessCapabilities,
    model: str | None,
) -> tuple[HarnessEffortInfo, ...]:
    if model is not None:
        model_id = model
        if capabilities.kind is HarnessKind.CURSOR:
            model_id = model.partition("[")[0].strip()
        selected = next((item for item in capabilities.models if item.id == model_id), None)
        if selected is not None and selected.efforts is not None:
            return selected.efforts
    return capabilities.efforts


def validate_effort(
    configuration: HarnessConfiguration,
    capabilities: HarnessCapabilities,
) -> None:
    if configuration.effort is None:
        return
    advertised = effective_efforts(capabilities, configuration.model)
    if all(item.id != configuration.effort for item in advertised):
        raise unsupported_setting(
            capabilities.kind,
            HarnessSetting.EFFORT,
            configuration.effort,
            supported=(item.id for item in advertised),
            model=configuration.model,
        )
