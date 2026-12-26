"""Codex SDK/runtime probe against the packaged compatibility source."""

from __future__ import annotations

import importlib.metadata
import logging
import sys
from typing import Any, cast

from tth_types.enums import ErrorCode, HarnessKind, IncompatibleReason
from tth_types.errors import DomainError, incompatible, process_limit_error, process_limit_reached
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModeInfo,
    HarnessModelInfo,
    HarnessServiceTierInfo,
)
from tth_types.offered_settings import validate_effort

from tth_codex.harness.compatibility import (
    CodexReleaseRecord,
    load_codex_compatibility,
    match_release,
)
from tth_codex.shared.compatibility import assert_supported_platform, version_unreadable
from tth_codex.shared.sdk import sdk_missing

logger = logging.getLogger(__name__)

# The tier Codex names standard speed.
STANDARD_SERVICE_TIER = "default"

# The canonical modes ``_codex_settings`` maps to Codex sandboxes.
CODEX_MODES = (
    HarnessModeInfo(id="read_only", label="Read only"),
    HarnessModeInfo(id="workspace_write", label="Workspace write"),
    HarnessModeInfo(id="full_access", label="Full access"),
)
# Hyphenated spellings a harness may be configured with, to their canonical id.
CODEX_MODE_ALIASES = {
    "read-only": "read_only",
    "workspace-write": "workspace_write",
    "full-access": "full_access",
}
# Modes that mean Codex's own default mode, workspace write.
_DEFAULT_MODES = frozenset({"", "default"})


def canonical_codex_mode(mode: str | None) -> str | None:
    """The ``CODEX_MODES`` id a configured mode selects; None if it names none."""
    if mode is None or mode in _DEFAULT_MODES:
        return "workspace_write"
    canonical = CODEX_MODE_ALIASES.get(mode, mode)
    return canonical if any(info.id == canonical for info in CODEX_MODES) else None


def advertised_codex_modes(mode: str | None) -> tuple[HarnessModeInfo, ...]:
    """``CODEX_MODES``, listing a configured alias in place of its canonical id.

    The proxy checks a switch target's configured mode against the advertised
    ids, so a harness configured with ``read-only`` must advertise that id.
    """
    canonical = CODEX_MODE_ALIASES.get(mode) if mode is not None else None
    if canonical is None:
        return CODEX_MODES
    return tuple(
        info.model_copy(update={"id": mode}) if info.id == canonical else info
        for info in CODEX_MODES
    )


def _import_openai_codex() -> Any:
    try:
        import openai_codex
    except ImportError as exc:
        raise sdk_missing(HarnessKind.CODEX) from exc
    return openai_codex


def _runtime_version() -> str:
    try:
        return importlib.metadata.version("openai-codex-cli-bin")
    except importlib.metadata.PackageNotFoundError:
        # Dev installs may expose the CLI via the openai-codex package alone.
        return importlib.metadata.version("openai-codex")


async def probe_codex(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, CodexReleaseRecord]:
    """Match installed SDK + runtime versions to a compatibility release."""
    # Before importing the SDK: installing it would not help on this platform.
    assert_supported_platform(
        sys.platform, load_codex_compatibility().floor.platforms, kind=HarnessKind.CODEX
    )
    openai_codex = _import_openai_codex()
    sdk_version = str(getattr(openai_codex, "__version__", "") or "")
    if not sdk_version:
        raise version_unreadable(HarnessKind.CODEX, sdk_version)
    runtime_version = _runtime_version()
    release = match_release(
        sdk_version=sdk_version,
        runtime_version=runtime_version,
    )
    models, default_model = await _discover_models(openai_codex, config.working_directory)
    capabilities = release.to_harness_capabilities().model_copy(
        update={
            "models": models,
            "modes": advertised_codex_modes(config.mode),
            # The default model's efforts and tiers serve a harness configured
            # with no model.
            "efforts": (default_model.efforts or ()) if default_model else (),
            "service_tiers": (default_model.service_tiers or ()) if default_model else (),
        }
    )
    validate_effort(config, capabilities)
    return capabilities, release


