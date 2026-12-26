"""Run a harness's CLI for its output and say why when it fails."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from tth_types.enums import ErrorCode, HarnessKind, IncompatibleReason
from tth_types.errors import incompatible

from tth_antigravity.shared.compatibility import assert_supported_platform
from tth_antigravity.shared.directories import resolve_directory
from tth_antigravity.shared.paths import naming_executable, resolve_kind_executable


def locate_cli(kind: HarnessKind, platforms: Sequence[str]) -> Path:
    """``kind``'s CLI, looked for only on a platform it supports: installing it
    would not help on another."""
    assert_supported_platform(sys.platform, platforms, harness_label=kind.value)
    return resolve_kind_executable(kind)


async def run_cli(
    executable: Path,
    *args: str,
    kind: HarnessKind,
    reason: IncompatibleReason | None,
    working_directory: str | None = None,
) -> str:
    """The output of ``executable *args``.

    A command that exits with an error is ``provider_incompatible`` for
    ``reason``, which ``public_message`` words; ``None`` when the caller does
    without the output. A cancelled call leaves no process behind.
    """
    cwd = (
        None
        if working_directory is None
        else resolve_directory(working_directory, error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND)
    )
    with naming_executable(kind):
        process = await asyncio.create_subprocess_exec(
            str(executable),
            *args,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    try:
        stdout, stderr = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        raise incompatible(
            kind,
            reason,
            f"{kind.value} CLI failed: {' '.join(args)}",
            returncode=process.returncode,
            stderr=stderr.decode("utf-8", errors="replace")[:500],
        )
    # Some CLIs (prime-agent) print to stderr when not attached to a TTY.
    output = stdout if stdout.strip() else stderr
    return output.decode("utf-8", errors="replace")


async def cli_version(executable: Path, kind: HarnessKind) -> str:
    """What the CLI prints for ``--version``."""
    return await run_cli(
        executable, "--version", kind=kind, reason=IncompatibleReason.VERSION_COMMAND_FAILED
    )
