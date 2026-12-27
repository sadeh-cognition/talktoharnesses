"""Shared model discovery subprocess behavior."""

import asyncio
import os
import shutil
import signal
import sys
import time
from pathlib import Path

import pytest
from tth_types.enums import ErrorCode, HarnessKind, IncompatibleReason
from tth_types.errors import DomainError

from tth_opencode.shared import cli_command, process_tree


class _FailedProcess:
    returncode = 2

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b"catalog unavailable"


@pytest.mark.asyncio
async def test_a_cli_command_maps_launch_and_command_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def cannot_launch(*_args: object, **_kwargs: object) -> _FailedProcess:
        raise OSError("cannot exec")

    monkeypatch.setattr(process_tree.asyncio, "create_subprocess_exec", cannot_launch)
    with pytest.raises(DomainError) as launch:
        await cli_command.run_cli(
            Path("/missing"),
            "models",
            kind=HarnessKind.OPENCODE,
            reason=IncompatibleReason.MODEL_DISCOVERY_FAILED,
            working_directory="/tmp",
        )
    assert launch.value.code is ErrorCode.INVALID_EXECUTABLE
    assert launch.value.details["reason"] == "spawn_failed"
    assert launch.value.details["executable"] == "opencode"

    async def failed(*_args: object, **_kwargs: object) -> _FailedProcess:
        return _FailedProcess()

    monkeypatch.setattr(process_tree.asyncio, "create_subprocess_exec", failed)
    with pytest.raises(DomainError) as command:
        await cli_command.run_cli(
            Path("/example"),
            "models",
            kind=HarnessKind.OPENCODE,
            reason=IncompatibleReason.MODEL_DISCOVERY_FAILED,
            working_directory="/tmp",
        )
    assert command.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert command.value.details["reason"] == "model_discovery_failed"
    assert command.value.details["kind"] == "opencode"
    assert command.value.details["stderr"] == "catalog unavailable"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in CLI is a shell script")
async def test_a_cli_that_runs_out_of_processes_is_not_called_broken(tmp_path: Path) -> None:
    """The CLI starts, and the sandbox then refuses it a thread."""
    cli = tmp_path / "cli"
    cli.write_text(
        "#!/bin/sh\n"
        "echo 'failed to spawn thread: Resource temporarily unavailable (os error 11)' >&2\n"
        "exit 101\n"
    )
    cli.chmod(0o755)
    with pytest.raises(DomainError) as exc:
        await cli_command.cli_version(cli, HarnessKind.OPENCODE)
    assert exc.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert exc.value.details["reason"] == "process_limit_reached"
    assert exc.value.details["returncode"] == 101


@pytest.mark.asyncio
async def test_a_cli_command_preserves_missing_working_directory(
    tmp_path: Path,
) -> None:
    with pytest.raises(DomainError) as exc:
        await cli_command.run_cli(
            Path("/example"),
            "models",
            kind=HarnessKind.OPENCODE,
            reason=IncompatibleReason.MODEL_DISCOVERY_FAILED,
            working_directory=str(tmp_path / "missing"),
        )
    assert exc.value.code is ErrorCode.WORKING_DIRECTORY_NOT_FOUND


def _running(pid: int) -> bool:
    """Whether ``pid`` runs; an orphan is a zombie until PID 1 reaps it."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    try:
        return stat.read_text().rpartition(")")[2].split()[0] != "Z"
    except FileNotFoundError:
        return not Path("/proc/self").exists()
    except ProcessLookupError:  # reaped between opening the file and reading it
        return False


async def _pid_in(pid_file: Path) -> int:
    async with asyncio.timeout(10):
        while not (pid_file.exists() and pid_file.read_text().endswith("\n")):
            await asyncio.sleep(0.01)
    return int(pid_file.read_text())


async def _cancel(command: asyncio.Task[str]) -> None:
    command.cancel()
    # Not a timeout around the task: that would cancel it a second time.
    await asyncio.wait({command}, timeout=5)
    assert command.cancelled()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in CLI is a shell script")
@pytest.mark.parametrize(
    "command",
    [
        pytest.param("echo $$ > {pid}; exec sleep 60", id="the-cli-itself"),
        pytest.param("sleep 60 & echo $! > {pid}; wait", id="a-launchers-child"),
        pytest.param("sleep 60 & echo $! > {pid}", id="a-child-that-outlives-its-launcher"),
    ],
)
async def test_a_cancelled_command_leaves_no_process(tmp_path: Path, command: str) -> None:
    pid_file = tmp_path / "pid"
    cli = tmp_path / "cli"
    cli.write_text("#!/bin/sh\n" + command.format(pid=pid_file) + "\n")
    cli.chmod(0o755)
    running = asyncio.create_task(cli_command.cli_version(cli, HarnessKind.OPENCODE))
    pid = await _pid_in(pid_file)
    await _cancel(running)
    async with asyncio.timeout(5):
        while _running(pid):
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in CLI is a shell script")
@pytest.mark.parametrize("ticks", range(1, 9))
async def test_a_command_cancelled_while_it_starts_leaves_no_process(
    tmp_path: Path, ticks: int
) -> None:
    """The CLI and its child may run before asyncio has connected their pipes."""
    pid_file = tmp_path / "pid"
    cli = tmp_path / "cli"
    pid_file.touch()
    cli.write_text(f"#!/bin/sh\nsleep 60 & echo $! > {pid_file}; wait\n")
    cli.chmod(0o755)
    running = asyncio.create_task(cli_command.cli_version(cli, HarnessKind.OPENCODE))
    for _ in range(ticks):
        await asyncio.sleep(0)
    deadline = time.monotonic() + 1
    # Blocks the event loop, so that the spawn gets no further meanwhile.
    while not pid_file.read_text() and time.monotonic() < deadline:
        time.sleep(0.01)
    await _cancel(running)
    pid = pid_file.read_text()  # empty when the CLI did not get to start its child
    async with asyncio.timeout(5):
        while pid and _running(int(pid)):
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("setsid") is None, reason="needs setsid")
async def test_a_child_in_its_own_session_does_not_hold_up_a_cancelled_command(
    tmp_path: Path,
) -> None:
    """Such a child outlives the command and keeps its pipes open."""
    pid_file = tmp_path / "pid"
    cli = tmp_path / "cli"
    cli.write_text(f"#!/bin/sh\nsetsid sh -c 'echo $$ > {pid_file}; exec sleep 60' &\nwait\n")
    cli.chmod(0o755)
    running = asyncio.create_task(cli_command.cli_version(cli, HarnessKind.OPENCODE))
    pid = await _pid_in(pid_file)
    try:
        await _cancel(running)
    finally:
        os.kill(pid, signal.SIGKILL)