def _discovery_failure(exc: Exception) -> DomainError:
    """What a Codex process that could not list its models reaches callers as.

    A failed listing says the process did not start or answer, not that the
    installed Codex is incompatible: a sandbox out of pids is named as such,
    anything else as a runtime that failed to start.
    """
    message = f"Codex model discovery failed: {type(exc).__name__}: {exc}"
    if process_limit_reached(exc):
        return process_limit_error(HarnessKind.CODEX, message)
    return DomainError(ErrorCode.RUNTIME_START_FAILED, message)


async def _discover_models(
    openai_codex: Any, working_directory: str
) -> tuple[tuple[HarnessModelInfo, ...], HarnessModelInfo | None]:
    """Codex's models and, of them, its default model (None if it names none)."""
    try:
        sdk_config = openai_codex.CodexConfig(cwd=working_directory)
        async with openai_codex.AsyncCodex(sdk_config) as client:
            response = await client.models()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Codex model discovery failed")
        raise _discovery_failure(exc) from exc
    data = getattr(response, "data", None)
    if not isinstance(data, list) or not data:
        raise incompatible(
            HarnessKind.CODEX,
            IncompatibleReason.MODEL_DISCOVERY_FAILED,
            "Codex advertised no models",
        )
    models: list[HarnessModelInfo] = []
    default_model: HarnessModelInfo | None = None
    for model in cast(list[object], data):
        model_id = getattr(model, "model", None)
        label = getattr(model, "display_name", None)
        raw_efforts = getattr(model, "supported_reasoning_efforts", None)
        is_default = getattr(model, "is_default", None)
        if (
            not isinstance(model_id, str)
            or not model_id
            or not isinstance(raw_efforts, list)
            or not isinstance(is_default, bool)
        ):
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed Codex model list",
            )
        efforts: list[HarnessEffortInfo] = []
        for option in cast(list[object], raw_efforts):
            effort_obj = getattr(option, "reasoning_effort", None)
            effort = getattr(effort_obj, "value", effort_obj)
            if not isinstance(effort, str) or not effort:
                raise DomainError(
                    ErrorCode.PROVIDER_INCOMPATIBLE,
                    "malformed Codex reasoning effort list",
                )
            efforts.append(HarnessEffortInfo(id=effort, label=effort.title()))
        info = HarnessModelInfo(
            id=model_id,
            label=label if isinstance(label, str) and label else None,
            efforts=tuple(efforts),
            service_tiers=_service_tiers(model),
            default_service_tier=_catalog_default_tier(model),
        )
        models.append(info)
        if is_default:
            default_model = info
    return tuple(models), default_model


def _catalog_default_tier(model: object) -> str | None:
    """The tier Codex runs the model on when a thread names none, if not the standard one."""
    tier = getattr(model, "default_service_tier", None)
    return tier if isinstance(tier, str) and tier and tier != STANDARD_SERVICE_TIER else None


def _service_tiers(model: object) -> tuple[HarnessServiceTierInfo, ...]:
    """The tiers beyond the default one a Codex model offers, such as ``priority`` (Fast).

    A tier without an id is skipped: it cannot be chosen, and one malformed
    optional tier must not make every Codex harness unusable. A model whose
    catalog default is another tier also offers the standard one, Codex's
    ``default``, so a harness can still choose standard speed.
    """
    raw_tiers = getattr(model, "service_tiers", None) or []
    if not isinstance(raw_tiers, list):
        raise DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, "malformed Codex service tier list")
    tiers: list[HarnessServiceTierInfo] = []
    if _catalog_default_tier(model) is not None:
        tiers.append(HarnessServiceTierInfo(id=STANDARD_SERVICE_TIER, label="Standard"))
    for tier in cast(list[object], raw_tiers):
        tier_id = getattr(tier, "id", None)
        name = getattr(tier, "name", None)
        description = getattr(tier, "description", None)
        if not isinstance(tier_id, str) or not tier_id:
            logger.warning(
                "Codex model %s lists a service tier without an id", getattr(model, "model", None)
            )
            continue
        if any(listed.id == tier_id for listed in tiers):
            continue
        tiers.append(
            HarnessServiceTierInfo(
                id=tier_id,
                label=name if isinstance(name, str) and name else None,
                description=description if isinstance(description, str) and description else None,
            )
        )
    return tuple(tiers)
