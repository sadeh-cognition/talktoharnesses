"""Cross-platform process-tree spawn and teardown helpers."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from tth_types.enums import ErrorCode, ExecutableReason
from tth_types.errors import DomainError

from tth_prime_agent.shared.windows_job import (
    close_job,
    create_process_in_job,
    release_job,
    terminate_job,
)

# How long a killed root may take to be reaped once its pipes are closed.
_REAP_TIMEOUT = 1.0

# What cmd.exe acts on in a batch file's arguments, quoted or not.
_BATCH_UNSAFE = frozenset('%!^&|<>"\r\n')


def check_batch_arguments(program: str, args: Sequence[str]) -> None:
    """Refuse arguments a ``.cmd`` or ``.bat`` launcher, such as npm's, would
    not pass on as they are: cmd.exe expands variables and runs commands in them."""
    if not program.lower().endswith((".cmd", ".bat")):
        return
    for arg in args:
        if not _BATCH_UNSAFE.isdisjoint(arg):
            raise DomainError(
                ErrorCode.INVALID_EXECUTABLE,
                f"cannot pass {arg!r} through the batch file {program}; "
                "name the program it starts instead",
                details={"reason": ExecutableReason.BATCH_FILE_UNSAFE_ARGS, "path": program},
            )


@dataclass(slots=True, eq=False)
class ProcessTree:
    """Handle for a child process and its platform-managed descendant tree."""

    process: asyncio.subprocess.Process
    job: Any | None = None
    terminated: bool = False

    def signal_group(self, *, graceful: bool) -> None:
        """Send a graceful interrupt or terminate signal to the process group."""
        if self.process.returncode is not None:
            return
        if sys.platform == "win32":
            # CREATE_NEW_PROCESS_GROUP: CTRL_BREAK_EVENT is the portable interrupt.
            ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
            if ctrl_break is not None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    self.process.send_signal(ctrl_break)
            return
        sig = signal.SIGINT if graceful else signal.SIGTERM
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(self.process.pid, sig)

    def kill(self) -> None:
        """Force-terminate the entire process tree, even after the root has exited."""
        if self.terminated:
            return
        if sys.platform == "win32":
            if self.job is not None:
                terminate_job(self.job, 1)
            if self.process.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    self.process.kill()
            self.terminated = True
            return
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(self.process.pid, signal.SIGKILL)
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                self.process.kill()
        self.terminated = True

    async def terminate(self, *, escalation_timeout: float, hard: bool = False) -> None:
        """Escalate SIGTERM -> SIGKILL on POSIX, or kill the tree immediately on Windows."""
        if self.terminated:
            return
        if sys.platform == "win32" or hard:
            self.kill()
            return
        # The session/group is owned independently of its original leader.
        # Even if TERM reaps the leader, descendants can still ignore TERM.
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(self.process.pid, signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.process.wait(), timeout=escalation_timeout)
        self.kill()

    async def reap(self) -> None:
        """Wait for the killed root and let go of its pipes and job.

        A descendant that left the group, and so outlived ``kill``, may hold the
        pipes open; asyncio would wait for it. ``asyncio.subprocess.Process`` has no
        public way to close them, so this closes its transport.
        """
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                self.process.kill()
        cast(Any, self.process)._transport.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.process.wait(), timeout=_REAP_TIMEOUT)
        self.close()

    def close(self) -> None:
        """Close the Windows Job Object (killing any remaining members)."""
        if self.job is not None:
            close_job(self.job)
            self.job = None

    def release(self) -> None:
        """Release the Windows Job Object without killing surviving background children."""
        if self.job is not None:
            release_job(self.job)
            self.job = None


async def spawn_in_process_tree(
    program: str,
    args: Sequence[str],
    *,
    stdin: int | None = None,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
) -> ProcessTree:
    """Spawn ``program`` in an isolated POSIX session or Windows kill-on-close Job Object.

    A cancelled call first finishes the spawn and then ends the whole tree. Left to
    itself, asyncio kills only the root, and waits for a child that holds its pipes.
    """
    spawning = asyncio.create_task(_spawn(program, args, stdin=stdin, cwd=cwd, env=env))
    try:
        return await asyncio.shield(spawning)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):  # a failed spawn left nothing to end
            tree = await spawning
            tree.kill()
            await tree.reap()
        raise


async def _spawn(
    program: str,
    args: Sequence[str],
    *,
    stdin: int | None,
    cwd: str | None,
    env: Mapping[str, str] | None,
) -> ProcessTree:
    if sys.platform == "win32":
        check_batch_arguments(program, args)
        process, job = await create_process_in_job(program, args, stdin=stdin, cwd=cwd, env=env)
        return ProcessTree(process=process, job=job)
    process = await asyncio.create_subprocess_exec(
        program,
        *args,
        stdin=stdin,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    return ProcessTree(process=process, job=None)
