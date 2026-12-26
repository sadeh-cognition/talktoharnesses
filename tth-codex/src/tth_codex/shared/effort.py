"""Provider-neutral effort capability resolution and validation."""

from __future__ import annotations

from tth_types.enums import HarnessKind, HarnessSetting
from tth_types.errors import require_offered
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
)


def advertised_model_id(capabilities: HarnessCapabilities, model: str) -> str:
    """The id the harness's model list gives a configured model.

    Cursor's list leaves out a selector's parameters (``composer-2.5[fast=false]``)
    and names the default model ``auto``.
    """
    if capabilities.kind is not HarnessKind.CURSOR:
        return model
    model_id = model.partition("[")[0].strip()
    return "auto" if model_id == "default" else model_id


def effective_efforts(
    capabilities: HarnessCapabilities,
    model: str | None,
) -> tuple[HarnessEffortInfo, ...]:
    own = _own_efforts(capabilities, model)
    return capabilities.efforts if own is None else own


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


def _own_efforts(
    capabilities: HarnessCapabilities, model: str | None
) -> tuple[HarnessEffortInfo, ...] | None:
    """The efforts ``model`` lists itself; None when the harness-wide ones apply to it."""
    if model is None:
        return None
    model_id = advertised_model_id(capabilities, model)
    return next((item.efforts for item in capabilities.models if item.id == model_id), None)
