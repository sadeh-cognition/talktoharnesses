"""agy version probe plus ACP model and thinking-level discovery."""

from __future__ import annotations

import asyncio
import contextlib
import re
import sys
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from uuid import uuid4

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModeInfo,
    HarnessModelInfo,
)

from tth_antigravity.acp.connection import AcpConnection
from tth_antigravity.acp.protocol import antigravity_acp_protocol
from tth_antigravity.acp.schemas.antigravity_ext import (
    AntigravitySelectConfigOption,
    parse_antigravity_config_options,
)
from tth_antigravity.harness.argv import build_antigravity_argv
from tth_antigravity.harness.compatibility import (
    AntigravityReleaseRecord,
    load_antigravity_compatibility,
    match_release,
)
from tth_antigravity.harness.control import (
    auth_methods,
    close_session,
    find_config_option,
    initialize_antigravity,
    request_with_authentication,
    require_model_option,
    require_session_id,
    set_config_option,
    supports_resume_session,
    thought_level_option,
)
from tth_antigravity.runtime.handle import ProcessHandle
from tth_antigravity.runtime.spec import ProcessSpec
from tth_antigravity.runtime.supervisor import ProcessSupervisor
from tth_antigravity.shared.compatibility import assert_supported_platform
from tth_antigravity.shared.effort import validate_effort
from tth_antigravity.shared.paths import naming_executable, resolve_kind_executable

# The proxy treats these as "the kind's own mode": leave agy's session alone.
_DEFAULT_MODES = frozenset({"", "default"})


def requested_antigravity_mode(mode: str | None) -> str | None:
    """Return the agy mode to set, or None to keep the session's default."""
    if mode is None or mode in _DEFAULT_MODES:
        return None
    return mode


@dataclass(frozen=True, slots=True)
class _Discovery:
    models: tuple[HarnessModelInfo, ...]
    efforts: tuple[HarnessEffortInfo, ...]
    modes: tuple[HarnessModeInfo, ...]
    resume_session: bool


_CacheKey = tuple[str, str, str]
_CACHE: dict[_CacheKey, _Discovery] = {}
_IN_FLIGHT: dict[tuple[asyncio.AbstractEventLoop, _CacheKey], asyncio.Task[_Discovery]] = {}
_SUPERVISORS: dict[asyncio.AbstractEventLoop, ProcessSupervisor] = {}
_SHUTDOWNS: dict[asyncio.AbstractEventLoop, asyncio.Task[None]] = {}
_DISCOVERY_TIMEOUT = 45.0
_CLEANUP_TIMEOUT = 2.0
_PROCESS_CLOSE_TIMEOUT = 5.0


async def probe_antigravity(
    config: HarnessConfiguration,
) -> tuple[HarnessCapabilities, AntigravityReleaseRecord]:
    """Run ``agy --version``, match compatibility, discover models over ACP."""
    # Before looking for the CLI: installing it would not help on this platform.
    assert_supported_platform(
        sys.platform, load_antigravity_compatibility().floor.platforms, harness_label="antigravity"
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
            "agy --version failed",
            details={
                "reason": "version_command_failed",
                "harness": config.kind.value,
                "returncode": proc.returncode,
                "stderr": stderr_b.decode("utf-8", errors="replace")[:500],
            },
        )
    release = match_release(stdout_b.decode("utf-8", errors="replace"))
    capabilities = release.to_harness_capabilities()
    discovery = await _cached_discovery(
        (str(executable), release.id, config.working_directory),
        executable,
        config,
        release,
        capabilities,
    )
    capabilities = capabilities.model_copy(
        update={
            "models": discovery.models,
            "modes": discovery.modes,
            "efforts": discovery.efforts,
            "supports_resume": capabilities.supports_resume and discovery.resume_session,
        }
    )
    validate_effort(config, capabilities)
    requested_mode = requested_antigravity_mode(config.mode)
    if requested_mode is not None and all(mode.id != requested_mode for mode in discovery.modes):
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Antigravity mode is not advertised",
            details={"mode": config.mode, "advertised_modes": [m.id for m in discovery.modes]},
        )
    if config.model is not None and all(model.id != config.model for model in discovery.models):
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Antigravity model is not advertised",
            details={"model": config.model, "advertised_models": [m.id for m in discovery.models]},
        )
    return capabilities, release


async def _cached_discovery(
    cache_key: _CacheKey,
    executable: Path,
    config: HarnessConfiguration,
    release: AntigravityReleaseRecord,
    capabilities: HarnessCapabilities,
) -> _Discovery:
    cached = _CACHE.get(cache_key)
    if cached is not None:
        return cached
    loop = asyncio.get_running_loop()
    shutdown = _SHUTDOWNS.get(loop)
    if shutdown is not None and not shutdown.done():
        raise DomainError(ErrorCode.INVALID_STATE, "discovery is shutting down")
    in_flight_key = (loop, cache_key)
    task = _IN_FLIGHT.get(in_flight_key)
    if task is None:
        task = asyncio.create_task(
            _discover_with_deadline(executable, config, release, capabilities),
            name="antigravity-model-discovery",
        )
        _IN_FLIGHT[in_flight_key] = task
        task.add_done_callback(partial(_finish_discovery, cache_key, in_flight_key))
    result = await asyncio.shield(task)
    _CACHE[cache_key] = result
    return result


