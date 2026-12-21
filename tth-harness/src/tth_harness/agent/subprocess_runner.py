"""Bounded subprocess execution with process-group teardown for ``tth-harness``."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

_STREAM_CHUNK_BYTES = 8192


@dataclass(frozen=True, slots=True)
class SubprocessResult:
    stdout: bytes
    stderr: bytes
    exit_code: int
    timed_out: bool = False
    truncated: bool = False


def kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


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
        self._active_processes: set[asyncio.subprocess.Process] = set()

    def terminate_all(self) -> None:
        for proc in list(self._active_processes):
            kill_process_tree(proc)

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: float,
        max_capture_bytes: int,
        stop_on_limit: bool = False,
    ) -> SubprocessResult:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd) if cwd is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self._active_processes.add(proc)

        async def _collect() -> tuple[bytes, bytes, bool]:
            on_limit = (lambda: kill_process_tree(proc)) if stop_on_limit else None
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
                kill_process_tree(proc)
                with contextlib.suppress(BaseException):
                    await proc.wait()
                return SubprocessResult(stdout=b"", stderr=b"", exit_code=-1, timed_out=True)
            except BaseException:
                kill_process_tree(proc)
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
            self._active_processes.discard(proc)
