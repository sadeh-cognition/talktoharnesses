"""OpenCode version probe against the packaged compatibility source."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import cast

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModeInfo,
    HarnessModelInfo,
)

from tth_opencode.harness.compatibility import (
    OpenCodeReleaseRecord,
    match_release,
)
from tth_opencode.shared.effort import validate_effort
from tth_opencode.shared.model_discovery import run_model_command
from tth_opencode.shared.paths import resolve_kind_executable

# ``opencode agent list`` prints ``name (mode)`` at column 0, then that agent's
# permission ruleset as indented JSON.
_AGENT_HEADER = re.compile(r"(?P<name>\S+) \((?P<mode>primary|subagent|all)\)")


# A session start probes twice, and ``opencode agent list`` is a whole CLI
# process (~1-2s). Remember the agents briefly per executable build and working
# directory (project config can add agents); the TTL bounds how long an edited
# agent config goes unseen.
_AGENT_CACHE_TTL_SECONDS = 60.0
_agent_cache: dict[tuple[str, int, int, str], tuple[float, tuple[HarnessModeInfo, ...]]] = {}

# Modes that select OpenCode's own default primary agent: send no ``agent``.
_DEFAULT_MODES = frozenset({"", "default"})


def reset_probe_cache_for_tests() -> None:
    _agent_cache.clear()


def _cache_key(executable: Path, working_directory: str) -> tuple[str, int, int, str] | None:
    try:
        stat = os.stat(executable)
    except OSError:
        # Let the CLI invocation report a missing executable.
        return None
    return (str(executable), stat.st_mtime_ns, stat.st_size, working_directory)


def opencode_agent(mode: str | None) -> str | None:
    """The agent a configured mode selects; None means OpenCode's default primary agent."""
    return None if mode is None or mode in _DEFAULT_MODES else mode


def require_advertised_mode(mode: str | None, modes: tuple[HarnessModeInfo, ...]) -> None:
    """Reject a mode the probe did not list as a primary agent."""
    agent = opencode_agent(mode)
    if agent is not None and modes and all(info.id != agent for info in modes):
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "opencode has no primary agent for the configured mode",
            details={"mode": mode},
        )


async def probe_opencode(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, OpenCodeReleaseRecord]:
    executable = resolve_kind_executable(config.kind)
    try:
        proc = await asyncio.create_subprocess_exec(
            str(executable),
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            f"failed to execute opencode: {exc}",
            details={"executable": str(executable)},
        ) from exc
    stdout_b, stderr_b = await proc.communicate()
    if proc.returncode not in (0, None):
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "opencode --version failed",
            details={
                "returncode": proc.returncode,
                "stderr": stderr_b.decode("utf-8", errors="replace")[:500],
            },
        )
    version_stdout = stdout_b.decode("utf-8", errors="replace")
    release = match_release(version_stdout, platform=sys.platform)
    # The probe runs before ``opencode serve`` is spawned, so the agent list
    # comes from the CLI. Not concurrently with the model list: on a fresh
    # home both would create OpenCode's database and one fails mid-migration.
    # Without --refresh, a fresh home (every new sandbox) lists the catalog
    # bundled in the CLI and fetches the live one only for later calls, so the
    # probe advertised models (1.18.19: deepseek-v4-flash) its turns no longer
    # know. A refresh that fails still lists the bundled catalog.
    output = await run_model_command(
        executable,
        "models",
        "--verbose",
        "--refresh",
        provider="OpenCode",
        working_directory=config.working_directory,
    )
    models = _parse_models(output)
    modes = await _agent_modes(executable, working_directory=config.working_directory)
    require_advertised_mode(config.mode, modes)
    capabilities = release.to_harness_capabilities().model_copy(
        update={"models": models, "modes": modes}
    )
    validate_effort(config, capabilities)
    return capabilities, release


async def _agent_modes(executable: Path, *, working_directory: str) -> tuple[HarnessModeInfo, ...]:
    key = _cache_key(executable, working_directory)
    cached = _agent_cache.get(key) if key is not None else None
    if cached is not None and time.monotonic() - cached[0] < _AGENT_CACHE_TTL_SECONDS:
        return cached[1]
    output = await run_model_command(
        executable,
        "agent",
        "list",
        provider="OpenCode",
        working_directory=working_directory,
    )
    modes = _parse_agent_modes(output)
    if key is not None:
        _agent_cache[key] = (time.monotonic(), modes)
    return modes


# OpenCode's own hidden primary agents (1.18.30): it runs them itself for
# compaction, summaries and titles; they are not modes a user picks.
_HIDDEN_AGENTS = frozenset({"compaction", "summary", "title"})


def _parse_agent_modes(output: str) -> tuple[HarnessModeInfo, ...]:
    """Agents a prompt can select: ``primary`` and ``all``, never subagent-only.

    The CLI does not print OpenCode's ``hidden`` flag, so its known hidden
    agents are left out by name.
    """
    modes: list[HarnessModeInfo] = []
    for line in output.splitlines():
        match = _AGENT_HEADER.fullmatch(line)
        if (
            match is not None
            and match["mode"] != "subagent"
            and match["name"] not in _HIDDEN_AGENTS
        ):
            modes.append(HarnessModeInfo(id=match["name"]))
    return tuple(modes)


def _parse_models(output: str) -> tuple[HarnessModelInfo, ...]:
    decoder = json.JSONDecoder()
    models: list[HarnessModelInfo] = []
    index = 0
    while index < len(output):
        while index < len(output) and output[index].isspace():
            index += 1
        if index >= len(output):
            break
        line_end = output.find("\n", index)
        if line_end < 0:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed OpenCode verbose model list",
            )
        model_id = output[index:line_end].strip()
        if any(char.isspace() for char in model_id) or "/" not in model_id:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed OpenCode verbose model list",
            )
        index = line_end + 1
        while index < len(output) and output[index].isspace():
            index += 1
        try:
            metadata, index = decoder.raw_decode(output, index)
        except (json.JSONDecodeError, TypeError) as exc:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed OpenCode verbose model metadata",
            ) from exc
        if not isinstance(metadata, dict):
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed OpenCode verbose model metadata",
            )
        values = cast(dict[object, object], metadata)
        variants = values.get("variants")
        if variants is None:
            variants = dict[object, object]()
        if not isinstance(variants, dict):
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed OpenCode model variants",
            )
        efforts: list[HarnessEffortInfo] = []
        for value in cast(dict[object, object], variants):
            if not isinstance(value, str) or not value:
                raise DomainError(
                    ErrorCode.PROVIDER_INCOMPATIBLE,
                    "malformed OpenCode model variant",
                )
            efforts.append(HarnessEffortInfo(id=value, label=value.title()))
        label = values.get("name")
        models.append(
            HarnessModelInfo(
                id=model_id,
                label=label if isinstance(label, str) and label else None,
                efforts=tuple(efforts),
            )
        )
    if not models:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "OpenCode advertised no models",
        )
    return tuple(models)
