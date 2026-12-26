"""Run a harness's CLI for its output and say why when it fails."""

from __future__ import annotations

import asyncio
from pathlib import Path

from tth_types.enums import ErrorCode, HarnessKind, IncompatibleReason
from tth_types.errors import DomainError

from tth_prime_agent.shared.directories import resolve_directory
from tth_prime_agent.shared.paths import naming_executable


async def run_cli(
    executable: Path,
    *args: str,
    kind: HarnessKind,
    reason: IncompatibleReason,
    working_directory: str | None = None,
) -> str:
    """The output of ``executable *args``.

    A command that exits with an error is ``provider_incompatible`` for
    ``reason``, which ``public_message`` words. A cancelled call leaves no
    process behind.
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
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            f"{kind.value} CLI failed: {' '.join(args)}",
            details={
                "reason": reason,
                "harness": kind.value,
                "returncode": process.returncode,
                "stderr": stderr.decode("utf-8", errors="replace")[:500],
            },
        )
    # Some CLIs (prime-agent) print to stderr when not attached to a TTY.
    output = stdout if stdout.strip() else stderr
    return output.decode("utf-8", errors="replace")


async def cli_version(executable: Path, kind: HarnessKind) -> str:
    """What the CLI prints for ``--version``."""
    return await run_cli(
        executable, "--version", kind=kind, reason=IncompatibleReason.VERSION_COMMAND_FAILED
    )