async def shutdown_discovery() -> None:
    """The split lifespan owns and drains this event loop's shared discoveries."""
    loop = asyncio.get_running_loop()
    shutdown = _SHUTDOWNS.get(loop)
    if shutdown is None:
        shutdown = asyncio.create_task(_drain_discovery(loop), name="discovery-shutdown")
        _SHUTDOWNS[loop] = shutdown
    cancelled = False
    try:
        while not shutdown.done():
            try:
                await asyncio.shield(shutdown)
            except asyncio.CancelledError:
                cancelled = True
        shutdown.result()
    finally:
        if _SHUTDOWNS.get(loop) is shutdown and shutdown.done():
            del _SHUTDOWNS[loop]
    if cancelled:
        raise asyncio.CancelledError


async def _drain_discovery(loop: asyncio.AbstractEventLoop) -> None:
    tasks = [task for (owner, _key), task in _IN_FLIGHT.items() if owner is loop]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    supervisor = _SUPERVISORS.get(loop)
    if supervisor is not None:
        await supervisor.shutdown()
        if _SUPERVISORS.get(loop) is supervisor:
            del _SUPERVISORS[loop]


async def _discover_with_deadline(
    executable: Path,
    config: HarnessConfiguration,
    release: AntigravityReleaseRecord,
    capabilities: HarnessCapabilities,
) -> _Discovery:
    async with asyncio.timeout(_DISCOVERY_TIMEOUT):
        return await _discover(executable, config, release, capabilities)


def _finish_discovery(
    cache_key: _CacheKey,
    in_flight_key: tuple[asyncio.AbstractEventLoop, _CacheKey],
    task: asyncio.Task[_Discovery],
) -> None:
    if _IN_FLIGHT.get(in_flight_key) is task:
        del _IN_FLIGHT[in_flight_key]
    if task.cancelled():
        return
    try:
        result = task.result()
    except Exception:  # noqa: BLE001 - a failed discovery stays retryable
        return
    _CACHE[cache_key] = result


async def _discover(
    executable: Path,
    config: HarnessConfiguration,
    release: AntigravityReleaseRecord,
    capabilities: HarnessCapabilities,
) -> _Discovery:
    loop = asyncio.get_running_loop()
    supervisor = _SUPERVISORS.get(loop)
    if supervisor is None:
        supervisor = ProcessSupervisor()
        _SUPERVISORS[loop] = supervisor
    launch = supervisor.build_launch_snapshot(
        executable_path=str(executable),
        working_directory=config.working_directory,
        workspace_roots=config.workspace_roots,
        capabilities=capabilities,
        model=None,
        mode=None,
        adapter_version="antigravity-model-probe",
    )
    handle: ProcessHandle = await supervisor.spawn(
        ProcessSpec(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            process_id=uuid4(),
            launch=launch,
            argv=build_antigravity_argv(),
        )
    )
    connection = AcpConnection(handle, protocol=antigravity_acp_protocol())
    connection.set_session_update_handler(_ignore_session_update)
    session_id = ""
    try:
        await connection.start()
        init_result = await initialize_antigravity(connection, release)
        resume_session = supports_resume_session(init_result)
        result = await request_with_authentication(
            connection,
            "session/new",
            {"cwd": launch.working_directory, "mcpServers": []},
            methods=auth_methods(init_result),
        )
        session_id = require_session_id(result)
        options = parse_antigravity_config_options(result)
        model_option = require_model_option(options)
        default_efforts = efforts_from_options(options)
        models: list[HarnessModelInfo] = []
        for item in model_option.options:
            if require_model_option(options).currentValue != item.value:
                options = await set_config_option(
                    connection,
                    session_id=session_id,
                    config_id="model",
                    value=item.value,
                    options=options,
                )
            models.append(
                HarnessModelInfo(
                    id=item.value,
                    label=item.name,
                    efforts=efforts_from_options(options),
                )
            )
        return _Discovery(
            models=tuple(models),
            efforts=default_efforts,
            modes=modes_from_options(options),
            resume_session=resume_session,
        )
    finally:
        try:
            if session_id:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(close_session(connection, session_id), _CLEANUP_TIMEOUT)
        finally:
            try:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(connection.close(), _CLEANUP_TIMEOUT)
            finally:
                try:
                    await _close_discovery_process(handle)
                finally:
                    if session_id:
                        forget_probe_conversation(session_id)


async def _close_discovery_process(handle: ProcessHandle) -> None:
    await handle.shutdown(timeout=_PROCESS_CLOSE_TIMEOUT)


# agy's per-session conversation store, under the home the agy child inherits.
_CONVERSATIONS = Path(".gemini", "antigravity-cli", "conversations")
_SESSION_ID = re.compile(r"[A-Za-z0-9-]{1,128}")


def forget_probe_conversation(session_id: str, home: Path | None = None) -> None:
    """Delete the probe session's conversation, which nothing ever resumes.

    agy stores every session, an unprompted one too (about 384 KB), and ACP
    offers no way to delete one, so each probe would leave one in the
    persistent home volume.
    """
    if not _SESSION_ID.fullmatch(session_id):
        return
    conversations = (home or Path.home()) / _CONVERSATIONS
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(OSError):
            (conversations / f"{session_id}.db{suffix}").unlink()


async def _ignore_session_update(_notification: object) -> None:
    return None


def efforts_from_options(
    options: tuple[AntigravitySelectConfigOption, ...],
) -> tuple[HarnessEffortInfo, ...]:
    thought = thought_level_option(options)
    if thought is None:
        return ()
    return tuple(HarnessEffortInfo(id=item.value, label=item.name) for item in thought.options)


def modes_from_options(
    options: tuple[AntigravitySelectConfigOption, ...],
) -> tuple[HarnessModeInfo, ...]:
    """Modes from a ``mode`` configuration option (agy 1.4.12 advertises none)."""
    mode_option = find_config_option(options, "mode")
    if mode_option is None:
        return ()
    return tuple(HarnessModeInfo(id=item.value, label=item.name) for item in mode_option.options)
