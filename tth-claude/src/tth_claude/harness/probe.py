"""Claude Agent SDK probe against the packaged compatibility source."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import urllib.request
from typing import Any, Literal, cast

from tth_types.enums import ErrorCode, HarnessKind, IncompatibleReason
from tth_types.errors import DomainError, incompatible, process_limit_error, process_limit_reached
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModeInfo,
    HarnessModelInfo,
)
from tth_types.offered_settings import validate_effort

from tth_claude.harness.compatibility import (
    ClaudeReleaseRecord,
    load_claude_compatibility,
    match_release,
)
from tth_claude.shared.compatibility import assert_supported_platform, version_unreadable
from tth_claude.shared.sdk import sdk_missing

# The CLI names an account's newer models (claude-fable-5-2) only from the
# catalog its organization is served, and in a home it has not run in before
# it takes three sessions to get there: the first reads the login's account,
# the next reads that account's feature flags (the first read them too, but
# before it knew the account, and was told the catalog is off), and only the
# one after that reads the catalog, within its own start-up. The first two do
# their reading in the background, so discoveries that close the CLI at once
# never finish it, and list just the built-in aliases for good. Hence this
# process's first probe runs that many sessions first, each kept open this
# long. In a sandbox 0.5 s was too short and 1 s enough (2026-11-10, CLI
# 2.1.316).
_ACCOUNT_READ_SESSIONS = 2
_ACCOUNT_READ_SECONDS = 2.0
# How many more probes of this process run them. A list that names a catalog
# model ends them. One that names none costs one: either the reads took longer
# than the sessions were kept open, and the next probe's sessions give them
# more time, or the account's flags leave the catalog off, and it stops paying
# for them. Nothing the CLI reports tells those two apart, nor a home it
# already knows from a new one, which costs them once more per process.
_ACCOUNT_READ_ATTEMPTS = 3
_account_read_attempts = _ACCOUNT_READ_ATTEMPTS
# One probe at a time runs them: the probes a new process receives together
# wait for the first one's sessions instead of each running its own in the
# same home.
_account_read_lock = asyncio.Lock()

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
        raise sdk_missing(HarnessKind.CLAUDE) from exc
    return claude_agent_sdk


def _bundled_cli_version() -> str:
    try:
        from claude_agent_sdk._cli_version import __cli_version__

        return str(__cli_version__)
    except Exception as exc:  # noqa: BLE001
        raise version_unreadable(HarnessKind.CLAUDE, f"no bundled CLI version: {exc}") from exc


async def probe_claude(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, ClaudeReleaseRecord]:
    """Match installed SDK + CLI identity to a compatibility release."""
    # Before importing the SDK: installing it would not help on this platform.
    assert_supported_platform(
        sys.platform, load_claude_compatibility().floor.platforms, kind=HarnessKind.CLAUDE
    )
    sdk = _import_claude_sdk()
    sdk_version = str(getattr(sdk, "__version__", "") or "")
    if not sdk_version:
        raise version_unreadable(HarnessKind.CLAUDE, sdk_version)
    cli_source: Literal["bundled", "explicit"] = "bundled"
    cli_version = _bundled_cli_version()
    release = match_release(
        sdk_version=sdk_version,
        cli_version=cli_version,
        cli_source=cli_source,
    )
    models = await _account_models(sdk, config.working_directory)
    capabilities = release.to_harness_capabilities().model_copy(
        update={"models": models, "modes": CLAUDE_MODES, "efforts": _EFFORTS}
    )
    validate_effort(config, capabilities)
    return capabilities, release


async def _account_models(sdk: Any, working_directory: str) -> tuple[HarnessModelInfo, ...]:
    """The models the CLI offers once it has had the sessions it needs to read
    its account's catalog (see ``_ACCOUNT_READ_SESSIONS``): this process's
    first probe runs them and throws their lists away, and so does a later one
    while no list has named a catalog model (see ``_ACCOUNT_READ_ATTEMPTS``).
    Other probes are one short session.

    An API key has no organization and so no catalog: the CLI's list is one
    session's, followed by the key's models the CLI does not name."""
    global _account_read_attempts
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if api_key:
        models, resolved = await _discover_models(sdk, working_directory, None)
        return _with_api_key_models(
            models, resolved, await asyncio.to_thread(_api_key_models, api_key)
        )
    attempts = _account_read_attempts
    if attempts:
        async with _account_read_lock:
            # Unchanged: no other probe ran the sessions while this one waited.
            if _account_read_attempts == attempts:
                for _ in range(_ACCOUNT_READ_SESSIONS):
                    await _discover_models(
                        sdk, working_directory, None, keep_running=_ACCOUNT_READ_SECONDS
                    )
                models, _ = await _discover_models(sdk, working_directory, None)
                _account_read_attempts = 0 if _names_catalog_model(models) else attempts - 1
                return models
    models, _ = await _discover_models(sdk, working_directory, None)
    return models


def _names_catalog_model(models: tuple[HarnessModelInfo, ...]) -> bool:
    """Whether the CLI read its account's catalog: its built-in models are
    aliases (``default``, ``opus``, ``sonnet[1m]``), and only a served catalog
    names a model by its id."""
    return any(model.id.startswith("claude-") for model in models)


async def _discover_models(
    sdk: Any, working_directory: str, cli_path: str | None, *, keep_running: float = 0.0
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
            if keep_running > 0:
                await asyncio.sleep(keep_running)
    except Exception as exc:  # noqa: BLE001
        message = f"Claude model discovery failed: {type(exc).__name__}: {exc}"
        if process_limit_reached(exc):
            raise process_limit_error(HarnessKind.CLAUDE, message) from exc
        raise incompatible(
            HarnessKind.CLAUDE, IncompatibleReason.MODEL_DISCOVERY_FAILED, message
        ) from exc
    raw_models = (
        cast(dict[object, object], server_info).get("models")
        if isinstance(server_info, dict)
        else None
    )
    if not isinstance(raw_models, list) or not raw_models:
        raise incompatible(
            HarnessKind.CLAUDE,
            IncompatibleReason.MODEL_DISCOVERY_FAILED,
            "Claude advertised no models",
        )
    models: list[HarnessModelInfo] = []
    # The listed model each entry resolves to, by position in ``models``.
    resolved: list[str | None] = []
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
        target = model.get("resolvedModel")
        resolved.append(target if isinstance(target, str) and target != model_id else None)
    return tuple(_with_resolved_labels(models, resolved)), frozenset(filter(None, resolved))


def _with_resolved_labels(
    models: list[HarnessModelInfo], resolved: list[str | None]
) -> list[HarnessModelInfo]:
    """Name the listed model an alias resolves to in the alias's label.

    A served catalog describes ``default`` by that model's name alone
    ("Fable 5.2"), which ``_model_label`` does not read as a version."""
    labels = {model.id: model.label for model in models}
    named: list[HarnessModelInfo] = []
    for model, target in zip(models, resolved, strict=True):
        target_label = labels.get(target) if target else None
        if model.label and target_label and target_label not in model.label:
            model = model.model_copy(update={"label": f"{model.label} · {target_label}"})
        named.append(model)
    return named


def _with_api_key_models(
    models: tuple[HarnessModelInfo, ...],
    resolved_ids: frozenset[str],
    api_key_models: tuple[HarnessModelInfo, ...],
) -> tuple[HarnessModelInfo, ...]:
    """The CLI's models, then the API key's models the CLI names neither by
    id nor through an alias that resolves to them."""
    named = resolved_ids | {model.id.removesuffix("[1m]") for model in models}
    return models + tuple(model for model in api_key_models if model.id not in named)


def _api_key_models(api_key: str) -> tuple[HarnessModelInfo, ...]:
    """The models an API key may use, from the Models API (a gateway route).

    The CLI on an API key lists only its built-in aliases, so the account's
    newer models (claude-fable-5-2, say) are named here; any session model is
    passed to the CLI as is. Best effort: on any failure the CLI's own list
    stands."""
    base = os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
    request = urllib.request.Request(
        f"{base.rstrip('/')}/v1/models?limit=1000",
        headers={"anthropic-version": "2023-06-01", "x-api-key": api_key},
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
