"""Cursor agent --version probe with monkeypatched subprocess."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModeInfo,
    HarnessModelInfo,
    LaunchSnapshot,
)
from tth_types.public_messages import public_message

from tests.fakes import _FakeAcpProcess
from tth_cursor.harness import probe as probe_mod
from tth_cursor.harness.compatibility import match_release
from tth_cursor.runtime import discovery
from tth_cursor.runtime.supervisor import ProcessSupervisor

_CURSOR_MODES = (
    HarnessModeInfo(id="agent", label="Agent"),
    HarnessModeInfo(id="plan", label="Plan"),
    HarnessModeInfo(id="ask", label="Ask"),
)
_Discovery = tuple[
    tuple[HarnessEffortInfo, ...],
    tuple[HarnessModelInfo, ...],
    bool,
    tuple[HarnessModeInfo, ...],
]


class _Proc:
    def __init__(self, stdout: bytes, returncode: int = 0) -> None:
        self.returncode = returncode
        self._stdout = stdout

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, b"err"


def _resolve_to(executable: Path) -> Callable[[HarnessKind], Path]:
    def resolve(_kind: HarnessKind) -> Path:
        return executable

    return resolve


def _patch_supervisor(
    monkeypatch: pytest.MonkeyPatch,
    capabilities: HarnessCapabilities,
    processes: list[_FakeAcpProcess],
    *,
    later_process_type: type[_FakeAcpProcess] = _FakeAcpProcess,
    first_process_type: type[_FakeAcpProcess] = _FakeAcpProcess,
) -> ProcessSupervisor:
    """Replace discovery's ProcessSupervisor with one that records the fake processes
    it spawns, and return one.

    The first spawn uses ``first_process_type``; later spawns use
    ``later_process_type``.
    """

    class _Supervisor:
        def build_launch_snapshot(self, **_kwargs: object) -> LaunchSnapshot:
            return LaunchSnapshot(
                resolved_executable="/tmp/cursor-agent",
                harness_version="2026.08.04-aaa8809",
                working_directory="/tmp",
                adapter_version="cursor-effort-probe",
                capabilities=capabilities,
            )

        async def spawn(self, _spec: object) -> _FakeAcpProcess:
            process_type = later_process_type if processes else first_process_type
            process = process_type(
                agent_name="cursor",
                agent_version="2026.08.04-aaa8809",
            )
            processes.append(process)
            return process

        async def shutdown(self) -> None:
            return None

    monkeypatch.setattr(discovery, "ProcessSupervisor", _Supervisor)
    return cast(ProcessSupervisor, _Supervisor())


@pytest.fixture(autouse=True)
def clear_effort_discovery_state() -> None:
    probe_mod.discoveries._results.clear()
    probe_mod.discoveries._running.clear()


@pytest.mark.parametrize("output", ("", "Available models", "Available models\nbad-row"))
def test_cursor_model_list_rejects_malformed_output(output: str) -> None:
    with pytest.raises(DomainError) as exc:
        probe_mod._parse_models(output)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.asyncio
async def test_probe_cursor_success_and_error_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    executable = Path("/tmp/cursor-agent")

    def _resolve_kind(_kind: object) -> Path:
        return executable

    monkeypatch.setattr("tth_cursor.shared.cli_command.resolve_kind_executable", _resolve_kind)

    async def ok_exec(*_a: object, **_k: object) -> _Proc:
        return _Proc(b"2026.08.04-aaa8809")

    async def models(*_a: object, **_k: object) -> str:
        return (
            "Available models\n\nauto - Auto (default)\ncomposer-2.5 - Composer 2.5\n"
            "Tip: use --model <id> to switch.\n"
        )

    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", ok_exec)
    monkeypatch.setattr(probe_mod, "run_cli", models)

    async def efforts(
        _supervisor: ProcessSupervisor, *, models: tuple[HarnessModelInfo, ...], **_kwargs: object
    ) -> _Discovery:
        values = (
            HarnessEffortInfo(id="low", label="Low"),
            HarnessEffortInfo(id="medium", label="Medium"),
            HarnessEffortInfo(id="high", label="High"),
        )
        discovered = tuple(model.model_copy(update={"efforts": values}) for model in models)
        return values, discovered, True, _CURSOR_MODES

    monkeypatch.setattr(probe_mod, "_discover_model_efforts", efforts)
    caps, release = await probe_mod.probe_cursor(
        HarnessConfiguration(
            kind=HarnessKind.CURSOR,
            working_directory="/tmp",
        )
    )
    assert release.cli_version == "2026.08.04-aaa8809"
    assert caps.kind is HarnessKind.CURSOR
    assert [(model.id, model.label) for model in caps.models] == [
        ("auto", "Auto"),
        ("composer-2.5", "Composer 2.5"),
    ]
    assert [effort.id for effort in caps.efforts] == ["low", "medium", "high"]
    assert caps.modes == _CURSOR_MODES
    plan_caps, _release = await probe_mod.probe_cursor(
        HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp", mode="plan")
    )
    assert plan_caps.modes == _CURSOR_MODES
    # "" and "default" are the kind's own mode, accepted though never advertised.
    for default_mode in ("", "default"):
        default_caps, _release = await probe_mod.probe_cursor(
            HarnessConfiguration(
                kind=HarnessKind.CURSOR, working_directory="/tmp", mode=default_mode
            )
        )
        assert default_caps.modes == _CURSOR_MODES
    with pytest.raises(DomainError) as mode_exc:
        await probe_mod.probe_cursor(
            HarnessConfiguration(
                kind=HarnessKind.CURSOR, working_directory="/tmp", mode="telepathy"
            )
        )
    assert mode_exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert (mode_exc.value.details["setting"], mode_exc.value.details["value"]) == (
        "mode",
        "telepathy",
    )

    # The default model goes by both names, and a selector may carry parameters.
    for model in ("auto", "default[]", "composer-2.5[fast=false]"):
        await probe_mod.probe_cursor(
            HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp", model=model)
        )
    with pytest.raises(DomainError) as model_exc:
        await probe_mod.probe_cursor(
            HarnessConfiguration(
                kind=HarnessKind.CURSOR, working_directory="/tmp", model="retired-1[fast=false]"
            )
        )
    assert model_exc.value.details["setting"] == "model"
    assert model_exc.value.details["value"] == "retired-1"
    assert model_exc.value.details["supported"] == ["auto", "composer-2.5"]

    async def boom(*_a: object, **_k: object) -> _Proc:
        raise OSError("cannot exec")

    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", boom)
    with pytest.raises(DomainError) as os_exc:
        await probe_mod.probe_cursor(
            HarnessConfiguration(
                kind=HarnessKind.CURSOR,
                working_directory="/tmp",
            )
        )
    assert os_exc.value.code is ErrorCode.INVALID_EXECUTABLE

    async def bad_rc(*_a: object, **_k: object) -> _Proc:
        return _Proc(b"", returncode=2)

    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", bad_rc)
    with pytest.raises(DomainError) as rc_exc:
        await probe_mod.probe_cursor(
            HarnessConfiguration(
                kind=HarnessKind.CURSOR,
                working_directory="/tmp",
            )
        )
    assert rc_exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.asyncio
async def test_cursor_effort_discovery_is_prompt_free_and_closes_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processes: list[_FakeAcpProcess] = []
    capabilities = HarnessCapabilities(
        kind=HarnessKind.CURSOR,
        version="2026.08.04-aaa8809",
    )

    supervisor = _patch_supervisor(monkeypatch, capabilities, processes)
    monkeypatch.setattr(probe_mod, "_EFFORT_WORKER_COUNT", 2)
    models = (
        HarnessModelInfo(id="auto", label="Auto"),
        HarnessModelInfo(id="composer-2.5", label="Composer 2.5"),
        HarnessModelInfo(id="gpt-5.6-sol", label="GPT-5.6 Sol"),
    )

    default_efforts, discovered, load_session, modes = await probe_mod._discover_model_efforts(
        supervisor,
        executable=Path("/tmp/cursor-agent"),
        config=HarnessConfiguration(
            kind=HarnessKind.CURSOR,
            working_directory="/tmp",
        ),
        release=match_release("2026.08.04-aaa8809"),
        capabilities=capabilities,
        models=models,
    )

    assert default_efforts == ()
    assert load_session is True
    assert modes == _CURSOR_MODES
    assert discovered[0].efforts == ()
    assert discovered[1].efforts == ()
    assert [effort.id for effort in discovered[2].efforts or ()] == [
        "low",
        "medium",
        "high",
    ]
    assert len(processes) == 2
    requests = [request for process in processes for request in process.requests]
    assert all(request.get("method") != "session/prompt" for request in requests)
    selected = sorted(
        str(request["params"]["value"])
        for request in requests
        if request.get("method") == "session/set_config_option"
    )
    assert selected == ["composer-2.5", "gpt-5.6-sol"]
    assert all(process.returncode == 0 for process in processes)


def test_cursor_mode_discovery_requires_mode_option() -> None:
    options = probe_mod.parse_cursor_config_options(
        {"configOptions": _FakeAcpProcess(agent_name="cursor")._cursor_config_options()[:1]}
    )

    with pytest.raises(DomainError, match="did not advertise a mode option") as exc:
        probe_mod._modes_from_options(options)

    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


@pytest.mark.asyncio
async def test_cursor_effort_discovery_rejects_inconsistent_worker_catalogs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processes: list[_FakeAcpProcess] = []
    capabilities = HarnessCapabilities(
        kind=HarnessKind.CURSOR,
        version="2026.08.04-aaa8809",
    )

    class _DifferentCatalogProcess(_FakeAcpProcess):
        def _cursor_config_options(self) -> list[dict[str, object]]:
            options = super()._cursor_config_options()
            model = options[0]
            values = model["options"]
            assert isinstance(values, list)
            model["options"] = values[:-1]
            return options

    supervisor = _patch_supervisor(
        monkeypatch, capabilities, processes, later_process_type=_DifferentCatalogProcess
    )
    monkeypatch.setattr(probe_mod, "_EFFORT_WORKER_COUNT", 2)

    with pytest.raises(DomainError, match="inconsistent model options"):
        await probe_mod._discover_model_efforts(
            supervisor,
            executable=Path("/tmp/cursor-agent"),
            config=HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp"),
            release=match_release("2026.08.04-aaa8809"),
            capabilities=capabilities,
            models=(
                HarnessModelInfo(id="auto", label="Auto"),
                HarnessModelInfo(id="composer-2.5", label="Composer 2.5"),
            ),
        )

    assert len(processes) == 2
    assert all(process.returncode == 0 for process in processes)


@pytest.mark.asyncio
async def test_cursor_effort_discovery_closes_open_workers_when_another_fails_to_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processes: list[_FakeAcpProcess] = []
    capabilities = HarnessCapabilities(
        kind=HarnessKind.CURSOR,
        version="2026.08.04-aaa8809",
    )

    supervisor = _patch_supervisor(monkeypatch, capabilities, processes)
    original_open = probe_mod._open_effort_worker
    first_opened = asyncio.Event()
    open_calls = 0

    async def open_worker(*args: object) -> object:
        nonlocal open_calls
        index = open_calls
        open_calls += 1
        if index == 1:
            await first_opened.wait()
            raise OSError("spawn failed")
        worker = await original_open(*args)  # type: ignore[arg-type]
        first_opened.set()
        return worker

    monkeypatch.setattr(probe_mod, "_open_effort_worker", open_worker)
    monkeypatch.setattr(probe_mod, "_EFFORT_WORKER_COUNT", 2)

    with pytest.raises(OSError, match="spawn failed"):
        await probe_mod._discover_model_efforts(
            supervisor,
            executable=Path("/tmp/cursor-agent"),
            config=HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp"),
            release=match_release("2026.08.04-aaa8809"),
            capabilities=capabilities,
            models=(
                HarnessModelInfo(id="auto", label="Auto"),
                HarnessModelInfo(id="composer-2.5", label="Composer 2.5"),
            ),
        )

    assert len(processes) == 1
    assert processes[0].returncode == 0


@pytest.mark.asyncio
async def test_cursor_effort_discovery_is_single_flight_and_survives_waiter_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = Path("/tmp/cursor-agent")
    monkeypatch.setattr(
        "tth_cursor.shared.cli_command.resolve_kind_executable", _resolve_to(executable)
    )

    async def ok_exec(*_args: object, **_kwargs: object) -> _Proc:
        return _Proc(b"2026.08.04-aaa8809")

    output = "Available models\n\nauto - Auto (default)\n"

    async def list_models(*_args: object, **_kwargs: object) -> str:
        return output

    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", ok_exec)
    monkeypatch.setattr(probe_mod, "run_cli", list_models)

    started = asyncio.Event()
    release_discovery = asyncio.Event()
    calls: list[str] = []
    result = (
        (),
        (HarnessModelInfo(id="auto", label="Auto", efforts=()),),
        True,
        _CURSOR_MODES,
    )

    async def discover(
        _supervisor: ProcessSupervisor, *, config: HarnessConfiguration, **_kwargs: object
    ) -> _Discovery:
        calls.append(config.working_directory)
        started.set()
        await release_discovery.wait()
        return result

    monkeypatch.setattr(probe_mod, "_discover_model_efforts", discover)
    first = asyncio.create_task(
        probe_mod.probe_cursor(
            HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp/shared")
        )
    )
    await started.wait()
    second = asyncio.create_task(
        probe_mod.probe_cursor(
            HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp/shared")
        )
    )
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release_discovery.set()
    second_capabilities, _release = await second
    third_capabilities, _release = await probe_mod.probe_cursor(
        HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp/shared")
    )
    workspace_capabilities, _release = await probe_mod.probe_cursor(
        HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp/other")
    )

    assert calls == ["/tmp/shared", "/tmp/other"]
    assert second_capabilities.models == result[1]
    assert third_capabilities.models == result[1]
    assert workspace_capabilities.models == result[1]


@pytest.mark.asyncio
async def test_failed_cursor_effort_discovery_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = Path("/tmp/cursor-agent")
    monkeypatch.setattr(
        "tth_cursor.shared.cli_command.resolve_kind_executable", _resolve_to(executable)
    )

    async def ok_exec(*_args: object, **_kwargs: object) -> _Proc:
        return _Proc(b"2026.08.04-aaa8809")

    async def list_models(*_args: object, **_kwargs: object) -> str:
        return "Available models\n\nauto - Auto (default)\n"

    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", ok_exec)
    monkeypatch.setattr(probe_mod, "run_cli", list_models)
    attempts = 0

    async def discover(
        _supervisor: ProcessSupervisor, *, models: tuple[HarnessModelInfo, ...], **_kwargs: object
    ) -> _Discovery:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, "temporary failure")
        return (), models, True, _CURSOR_MODES

    monkeypatch.setattr(probe_mod, "_discover_model_efforts", discover)
    config = HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp")

    with pytest.raises(DomainError, match="temporary failure"):
        await probe_mod.probe_cursor(config)
    capabilities, _release = await probe_mod.probe_cursor(config)

    assert attempts == 2
    assert [model.id for model in capabilities.models] == ["auto"]


@pytest.mark.asyncio
async def test_an_unsupported_platform_is_named_before_a_missing_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TALKTOHARNESSES_CURSOR_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("tth_cursor.shared.cli_command.sys.platform", "darwin")

    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_cursor(
            HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp")
        )

    assert public_message(exc.value.code, details=exc.value.details) == (
        "Cursor is not supported on darwin; supported platforms: linux"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            "echo secret-output >&2; exit 3",
            "the Cursor CLI failed when asked for its version; "
            "check that it runs where the harness runs",
        ),
        (
            "echo secret-output; echo more",
            "the installed Cursor version could not be read; "
            "install a release that TalkToHarnesses supports",
        ),
    ],
)
async def test_a_cli_without_a_usable_version_is_explained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, expected: str
) -> None:
    cli = tmp_path / "cli"
    cli.write_text(f"#!/bin/sh\n{script}\n")
    cli.chmod(0o755)
    monkeypatch.setenv("TALKTOHARNESSES_CURSOR_EXECUTABLE", str(cli))

    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_cursor(
            HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory=str(tmp_path))
        )

    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert public_message(exc.value.code, details=exc.value.details) == expected


def _patch_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """A CLI that answers ``--version`` and lists one model."""

    async def version_exec(*_args: object, **_kwargs: object) -> _Proc:
        return _Proc(b"2026.08.04-aaa8809")

    async def list_models(*_args: object, **_kwargs: object) -> str:
        return "Available models\n\nauto - Auto (default)\n"

    monkeypatch.setattr(
        "tth_cursor.shared.cli_command.resolve_kind_executable",
        _resolve_to(Path("/tmp/cursor-agent")),
    )
    monkeypatch.setattr(probe_mod.asyncio, "create_subprocess_exec", version_exec)
    monkeypatch.setattr(probe_mod, "run_cli", list_models)


def _never_answering(method: str) -> type[_FakeAcpProcess]:
    class _Hung(_FakeAcpProcess):
        async def _respond(self, msg: dict[str, Any]) -> None:
            if msg.get("method") != method:
                await super()._respond(msg)

    return _Hung


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["initialize", "session/new", "session/set_config_option"])
async def test_a_hung_discovery_ends_and_the_next_probe_starts_a_new_one(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    processes: list[_FakeAcpProcess] = []
    capabilities = HarnessCapabilities(kind=HarnessKind.CURSOR, version="2026.08.04-aaa8809")
    _patch_cli(monkeypatch)
    _patch_supervisor(
        monkeypatch, capabilities, processes, first_process_type=_never_answering(method)
    )
    monkeypatch.setattr(probe_mod, "_STEP_TIMEOUT", 0.2)
    config = HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp")

    # The probe gives up first, as it does when the split's own limit is reached.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(probe_mod.probe_cursor(config), 0.05)
    running = probe_mod.discoveries._running[asyncio.get_running_loop()]
    (hung,) = running.tasks.values()
    await asyncio.wait([hung], timeout=2)

    assert isinstance(hung.exception(), TimeoutError)
    assert processes[0].returncode is not None
    assert not running.tasks
    found, _release = await probe_mod.probe_cursor(config)
    assert len(processes) == 2
    assert found.models


@pytest.mark.asyncio
async def test_shutdown_ends_a_running_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    from tth_cursor import service
    from tth_cursor.runtime.supervisor import ProcessSupervisor

    processes: list[_FakeAcpProcess] = []
    capabilities = HarnessCapabilities(kind=HarnessKind.CURSOR, version="2026.08.04-aaa8809")
    _patch_cli(monkeypatch)
    _patch_supervisor(
        monkeypatch, capabilities, processes, first_process_type=_never_answering("session/new")
    )
    config = HarnessConfiguration(kind=HarnessKind.CURSOR, working_directory="/tmp")
    probe = asyncio.create_task(probe_mod.probe_cursor(config))
    async with asyncio.timeout(2):
        while not (processes and processes[0].requests):
            await asyncio.sleep(0)

    # This lifespan owns its supervisor; do not close later tests' service.
    monkeypatch.setattr(service, "_supervisor", ProcessSupervisor())
    monkeypatch.setattr(service, "_shutdown_task", None)
    await service.shutdown()

    with pytest.raises(asyncio.CancelledError):
        await probe
    assert processes[0].returncode is not None
    assert not probe_mod.discoveries._running
