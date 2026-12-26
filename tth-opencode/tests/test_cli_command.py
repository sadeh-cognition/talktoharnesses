"""Shared model discovery subprocess behavior."""

import asyncio
import os
import sys
from pathlib import Path

import pytest
from tth_types.enums import ErrorCode, HarnessKind, IncompatibleReason
from tth_types.errors import DomainError

from tth_opencode.shared import cli_command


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

    monkeypatch.setattr(cli_command.asyncio, "create_subprocess_exec", cannot_launch)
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

    monkeypatch.setattr(cli_command.asyncio, "create_subprocess_exec", failed)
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
    assert command.value.details["harness"] == "opencode"
    assert command.value.details["stderr"] == "catalog unavailable"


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


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in CLI is a shell script")
async def test_a_cancelled_command_leaves_no_process(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    cli = tmp_path / "cli"
    cli.write_text(
        f"#!/bin/sh\necho $$ > {pid_file}.new; mv {pid_file}.new {pid_file}\nexec sleep 60\n"
    )
    cli.chmod(0o755)
    command = asyncio.create_task(cli_command.cli_version(cli, HarnessKind.OPENCODE))
    async with asyncio.timeout(10):
        while not pid_file.exists():
            await asyncio.sleep(0.01)
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command

    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
