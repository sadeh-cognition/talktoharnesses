"""Claude Agent SDK probe against the packaged compatibility source."""

from __future__ import annotations

import sys
from typing import Any, Literal, cast

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModeInfo,
    HarnessModelInfo,
)

from tth_claude.harness.compatibility import (
    ClaudeReleaseRecord,
    match_release,
)
from tth_claude.shared.effort import validate_effort

_EFFORTS = tuple(
    HarnessEffortInfo(id=value, label=value.title()) for value in ("low", "medium", "high", "max")
)

# The SDK permission modes a configuration may name. ``bypassPermissions`` is
# not offered: it belongs to yolo, which also drops the broker callback.
CLAUDE_MODES = (
    HarnessModeInfo(id="default", label="Default"),
    HarnessModeInfo(id="acceptEdits", label="Accept edits"),
    HarnessModeInfo(id="plan", label="Plan"),
)


def _import_claude_sdk() -> Any:
    try:
        import claude_agent_sdk
    except ImportError as exc:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "claude-agent-sdk extra is not installed",
            details={"extra": "claude"},
        ) from exc
    return claude_agent_sdk


def _bundled_cli_version() -> str:
    try:
        from claude_agent_sdk._cli_version import __cli_version__

        return str(__cli_version__)
    except Exception as exc:  # noqa: BLE001
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "unable to determine bundled Claude Code CLI version",
        ) from exc


async def probe_claude(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, ClaudeReleaseRecord]:
    """Match installed SDK + CLI identity to a compatibility release."""
    sdk = _import_claude_sdk()
    sdk_version = str(getattr(sdk, "__version__", "") or "")
    if not sdk_version:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "claude_agent_sdk.__version__ missing",
        )
    cli_source: Literal["bundled", "explicit"] = "bundled"
    cli_version = _bundled_cli_version()
    release = match_release(
        sdk_version=sdk_version,
        cli_version=cli_version,
        cli_source=cli_source,
        platform=sys.platform,
    )
    models = await _discover_models(sdk, config.working_directory, None)
    capabilities = release.to_harness_capabilities().model_copy(
        update={"models": models, "modes": CLAUDE_MODES, "efforts": _EFFORTS}
    )
    validate_effort(config, capabilities)
    return capabilities, release


async def _discover_models(
    sdk: Any, working_directory: str, cli_path: str | None
) -> tuple[HarnessModelInfo, ...]:
    try:
        options = sdk.ClaudeAgentOptions(
            cwd=working_directory,
            cli_path=cli_path,
            setting_sources=[],
        )
        async with sdk.ClaudeSDKClient(options) as client:
            server_info = await client.get_server_info()
    except Exception as exc:  # noqa: BLE001
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Claude model discovery failed",
        ) from exc
    if not isinstance(server_info, dict):
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Claude advertised no models",
        )
    raw_models = cast(dict[object, object], server_info).get("models")
    if not isinstance(raw_models, list) or not raw_models:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Claude advertised no models",
        )
    models: list[HarnessModelInfo] = []
    for raw_model in cast(list[object], raw_models):
        if not isinstance(raw_model, dict):
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed Claude model list",
            )
        model = cast(dict[object, object], raw_model)
        model_id = model.get("value")
        display_name = model.get("displayName")
        description = model.get("description")
        if not isinstance(model_id, str) or not model_id:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed Claude model list",
            )
        models.append(
            HarnessModelInfo(
                id=model_id,
                label=_model_label(
                    display_name if isinstance(display_name, str) else None,
                    description if isinstance(description, str) else None,
                ),
            )
        )
    return tuple(models)


def _model_label(display_name: str | None, description: str | None) -> str | None:
    """A model's label with the version the CLI resolves it to.

    Some CLI logins name alias models without their version ("Opus") and put
    it before a ``·`` in the description ("Opus 5.5 · For complex work");
    others name them with it ("Opus 5.5") and describe them plainly."""
    if not display_name:
        return None
    resolved, separator, _ = (description or "").partition(" · ")
    resolved = resolved.strip()
    if not separator or not resolved or resolved == display_name:
        return display_name
    if resolved.startswith(display_name):
        return resolved
    return f"{display_name} · {resolved}"
