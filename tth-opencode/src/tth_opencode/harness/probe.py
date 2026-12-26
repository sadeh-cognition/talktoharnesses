"""OpenCode version probe against the packaged compatibility source."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from pydantic import TypeAdapter
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModeInfo,
    HarnessModelInfo,
    HarnessProviderInfo,
)

from tth_opencode.harness.compatibility import (
    OpenCodeReleaseRecord,
    load_opencode_compatibility,
    match_release,
)
from tth_opencode.harness.permissions import AgentRules, PermissionRule
from tth_opencode.shared.compatibility import assert_supported_platform
from tth_opencode.shared.effort import validate_effort
from tth_opencode.shared.model_discovery import run_model_command
from tth_opencode.shared.paths import (
    naming_executable,
    resolve_directory,
    resolve_kind_executable,
)

logger = logging.getLogger(__name__)

# ``opencode agent list`` prints ``name (mode)`` at column 0, then that agent's
# permission ruleset as indented JSON.
_AGENT_HEADER = re.compile(r"(?P<name>\S+) \((?P<mode>primary|subagent|all)\)")
_RULESET = TypeAdapter(tuple[PermissionRule, ...])


_ProjectMetadata = tuple[tuple[HarnessModeInfo, ...], AgentRules, Mapping[str, str]]

# Provider names parsed from OpenCode's model catalog (~6 MB of JSON), per path
# with the (mtime_ns, size) they were parsed at, so it is parsed only when it changes.
_catalog_cache: dict[Path, tuple[tuple[int, int], Mapping[str, str]]] = {}
# A running ``opencode serve`` rewrites the catalog in place; a read that sees
# a partial file waits this long and reads once more.
_CATALOG_RETRY_SECONDS = 0.1

# Modes that select OpenCode's own default primary agent: send no ``agent``.
_DEFAULT_MODES = frozenset({"", "default"})


def reset_probe_cache_for_tests() -> None:
    _catalog_cache.clear()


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
) -> tuple[HarnessCapabilities, OpenCodeReleaseRecord, AgentRules]:
    # Before looking for the CLI: installing it would not help on this platform.
    assert_supported_platform(
        sys.platform, load_opencode_compatibility().floor.platforms, harness_label="opencode"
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
            "opencode --version failed",
            details={
                "reason": "version_command_failed",
                "harness": config.kind.value,
                "returncode": proc.returncode,
                "stderr": stderr_b.decode("utf-8", errors="replace")[:500],
            },
        )
    version_stdout = stdout_b.decode("utf-8", errors="replace")
    release = match_release(version_stdout)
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
        kind=config.kind,
        working_directory=config.working_directory,
    )
    models = _parse_models(output)
    modes, agent_rules, configured_names = await _project_metadata(
        executable, working_directory=config.working_directory
    )
    require_advertised_mode(config.mode, modes)
    # OpenCode names a provider from its config, else from the catalog.
    names = {**await _catalog_provider_names(config.working_directory), **configured_names}
    capabilities = release.to_harness_capabilities(
        models=models, modes=modes, providers=_model_providers(models, names)
    )
    validate_effort(config, capabilities)
    return capabilities, release, agent_rules


async def _project_metadata(executable: Path, *, working_directory: str) -> _ProjectMetadata:
    """The selectable agents, every agent's permission rules, and the provider
    names the project's config sets."""
    # The model list has created OpenCode's database, so these two can run together.
    agents, configured_names = await asyncio.gather(
        run_model_command(
            executable,
            "agent",
            "list",
            kind=HarnessKind.OPENCODE,
            working_directory=working_directory,
        ),
        _configured_provider_names(executable, working_directory=working_directory),
    )
    modes, agent_rules = _parse_agents(agents)
    return modes, agent_rules, configured_names


async def _configured_provider_names(executable: Path, *, working_directory: str) -> dict[str, str]:
    """Provider names from the config OpenCode resolves for the project.

    ``opencode debug config`` prints the config merged from every source,
    including ``provider.<id>.name`` for a provider only config defines or
    one it renames. Names are only labels, so a config it cannot print
    leaves them to the catalog.
    """
    try:
        output = await run_model_command(
            executable,
            "debug",
            "config",
            kind=HarnessKind.OPENCODE,
            working_directory=working_directory,
        )
        config: object = json.loads(output)
    except (DomainError, ValueError) as exc:
        logger.warning(
            "opencode debug config unreadable; naming providers from the catalog: %s", exc
        )
        return {}
    section = (
        cast(dict[object, object], config).get("provider") if isinstance(config, dict) else None
    )
    return _provider_names(section)


# OpenCode's own hidden primary agents (1.18.30): it runs them itself for
# compaction, summaries and titles; they are not modes a user picks.
_HIDDEN_AGENTS = frozenset({"compaction", "summary", "title"})


