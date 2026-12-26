"""Provider-neutral effort and service tier capability resolution and validation."""

from __future__ import annotations

from tth_types.enums import HarnessSetting
from tth_types.errors import unsupported_setting

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.models import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModelInfo,
    HarnessServiceTierInfo,
)


def advertised_model_id(capabilities: HarnessCapabilities, model: str) -> str:
    """The advertised model id a configured model names.

    A Cursor model may carry parameters (``composer-2.5[fast=false]``) that
    Cursor's model list does not repeat.
    """
    if capabilities.kind is HarnessKind.CURSOR:
        return model.partition("[")[0].strip()
    return model


def _advertised_model(
    capabilities: HarnessCapabilities, model: str | None
) -> HarnessModelInfo | None:
    if model is None:
        return None
    model_id = advertised_model_id(capabilities, model)
    return next((item for item in capabilities.models if item.id == model_id), None)


def effective_efforts(
    capabilities: HarnessCapabilities,
    model: str | None,
) -> tuple[HarnessEffortInfo, ...]:
    selected = _advertised_model(capabilities, model)
    if selected is not None and selected.efforts is not None:
        return selected.efforts
    return capabilities.efforts


def effective_service_tiers(
    capabilities: HarnessCapabilities,
    model: str | None,
) -> tuple[HarnessServiceTierInfo, ...]:
    """The tiers the model advertises, else the harness-wide ones.

    No model is the harness's default model, so the harness-wide tiers apply.
    """
    selected = _advertised_model(capabilities, model)
    if selected is not None and selected.service_tiers is not None:
        return selected.service_tiers
    return capabilities.service_tiers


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


def validate_service_tier(
    configuration: HarnessConfiguration,
    capabilities: HarnessCapabilities,
) -> None:
    if configuration.service_tier is None:
        return
    advertised = effective_service_tiers(capabilities, configuration.model)
    if all(item.id != configuration.service_tier for item in advertised):
        raise unsupported_setting(
            capabilities.kind,
            HarnessSetting.SERVICE_TIER,
            configuration.service_tier,
            supported=(item.id for item in advertised),
            model=configuration.model,
        )
