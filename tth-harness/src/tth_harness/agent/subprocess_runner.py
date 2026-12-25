"""Bounded subprocess execution with process-group teardown for ``tth-harness``."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from tth_harness.shared.windows_job import (
    create_process_in_job,
    release_job,
    terminate_job,
)

_STREAM_CHUNK_BYTES = 8192


@dataclass(frozen=True, slots=True)
class SubprocessResult:
    stdout: bytes
    stderr: bytes
    exit_code: int
    timed_out: bool = False
    truncated: bool = False


class _Child(NamedTuple):
    process: asyncio.subprocess.Process
    # The Job Object that holds its whole tree; Windows has no process groups.
    job: object | None


async def _start(argv: Sequence[str], cwd: str | None) -> _Child:
    # Nothing answers a command that reads its input.
    if sys.platform == "win32":
        program, *args = argv
        return _Child(
            *await create_process_in_job(program, args, stdin=asyncio.subprocess.DEVNULL, cwd=cwd)
        )
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    return _Child(process, None)


def _kill_tree(child: _Child) -> None:
    if child.process.returncode is not None:
        return
    if sys.platform == "win32":
        terminate_job(child.job)
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(child.process.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        child.process.kill()


async def _read_stream_capped(
    stream: asyncio.StreamReader | None,
    limit: int,
    *,
    on_limit: Callable[[], None] | None = None,
) -> tuple[bytes, bool]:
    """Read from ``stream`` retaining at most ``limit`` bytes in memory.

    When ``on_limit`` is supplied, exceeding ``limit`` invokes it (to terminate
    the producer so sibling pipes hit EOF) and stops reading immediately;
    otherwise excess bytes are drained and discarded so the child exits cleanly.
    """
    if stream is None:
        return b"", False
    captured = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(_STREAM_CHUNK_BYTES)
        if not chunk:
            break
        remaining = limit - len(captured)
        if remaining > 0:
            captured.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
        else:
            truncated = True
        if truncated and on_limit is not None:
            on_limit()
            break
    return bytes(captured), truncated


class SubprocessRunner:
    """Runs child processes in isolated process groups with capped capture and cleanup."""

    def __init__(self) -> None:
        self._active: set[_Child] = set()

    def terminate_all(self) -> None:
        for child in list(self._active):
            _kill_tree(child)

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: float,
        max_capture_bytes: int,
        stop_on_limit: bool = False,
    ) -> SubprocessResult:
        child = await _start(argv, str(cwd) if cwd is not None else None)
        proc = child.process
        self._active.add(child)

        async def _collect() -> tuple[bytes, bytes, bool]:
            on_limit = (lambda: _kill_tree(child)) if stop_on_limit else None
            stdout_task = asyncio.create_task(
                _read_stream_capped(proc.stdout, max_capture_bytes, on_limit=on_limit)
            )
            stderr_task = asyncio.create_task(
                _read_stream_capped(proc.stderr, max_capture_bytes, on_limit=on_limit)
            )
            try:
                (stdout_b, out_trunc), (stderr_b, err_trunc) = await asyncio.gather(
                    stdout_task, stderr_task
                )
            except BaseException:
                stdout_task.cancel()
                stderr_task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
                raise
            await proc.wait()
            return stdout_b, stderr_b, out_trunc or err_trunc

        try:
            try:
                stdout_b, stderr_b, truncated = await asyncio.wait_for(_collect(), timeout=timeout)
            except TimeoutError:
                _kill_tree(child)
                with contextlib.suppress(BaseException):
                    await proc.wait()
                return SubprocessResult(stdout=b"", stderr=b"", exit_code=-1, timed_out=True)
            except BaseException:
                _kill_tree(child)
                with contextlib.suppress(BaseException):
                    await proc.wait()
                raise
            return SubprocessResult(
                stdout=stdout_b,
                stderr=stderr_b,
                exit_code=proc.returncode if proc.returncode is not None else -1,
                truncated=truncated,
            )
        finally:
            self._active.discard(child)
            if child.job is not None:
                release_job(child.job)
