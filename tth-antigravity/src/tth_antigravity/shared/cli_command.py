"""Run a harness's CLI for its output and say why when it fails."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

from tth_types.enums import ErrorCode, HarnessKind, IncompatibleReason
from tth_types.errors import incompatible, names_process_limit, process_limit_error

from tth_antigravity.shared.compatibility import assert_supported_platform
from tth_antigravity.shared.directories import resolve_directory
from tth_antigravity.shared.paths import naming_executable, resolve_kind_executable
from tth_antigravity.shared.process_tree import spawn_in_process_tree


def locate_cli(kind: HarnessKind, platforms: Sequence[str]) -> Path:
    """``kind``'s CLI, looked for only on a platform it supports: installing it
    would not help on another."""
    assert_supported_platform(sys.platform, platforms, kind=kind)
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
    without the output. One that ran into the sandbox's process limit is
    ``sandbox_unavailable``. A cancelled call kills the command and what it started.
    """
    cwd = (
        None
        if working_directory is None
        else str(
            resolve_directory(working_directory, error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND)
        )
    )
    with naming_executable(kind):
        tree = await spawn_in_process_tree(str(executable), args, cwd=cwd)
    process = tree.process
    try:
        stdout, stderr = await process.communicate()
    except BaseException:
        tree.kill()
        await tree.reap()
        raise
    tree.release()
    if process.returncode != 0:
        message = f"{kind.value} CLI failed: {' '.join(args)}"
        errors = stderr.decode("utf-8", errors="replace")
        failure = {"returncode": process.returncode, "stderr": errors[:500]}
        # It started, but the sandbox had no process left for one of its threads.
        if names_process_limit(errors):
            raise process_limit_error(kind, message, **failure)
        raise incompatible(kind, reason, message, **failure)
    # Some CLIs (prime-agent) print to stderr when not attached to a TTY.
    output = stdout if stdout.strip() else stderr
    return output.decode("utf-8", errors="replace")


async def cli_version(executable: Path, kind: HarnessKind) -> str:
    """What the CLI prints for ``--version``."""
    return await run_cli(
        executable, "--version", kind=kind, reason=IncompatibleReason.VERSION_COMMAND_FAILED
    )
