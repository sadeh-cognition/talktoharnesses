"""Grok version probe against the packaged compatibility source."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModelInfo,
)

from tth_grok.acp.connection import AcpConnection
from tth_grok.acp.protocol import grok_acp_protocol
from tth_grok.harness.argv import build_grok_argv
from tth_grok.harness.compatibility import (
    GrokReleaseRecord,
    load_grok_compatibility,
    match_release,
)
from tth_grok.harness.control import initialize_grok
from tth_grok.runtime.spec import ProcessSpec
from tth_grok.runtime.supervisor import ProcessSupervisor
from tth_grok.shared.compatibility import assert_supported_platform
from tth_grok.shared.effort import validate_effort
from tth_grok.shared.model_discovery import run_model_command
from tth_grok.shared.paths import naming_executable, resolve_kind_executable


@dataclass(frozen=True, slots=True)
class _InitializeProbe:
    load_session: bool
    models: dict[str, HarnessModelInfo] = field(default_factory=dict)
    default_efforts: tuple[HarnessEffortInfo, ...] | None = None


async def probe_grok(config: HarnessConfiguration) -> tuple[HarnessCapabilities, GrokReleaseRecord]:
    """Run ``grok --version``, match compatibility, return capabilities + release."""
    # Before looking for the CLI: installing it would not help on this platform.
    assert_supported_platform(
        sys.platform, load_grok_compatibility().floor.platforms, harness_label="grok"
    )
    executable = resolve_kind_executable(config.kind)
    with naming_executable(config.kind):
        proc = await asyncio.create_subprocess_exec(
            str(executable),
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    stdout_b, stderr_b = await proc.communicate()
    if proc.returncode not in (0, None):
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "grok --version failed",
            details={
                "reason": "version_command_failed",
                "harness": config.kind.value,
                "returncode": proc.returncode,
                "stderr": stderr_b.decode("utf-8", errors="replace")[:500],
            },
        )
    version_stdout = stdout_b.decode("utf-8", errors="replace")
    release = match_release(version_stdout)
    models = _parse_models(
        await run_model_command(
            executable,
            "models",
            kind=config.kind,
            working_directory=config.working_directory,
        )
    )
    capabilities = release.to_harness_capabilities()
    init_probe = await _probe_initialize(executable, config, release, capabilities)
    models = tuple(init_probe.models.get(model.id, model) for model in models)
    capabilities = capabilities.model_copy(
        update={
            "models": models,
            "supports_resume": init_probe.load_session,
            "efforts": (
                init_probe.default_efforts
                if init_probe.default_efforts is not None
                else capabilities.efforts
            ),
        }
    )
    validate_effort(config, capabilities)
    return capabilities, release


async def _probe_initialize(
    executable: Path,
    config: HarnessConfiguration,
    release: GrokReleaseRecord,
    capabilities: HarnessCapabilities,
) -> _InitializeProbe:
    supervisor = ProcessSupervisor()
    launch = supervisor.build_launch_snapshot(
        executable_path=str(executable),
        working_directory=config.working_directory,
        workspace_roots=config.workspace_roots,
        capabilities=capabilities,
        model=None,
        mode=None,
        adapter_version="grok-capability-probe",
    )
    handle = await supervisor.spawn(
        ProcessSpec(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            process_id=uuid4(),
            launch=launch,
            argv=build_grok_argv(),
        )
    )
    connection = AcpConnection(handle, protocol=grok_acp_protocol())

    async def ignore_session_update(_notification: object) -> None:
        return None

    connection.set_session_update_handler(ignore_session_update)
    try:
        await connection.start()
        init_result = await initialize_grok(connection, release)
        return _parse_initialize_result(init_result)
    finally:
        with contextlib.suppress(Exception):
            await connection.close()
        with contextlib.suppress(Exception):
            await handle.close()


def _as_dict(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in cast(dict[object, object], value).items()}


def _nonempty_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _parse_initialize_result(init_result: Mapping[str, Any]) -> _InitializeProbe:
    """Read session loading, per-model metadata, and default efforts from ``initialize``."""
    load_session = _as_dict(init_result.get("agentCapabilities")).get("loadSession") is True
    model_state = _as_dict(_as_dict(init_result.get("_meta")).get("modelState"))
    available = model_state.get("availableModels")
    if not isinstance(available, list):
        return _InitializeProbe(load_session=load_session)
    models: dict[str, HarnessModelInfo] = {}
    for entry in cast(list[object], available):
        item = _as_dict(entry)
        model_id = _nonempty_str(item.get("modelId"))
        if model_id is None:
            continue
        models[model_id] = HarnessModelInfo(
            id=model_id,
            label=_nonempty_str(item.get("name")),
            efforts=_parse_model_efforts(item.get("_meta")),
        )
    current_id = _nonempty_str(model_state.get("currentModelId"))
    default_efforts: tuple[HarnessEffortInfo, ...] | None = None
    if current_id is not None and current_id in models:
        default_efforts = models[current_id].efforts
    if default_efforts is None:
        default_efforts = next((m.efforts for m in models.values() if m.efforts), None)
    return _InitializeProbe(
        load_session=load_session,
        models=models,
        default_efforts=default_efforts,
    )


def _parse_model_efforts(meta: object) -> tuple[HarnessEffortInfo, ...] | None:
    meta_map = _as_dict(meta)
    if not meta_map:
        return None
    if meta_map.get("supportsReasoningEffort") is False:
        return ()
    raw_efforts = meta_map.get("reasoningEfforts")
    if not isinstance(raw_efforts, list):
        return None
    parsed: list[HarnessEffortInfo] = []
    seen: set[str] = set()
    for entry in cast(list[object], raw_efforts):
        item = _as_dict(entry)
        effort_id = _nonempty_str(item.get("id")) or _nonempty_str(item.get("value"))
        if effort_id is None or effort_id in seen:
            continue
        seen.add(effort_id)
        label = _nonempty_str(item.get("label")) or effort_id.title()
        parsed.append(HarnessEffortInfo(id=effort_id, label=label))
    return tuple(parsed) if parsed else None


def _parse_models(output: str) -> tuple[HarnessModelInfo, ...]:
    _, separator, rows = output.partition("Available models:")
    if not separator:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "malformed Grok model list",
        )
    models: list[HarnessModelInfo] = []
    for raw_line in rows.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith(("* ", "- ")):
            break
        model_id = line[2:].removesuffix(" (default)").strip()
        if not model_id or any(char.isspace() for char in model_id):
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed Grok model list",
            )
        models.append(HarnessModelInfo(id=model_id))
    if not models:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Grok advertised no models",
        )
    return tuple(models)
