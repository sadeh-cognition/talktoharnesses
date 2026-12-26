"""agy --version probe and ACP model discovery with a fake process."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessCapabilities, HarnessConfiguration, LaunchSnapshot
from tth_types.public_messages import public_message

from tests.fakes import AGY_VERSION, MODES, FakeAgyProcess
from tth_antigravity.harness import probe as probe_mod


class _Proc:
    def __init__(self, stdout: bytes, returncode: int = 0) -> None:
        self.returncode = returncode
        self._stdout = stdout

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, b"err"


@pytest.fixture(autouse=True)
def clear_discovery_state() -> None:
    probe_mod._SUPERVISORS.clear()
    probe_mod._CACHE.clear()  # pyright: ignore[reportPrivateUsage]
    probe_mod._IN_FLIGHT.clear()  # pyright: ignore[reportPrivateUsage]


def _install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    version: bytes = b"1.4.12\n",
    returncode: int = 0,
    make_process: Callable[[], FakeAgyProcess] = FakeAgyProcess,
) -> list[FakeAgyProcess]:
    probe_mod._SUPERVISORS.pop(asyncio.get_running_loop(), None)
    spawned: list[FakeAgyProcess] = []

    async def create_subprocess_exec(*argv: str, **_kwargs: object) -> _Proc:
        assert argv[1:] == ("--version",)
        return _Proc(version, returncode)

    class _Supervisor:
        def build_launch_snapshot(self, **_kwargs: object) -> LaunchSnapshot:
            return LaunchSnapshot(
                resolved_executable="/usr/local/bin/agy",
                harness_version=AGY_VERSION,
                working_directory="/tmp",
                adapter_version="antigravity-model-probe",
                capabilities=HarnessCapabilities(kind=HarnessKind.ANTIGRAVITY, version=AGY_VERSION),
            )

        async def shutdown(self) -> None:
            return None

        async def spawn(self, _spec: object) -> FakeAgyProcess:
            process = make_process()
            spawned.append(process)
            return process

    def resolve(_kind: HarnessKind) -> Path:
        return Path("/usr/local/bin/agy")

    monkeypatch.setattr("tth_antigravity.shared.cli_command.resolve_kind_executable", resolve)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess_exec)
    monkeypatch.setattr(probe_mod, "ProcessSupervisor", _Supervisor)
    return spawned


def _config(**overrides: object) -> HarnessConfiguration:
    values: dict[str, object] = {"kind": HarnessKind.ANTIGRAVITY, "working_directory": "/tmp"}
    values.update(overrides)
    return HarnessConfiguration.model_validate(values)


@pytest.mark.parametrize("initial_model", ["gemini-4-argon", "gemini-3.8-flash"])
async def test_probe_discovers_models_and_thinking_levels_without_a_prompt(
    monkeypatch: pytest.MonkeyPatch,
    initial_model: str,
) -> None:
    spawned = _install(monkeypatch, make_process=lambda: FakeAgyProcess(model=initial_model))

    capabilities, release = await probe_mod.probe_antigravity(_config())

    assert release.cli_version == "1.4.12"
    assert capabilities.version == "1.4.12"
    assert [(m.id, m.label) for m in capabilities.models] == [
        ("gemini-4-argon", "Gemini 4 Argon"),
        ("gemini-3.8-flash", "Gemini 3.8 Flash"),
    ]
    assert all(
        [e.id for e in model.efforts or ()] == ["low", "medium", "high"]
        for model in capabilities.models
    )
    assert [e.id for e in capabilities.efforts] == ["low", "medium", "high"]
    assert capabilities.modes == ()
    assert capabilities.supports_resume is True
    (process,) = spawned
    expected_changes = [] if initial_model == "gemini-4-argon" else [("model", "gemini-4-argon")]
    expected_changes.append(("model", "gemini-3.8-flash"))
    assert process.config_values() == expected_changes
    assert "session/prompt" not in process.methods()
    assert process.methods()[-1] == "session/close"
    assert process.returncode == 0


async def test_probe_is_cached_per_executable_release_and_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned = _install(monkeypatch)
    await probe_mod.probe_antigravity(_config())
    await probe_mod.probe_antigravity(_config())
    assert len(spawned) == 1
    await probe_mod.probe_antigravity(_config(working_directory="/"))
    assert len(spawned) == 2


async def test_probe_authenticates_with_an_api_key_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "virtual")
    spawned = _install(monkeypatch, make_process=lambda: FakeAgyProcess(requires_auth=True))
    await probe_mod.probe_antigravity(_config())
    assert "authenticate" in spawned[0].methods()


async def test_probe_reports_supports_resume_from_session_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, make_process=lambda: FakeAgyProcess(resume_session=False))
    capabilities, _release = await probe_mod.probe_antigravity(_config())
    assert capabilities.supports_resume is False


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"model": "gemini-0"}, "does not support the requested model"),
        ({"effort": "max"}, "does not support the requested effort"),
        ({"mode": "plan"}, "does not support the requested mode"),
    ],
)
async def test_probe_rejects_what_agy_does_not_advertise(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object], message: str
) -> None:
    _install(monkeypatch)
    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_antigravity(_config(**overrides))
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert message in str(exc.value)


async def test_default_mode_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch)
    await probe_mod.probe_antigravity(_config(mode="default"))


async def test_probe_discovers_and_validates_advertised_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        version=b"1.5.14\n",
        make_process=lambda: FakeAgyProcess(agent_version="1.5.14", modes=MODES),
    )
    capabilities, release = await probe_mod.probe_antigravity(_config(mode="accept-edits"))
    assert release.cli_version == "1.5.14"
    assert [(m.id, m.label) for m in capabilities.modes] == list(MODES)
    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_antigravity(_config(mode="read-only"))
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert "does not support the requested mode" in str(exc.value)


async def test_probe_version_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, returncode=2)
    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_antigravity(_config())
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE

    _install(monkeypatch, version=b"1.0.0\n")
    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_antigravity(_config())
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


async def test_a_failed_discovery_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    spawned = _install(monkeypatch, make_process=lambda: FakeAgyProcess(requires_auth=True))
    with pytest.raises(DomainError):
        await probe_mod.probe_antigravity(_config())
    monkeypatch.setenv("GEMINI_API_KEY", "virtual")
    await probe_mod.probe_antigravity(_config())
    assert len(spawned) == 2


def test_the_probe_session_conversation_is_deleted(tmp_path: Path) -> None:
    conversations = tmp_path / ".gemini" / "antigravity-cli" / "conversations"
    conversations.mkdir(parents=True)
    probe_session = "76671708-6ad0-42f9-a791-0ac05af9567e"
    for name in (f"{probe_session}.db", f"{probe_session}.db-wal", "other.db"):
        (conversations / name).write_bytes(b"x")
    probe_mod.forget_probe_conversation(probe_session, home=tmp_path)
    probe_mod.forget_probe_conversation("../other", home=tmp_path)
    assert sorted(path.name for path in conversations.iterdir()) == ["other.db"]


async def test_stalled_discovery_expires_closes_process_and_can_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StalledProcess(FakeAgyProcess):
        async def write_stdin(self, data: bytes) -> None:
            if json.loads(data).get("method") == "initialize":
                return  # Leave the real ACP response future unresolved.
            await super().write_stdin(data)

    monkeypatch.setattr(probe_mod, "_DISCOVERY_TIMEOUT", 0.2)
    spawned = _install(monkeypatch, make_process=StalledProcess)
    with pytest.raises(TimeoutError):
        await probe_mod.probe_antigravity(_config())
    assert spawned[0].returncode == 0
    assert not probe_mod._IN_FLIGHT
    assert not probe_mod._CACHE
    fresh = _install(monkeypatch)
    await probe_mod.probe_antigravity(_config())
    assert len(fresh) == 1


async def test_discovery_cleanup_bounds_acp_close_and_escalates_process_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StalledClose(FakeAgyProcess):
        async def close(self) -> None:
            await asyncio.Future()

    async def close_session(_connection: object, _session: str) -> None:
        await asyncio.Future()

    monkeypatch.setattr(probe_mod, "close_session", close_session)
    monkeypatch.setattr(probe_mod, "_CLEANUP_TIMEOUT", 0.01)
    monkeypatch.setattr(probe_mod, "_PROCESS_CLOSE_TIMEOUT", 0.01)
    spawned = _install(monkeypatch, make_process=StalledClose)
    await asyncio.wait_for(probe_mod.probe_antigravity(_config()), 1)
    assert spawned[0].forced
    assert spawned[0].returncode == -9
    assert not probe_mod._IN_FLIGHT


@pytest.mark.parametrize("shutdown", [False, True])
async def test_shared_discovery_survives_one_waiter_and_is_drained_by_shutdown(
    monkeypatch: pytest.MonkeyPatch, shutdown: bool
) -> None:
    from tth_antigravity import service
    from tth_antigravity.runtime.supervisor import ProcessSupervisor

    entered, release = asyncio.Event(), asyncio.Event()
    initialize = probe_mod.initialize_antigravity

    async def held_initialize(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return await initialize(*args, **kwargs)

    monkeypatch.setattr(probe_mod, "initialize_antigravity", held_initialize)
    spawned = _install(monkeypatch)
    first = asyncio.create_task(probe_mod.probe_antigravity(_config()))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(probe_mod.probe_antigravity(_config()))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert len(probe_mod._IN_FLIGHT) == 1
    if shutdown:
        # This lifespan owns its supervisor; do not close later tests' service.
        monkeypatch.setattr(service, "_supervisor", ProcessSupervisor())
        monkeypatch.setattr(service, "_shutdown_task", None)
        await service.shutdown()
        with pytest.raises(asyncio.CancelledError):
            await second
    else:
        release.set()
        await second
    assert len(spawned) == 1
    assert spawned[0].returncode == 0
    assert not probe_mod._IN_FLIGHT


@pytest.mark.parametrize("creation_timeout", [0.01, 10.0])
async def test_shutdown_owns_blocked_real_creation_and_reaps_late_children(
    tmp_path: Path, creation_timeout: float
) -> None:
    import sys

    from tth_antigravity.harness.compatibility import match_release
    from tth_antigravity.runtime.spec import ProcessSpec
    from tth_antigravity.runtime.supervisor import ProcessSupervisor
    from tth_antigravity.shared.policy import RuntimePolicy

    entered, release = asyncio.Event(), asyncio.Event()

    class GatedSupervisor(ProcessSupervisor):
        children: list[asyncio.subprocess.Process]
        creations = 0

        def __init__(self) -> None:
            super().__init__(
                RuntimePolicy(creation_timeout=creation_timeout, terminate_escalation=0.05)
            )
            self.children = []

        async def _create_process(
            self, spec: ProcessSpec
        ) -> tuple[asyncio.subprocess.Process, object | None]:
            self.creations += 1
            entered.set()
            await release.wait()
            child, job = await super()._create_process(
                spec.model_copy(update={"argv": ("-c", "import time; time.sleep(30)")})
            )
            self.children.append(child)
            return child, job

    supervisor = GatedSupervisor()
    probe_mod._SUPERVISORS[asyncio.get_running_loop()] = supervisor
    record = match_release("1.4.12")
    config = _config(working_directory=str(tmp_path))
    import shutil

    executable = tmp_path / "python"
    shutil.copy2(Path(sys.executable).resolve(), executable)
    key = (str(executable), record.id, str(tmp_path))

    async def discover() -> probe_mod._Discovery:
        return await probe_mod._cached_discovery(
            key, executable, config, record, record.to_harness_capabilities()
        )

    first = asyncio.create_task(discover())
    await asyncio.wait_for(entered.wait(), 1)
    if creation_timeout < 1:
        with pytest.raises(DomainError) as failure:
            await asyncio.wait_for(first, 1)
        assert failure.value.code is ErrorCode.RUNTIME_TIMEOUT
        assert not probe_mod._IN_FLIGHT
        assert supervisor._late_cleanup_tasks
        # Timeout retirement permits a retry while the first creation stays owned.
        entered.clear()
        first = asyncio.create_task(discover())
        await asyncio.wait_for(entered.wait(), 1)
        assert supervisor.creations == 2
    shutdown = asyncio.create_task(probe_mod.shutdown_discovery())
    await asyncio.sleep(0.02)
    assert not shutdown.done()
    repeated_shutdown = asyncio.create_task(probe_mod.shutdown_discovery())
    await asyncio.sleep(0)
    repeated_shutdown.cancel()
    await asyncio.sleep(0)
    assert not repeated_shutdown.done()
    release.set()
    await asyncio.wait_for(shutdown, 2)
    with pytest.raises(asyncio.CancelledError):
        await repeated_shutdown
    await probe_mod.shutdown_discovery()
    await asyncio.gather(first, return_exceptions=True)
    assert supervisor.children
    assert all(child.returncode is not None for child in supervisor.children)
    assert not supervisor._creation_tasks
    assert not supervisor._late_cleanup_tasks
    assert not probe_mod._IN_FLIGHT
    assert not probe_mod._SUPERVISORS


async def test_probe_missing_agy_on_path_produces_actionable_public_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", "")

    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_antigravity(_config())

    assert exc.value.code is ErrorCode.INVALID_EXECUTABLE
    assert public_message(exc.value.code, details=exc.value.details) == (
        "the agy CLI was not found on PATH where the harness runs; "
        "install it there or set TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE to its path"
    )


@pytest.mark.asyncio
async def test_an_unsupported_platform_is_named_before_a_missing_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("tth_antigravity.shared.cli_command.sys.platform", "darwin")

    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_antigravity(
            HarnessConfiguration(kind=HarnessKind.ANTIGRAVITY, working_directory="/tmp")
        )

    assert public_message(exc.value.code, details=exc.value.details) == (
        "Antigravity is not supported on darwin; supported platforms: linux"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            "echo secret-output >&2; exit 3",
            "the Antigravity CLI failed when asked for its version; "
            "check that it runs where the harness runs",
        ),
        (
            "echo secret-output; echo more",
            "the installed Antigravity version could not be read; "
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
    monkeypatch.setenv("TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE", str(cli))

    with pytest.raises(DomainError) as exc:
        await probe_mod.probe_antigravity(
            HarnessConfiguration(kind=HarnessKind.ANTIGRAVITY, working_directory=str(tmp_path))
        )

    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert public_message(exc.value.code, details=exc.value.details) == expected
