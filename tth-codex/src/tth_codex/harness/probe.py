"""Codex SDK/runtime probe against the packaged compatibility source."""

from __future__ import annotations

import importlib.metadata
import logging
import sys
from typing import Any, cast

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModeInfo,
    HarnessModelInfo,
)

from tth_codex.harness.compatibility import (
    CodexReleaseRecord,
    match_release,
)
from tth_codex.shared.effort import validate_effort

logger = logging.getLogger(__name__)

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
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "openai-codex extra is not installed",
            details={"extra": "codex"},
        ) from exc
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
    openai_codex = _import_openai_codex()
    sdk_version = str(getattr(openai_codex, "__version__", "") or "")
    if not sdk_version:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "openai_codex.__version__ missing",
        )
    runtime_version = _runtime_version()
    release = match_release(
        sdk_version=sdk_version,
        runtime_version=runtime_version,
        platform=sys.platform,
    )
    models, default_efforts = await _discover_models(openai_codex, config.working_directory)
    capabilities = release.to_harness_capabilities().model_copy(
        update={
            "models": models,
            "modes": advertised_codex_modes(config.mode),
            "efforts": default_efforts,
        }
    )
    validate_effort(config, capabilities)
    return capabilities, release


async def _discover_models(
    openai_codex: Any, working_directory: str
) -> tuple[tuple[HarnessModelInfo, ...], tuple[HarnessEffortInfo, ...]]:
    try:
        sdk_config = openai_codex.CodexConfig(cwd=working_directory)
        async with openai_codex.AsyncCodex(sdk_config) as client:
            response = await client.models()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Codex model discovery failed")
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            f"Codex model discovery failed: {type(exc).__name__}: {exc}",
        ) from exc
    data = getattr(response, "data", None)
    if not isinstance(data, list) or not data:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Codex advertised no models",
        )
    models: list[HarnessModelInfo] = []
    default_efforts: tuple[HarnessEffortInfo, ...] = ()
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
        model_efforts = tuple(efforts)
        models.append(
            HarnessModelInfo(
                id=model_id,
                label=label if isinstance(label, str) and label else None,
                efforts=model_efforts,
            )
        )
        if is_default:
            default_efforts = model_efforts
    return tuple(models), default_efforts
