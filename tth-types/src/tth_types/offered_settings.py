"""Which settings a harness, and the model selected on it, offers; refusing the others.

The proxy checks a configuration against the capabilities a probe stored, and a
split against those it has just probed. Both must read a model's own list, the
harness-wide one it inherits, a model selector and the default mode in the same
way, so the rule lives here, beside the capabilities it reads.
"""

from __future__ import annotations

from tth_types.enums import HarnessKind, HarnessSetting, IncompatibleReason
from tth_types.errors import incompatible, require_offered
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModelInfo,
    HarnessServiceTierInfo,
)

# Modes that select the harness's own default one, which it need not list.
_DEFAULT_MODES = frozenset({"", "default"})


def selected_mode(mode: str | None) -> str | None:
    """The mode a configured one selects; None for the harness's own default."""
    return None if mode is None or mode in _DEFAULT_MODES else mode


def advertised_model_id(capabilities: HarnessCapabilities, model: str) -> str:
    """The id the harness's model list gives a configured model.

    Cursor's list leaves out a selector's parameters (``composer-2.5[fast=false]``)
    and names the default model ``auto``.
    """
    if capabilities.kind is not HarnessKind.CURSOR:
        return model
    model_id = model.partition("[")[0].strip()
    return "auto" if model_id == "default" else model_id


def split_provider_model(kind: HarnessKind, model: str) -> tuple[str, str]:
    """The provider and the provider's own model id that ``<provider>/<model>`` names."""
    provider, _slash, model_id = model.partition("/")
    if not provider or not model_id:
        raise incompatible(
            kind,
            IncompatibleReason.MODEL_WITHOUT_PROVIDER,
            f"{kind.value} model must be <provider>/<model>",
            model=model,
        )
    return provider, model_id


def _advertised_model(
    capabilities: HarnessCapabilities, model: str | None
) -> HarnessModelInfo | None:
    if model is None:
        return None
    model_id = advertised_model_id(capabilities, model)
    return next((item for item in capabilities.models if item.id == model_id), None)


def _own_efforts(
    capabilities: HarnessCapabilities, model: str | None
) -> tuple[HarnessEffortInfo, ...] | None:
    """The efforts ``model`` lists itself; None when the harness-wide ones apply to it."""
    selected = _advertised_model(capabilities, model)
    return selected.efforts if selected is not None else None


def _own_service_tiers(
    capabilities: HarnessCapabilities, model: str | None
) -> tuple[HarnessServiceTierInfo, ...] | None:
    """The tiers ``model`` lists itself; None when the harness-wide ones apply to it."""
    selected = _advertised_model(capabilities, model)
    return selected.service_tiers if selected is not None else None


def effective_efforts(
    capabilities: HarnessCapabilities,
    model: str | None,
) -> tuple[HarnessEffortInfo, ...]:
    own = _own_efforts(capabilities, model)
    return capabilities.efforts if own is None else own


def effective_service_tiers(
    capabilities: HarnessCapabilities,
    model: str | None,
) -> tuple[HarnessServiceTierInfo, ...]:
    """The tiers the model advertises, else the harness-wide ones.

    No model is the harness's default model, so the harness-wide tiers apply.
    """
    own = _own_service_tiers(capabilities, model)
    return capabilities.service_tiers if own is None else own


def validate_model(
    configuration: HarnessConfiguration,
    capabilities: HarnessCapabilities,
) -> None:
    model = configuration.model
    require_offered(
        capabilities.kind,
        HarnessSetting.MODEL,
        advertised_model_id(capabilities, model) if model else None,
        (item.id for item in capabilities.models),
    )


def validate_mode(
    configuration: HarnessConfiguration,
    capabilities: HarnessCapabilities,
) -> None:
    require_offered(
        capabilities.kind,
        HarnessSetting.MODE,
        selected_mode(configuration.mode),
        (item.id for item in capabilities.modes),
    )


def validate_effort(
    configuration: HarnessConfiguration,
    capabilities: HarnessCapabilities,
) -> None:
    model = configuration.model
    require_offered(
        capabilities.kind,
        HarnessSetting.EFFORT,
        configuration.effort,
        (item.id for item in effective_efforts(capabilities, model)),
        # Another model helps only when this one's own list is the limit.
        model=None if _own_efforts(capabilities, model) is None else model,
    )


def validate_service_tier(
    configuration: HarnessConfiguration,
    capabilities: HarnessCapabilities,
) -> None:
    model = configuration.model
    require_offered(
        capabilities.kind,
        HarnessSetting.SERVICE_TIER,
        configuration.service_tier,
        (item.id for item in effective_service_tiers(capabilities, model)),
        model=None if _own_service_tiers(capabilities, model) is None else model,
    )