def _parse_agents(output: str) -> tuple[tuple[HarnessModeInfo, ...], AgentRules]:
    """Parse ``opencode agent list`` in one sequential pass.

    Returns selectable primary/all modes (excluding known hidden agents) and
    every agent's permission ruleset (hidden agents and subagents included).
    Fails closed when the output is empty, malformed, or contains unexpected text.
    """
    decoder = json.JSONDecoder()
    modes: list[HarnessModeInfo] = []
    agents: dict[str, tuple[PermissionRule, ...]] = {}
    index = 0
    length = len(output)
    while index < length:
        while index < length and output[index].isspace():
            index += 1
        if index >= length:
            break
        line_end = output.find("\n", index)
        if line_end < 0:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed OpenCode agent list",
            )
        header = output[index:line_end].rstrip(" \t\r")
        match = _AGENT_HEADER.fullmatch(header)
        if match is None:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed OpenCode agent list",
            )
        name = match["name"]
        mode = match["mode"]
        index = line_end + 1
        while index < length and output[index].isspace():
            index += 1
        if not output.startswith("[", index):
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed OpenCode agent list",
                details={"agent": name},
            )
        try:
            rules, index = decoder.raw_decode(output, index)
            agents[name] = _RULESET.validate_python(rules)
        except ValueError as exc:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "malformed OpenCode agent list",
                details={"agent": name},
            ) from exc
        if mode != "subagent" and name not in _HIDDEN_AGENTS:
            modes.append(HarnessModeInfo(id=name))
    if not agents:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "OpenCode advertised no agents",
        )
    return tuple(modes), agents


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
        model_provider, _, model_name = model_id.partition("/")
        if any(char.isspace() for char in model_id) or not model_provider or not model_name:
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
        provider = values.get("providerID")
        models.append(
            HarnessModelInfo(
                id=model_id,
                label=label if isinstance(label, str) and label else None,
                efforts=tuple(efforts),
                provider=provider if isinstance(provider, str) and provider else model_provider,
            )
        )
    if not models:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "OpenCode advertised no models",
        )
    return tuple(models)


async def _catalog_provider_names(working_directory: str) -> Mapping[str, str]:
    """Provider display names from the catalog OpenCode lists its models from.

    Without a readable catalog file, as when OpenCode lists the catalog
    bundled in the CLI, the providers config does not name go unnamed.
    """
    path = _catalog_path(working_directory)
    if path is None:
        return {}
    return await asyncio.to_thread(_read_catalog_names, path)


def _catalog_path(working_directory: str) -> Path | None:
    """The catalog file, resolved the way OpenCode 1.18.19 resolves it.

    OpenCode reads ``OPENCODE_MODELS_PATH`` whenever it is set (an empty one
    reads nothing, so the bundled catalog is listed), else ``models.json`` in
    its cache directory, which the probe's ``--refresh`` has just written. It
    runs in the working directory, so a relative path resolves there.
    """
    cwd = resolve_directory(working_directory, error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND)
    pinned = os.environ.get("OPENCODE_MODELS_PATH")
    if pinned is not None:
        return cwd / pinned if pinned else None
    cache = os.environ.get("XDG_CACHE_HOME")
    if not cache:
        # ``expanduser`` returns ``~`` unchanged, never raises, without a home.
        home = os.path.expanduser("~")
        if home == "~":
            return None
        cache = os.path.join(home, ".cache")
    return cwd / cache / "opencode" / "models.json"


def _read_catalog_names(path: Path) -> Mapping[str, str]:
    """Parse the catalog's provider names unless the file is unchanged since the last parse.

    A read that fails twice keeps the names last parsed from the path.
    """
    cached = _catalog_cache.get(path)
    for attempt in range(2):
        try:
            stat = path.stat()
            if cached is not None and cached[0] == (stat.st_mtime_ns, stat.st_size):
                return cached[1]
            catalog: object = json.loads(path.read_bytes())
        except FileNotFoundError:
            logger.info("no OpenCode model catalog at %s; providers go unnamed", path)
            return {}
        except (OSError, ValueError) as exc:
            if attempt == 0:
                time.sleep(_CATALOG_RETRY_SECONDS)
                continue
            logger.warning("OpenCode model catalog %s unreadable: %s", path, exc)
            return cached[1] if cached is not None else {}
        names = _provider_names(catalog)
        _catalog_cache[path] = ((stat.st_mtime_ns, stat.st_size), names)
        return names
    return {}


def _provider_names(providers: object) -> dict[str, str]:
    """The ``name`` of each entry of a provider id -> provider object mapping."""
    if not isinstance(providers, dict):
        return {}
    names: dict[str, str] = {}
    for provider_id, entry in cast(dict[object, object], providers).items():
        name = cast(dict[object, object], entry).get("name") if isinstance(entry, dict) else None
        if isinstance(provider_id, str) and provider_id and isinstance(name, str) and name:
            names[provider_id] = name
    return names


def _model_providers(
    models: tuple[HarnessModelInfo, ...], names: Mapping[str, str]
) -> tuple[HarnessProviderInfo, ...]:
    """The providers the models name, in the order the model list first names them.

    A provider neither config nor the catalog names keeps its id without a label.
    """
    ids = dict.fromkeys(model.provider for model in models if model.provider is not None)
    return tuple(HarnessProviderInfo(id=item, label=names.get(item)) for item in ids)
