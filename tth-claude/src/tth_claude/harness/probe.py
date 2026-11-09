"""Claude Agent SDK probe against the packaged compatibility source."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import urllib.request
from pathlib import Path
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

logger = logging.getLogger(__name__)

_MODELS_API_TIMEOUT = 10.0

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
    models, resolved = await _discover_models(sdk, config.working_directory, None)
    models = _with_account_models(models, resolved, await asyncio.to_thread(_account_models))
    capabilities = release.to_harness_capabilities().model_copy(
        update={"models": models, "modes": CLAUDE_MODES, "efforts": _EFFORTS}
    )
    validate_effort(config, capabilities)
    return capabilities, release


async def _discover_models(
    sdk: Any, working_directory: str, cli_path: str | None
) -> tuple[tuple[HarnessModelInfo, ...], frozenset[str]]:
    """The models the CLI offers, and the model ids its aliases resolve to."""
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
    resolved_ids: set[str] = set()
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
        resolved = model.get("resolvedModel")
        models.append(
            HarnessModelInfo(
                id=model_id,
                label=_model_label(
                    display_name if isinstance(display_name, str) else None,
                    description if isinstance(description, str) else None,
                ),
            )
        )
        if isinstance(resolved, str) and resolved:
            resolved_ids.add(resolved)
    return tuple(models), frozenset(resolved_ids)


def _with_account_models(
    models: tuple[HarnessModelInfo, ...],
    resolved_ids: frozenset[str],
    account: tuple[HarnessModelInfo, ...],
) -> tuple[HarnessModelInfo, ...]:
    """The CLI's models, then the account's models the CLI names neither by
    id nor through an alias that resolves to them."""
    named = resolved_ids | {model.id.removesuffix("[1m]") for model in models}
    return models + tuple(model for model in account if model.id not in named)


def _account_models() -> tuple[HarnessModelInfo, ...]:
    """The models the CLI's credential may use, from the Models API.

    The CLI lists the account's newer models (claude-fable-5-2, say) only from
    the served model catalog, which a sandbox never reaches: it is behind a
    remote feature flag and needs the login's organization. The Models API
    names them; any session model is passed to the CLI as is. Best effort: on
    any failure the CLI's own list stands."""
    headers = _models_api_headers()
    if headers is None:
        return ()
    base = os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
    request = urllib.request.Request(
        f"{base.rstrip('/')}/v1/models?limit=1000",
        headers={"anthropic-version": "2023-06-01", **headers},
    )
    try:
        with urllib.request.urlopen(request, timeout=_MODELS_API_TIMEOUT) as response:
            body = json.load(response)
    except (OSError, ValueError) as exc:
        logger.info("Claude Models API unavailable: %s", type(exc).__name__)
        return ()
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        return ()
    models: list[HarnessModelInfo] = []
    for raw in cast(list[object], data):
        if not isinstance(raw, dict):
            continue
        entry = cast(dict[object, object], raw)
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        name = entry.get("display_name")
        label = name.removeprefix("Claude ") if isinstance(name, str) and name else None
        models.append(HarnessModelInfo(id=model_id, label=label))
    return tuple(models)


def _models_api_headers() -> dict[str, str] | None:
    """The CLI's own credential: its API key, else its claude.ai login."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if api_key:
        return {"x-api-key": api_key}
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    try:
        login = json.loads((Path(config_dir) / ".credentials.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    oauth = login.get("claudeAiOauth") if isinstance(login, dict) else None
    token = oauth.get("accessToken") if isinstance(oauth, dict) else None
    if not isinstance(token, str) or not token:
        return None
    return {"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"}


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
