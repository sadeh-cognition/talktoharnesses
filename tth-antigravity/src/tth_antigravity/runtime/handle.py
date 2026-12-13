"""ProcessHandle — supervised process without exposing the platform object."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from tth_types.process import (
    ProcessEvent,
    ProcessExitedEvent,
    ProcessForcedTerminationEvent,
    ProcessSilenceWarningEvent,
    ProcessStartedEvent,
    ProcessStderrTruncatedEvent,
)

from tth_antigravity.shared.policy import RuntimePolicy
from tth_antigravity.shared.redaction import StreamingTextRedactor

STDERR_RETENTION_BYTES = 10 * 1024 * 1024

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ForcedTermination:
    reason: str | None = None


class ProcessHandle:
    """Async handle over a supervised child process.

    Stdout is an opaque single-consumer byte stream. Stderr is redacted and
    retained (newest 10 MiB of valid UTF-8). Lifecycle events never carry
    stdout bytes.
    """

    def __init__(
        self,
        *,
        process_id: UUID,
        process: asyncio.subprocess.Process,
        policy: RuntimePolicy,
        redactor: StreamingTextRedactor,
        job: Any | None = None,
        on_lifecycle: Callable[[ProcessEvent], None] | None = None,
    ) -> None:
        self.process_id = process_id
        self._process = process
        self._policy = policy
        self._redactor = redactor
        self._job = job
        self._on_lifecycle = on_lifecycle

        # Bytes, so appending a chunk costs the chunk, not the retained tail.
        self._stderr_tail = bytearray()
        self._stderr_text: str | None = ""
        self._stderr_truncated = False
        self._stdout_consumer_taken = False
        self._events_consumer_taken = False
        self._shutdown_task: asyncio.Task[None] | None = None
        self._tree_terminated = False
        self._forced: _ForcedTermination | None = None
        self._exit_code: int | None = None
        self._exit_event = asyncio.Event()
        self._last_stdout_at = time.monotonic()
        self._silence_episode_active = False
        self.stdout_bytes = 0
        self.stdout_reads = 0

        self._event_q: asyncio.Queue[ProcessEvent | None] = asyncio.Queue()
        self._tasks: list[asyncio.Task[None]] = []
        self._stderr_task: asyncio.Task[None]

        self._emit(ProcessStartedEvent(process_id=process_id, pid=process.pid))

        self._stderr_task = asyncio.create_task(self._read_stderr(), name="stderr-reader")
        self._tasks.append(self._stderr_task)
        self._tasks.append(asyncio.create_task(self._watch_exit(), name="exit-watcher"))
        self._tasks.append(asyncio.create_task(self._silence_watch(), name="silence-watch"))

    @property
    def pid(self) -> int | None:
        return self._process.pid

    @property
    def redacted_stderr_tail(self) -> str:
        if self._stderr_text is None:
            self._stderr_text = self._stderr_tail.decode("utf-8", errors="replace")
        return self._stderr_text

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    @property
    def forced(self) -> bool:
        return self._forced is not None

    @property
    def forced_reason(self) -> str | None:
        return self._forced.reason if self._forced is not None else None

    @property
    def stderr_truncated(self) -> bool:
        return self._stderr_truncated

    @property
    def retained_stderr_bytes(self) -> int:
        return len(self._stderr_tail)

    def _emit(self, event: ProcessEvent) -> None:
        self._event_q.put_nowait(event)
        if self._on_lifecycle is not None:
            self._on_lifecycle(event)

    async def write_stdin(self, data: bytes) -> None:
        if self._process.stdin is None:
            msg = "stdin is not available"
            raise RuntimeError(msg)
        self._process.stdin.write(data)
        await self._process.stdin.drain()

    async def close_stdin(self) -> None:
        """Close stdin so protocols with EOF shutdown can exit cleanly."""
        if self._process.stdin is not None:
            self._process.stdin.close()

    def stdout(self) -> AsyncIterator[bytes]:
        if self._stdout_consumer_taken:
            msg = "stdout stream allows a single consumer"
            raise RuntimeError(msg)
        self._stdout_consumer_taken = True
        return self._stdout_iter()

    async def _stdout_iter(self) -> AsyncIterator[bytes]:
        assert self._process.stdout is not None
        while chunk := await self._process.stdout.read(65536):
            self._last_stdout_at = time.monotonic()
            self.stdout_bytes += len(chunk)
            self.stdout_reads += 1
            if self._silence_episode_active:
                logger.info(
                    "process %s stdout resumed after silence (pid=%s bytes_total=%d)",
                    self.process_id,
                    self._process.pid,
                    self.stdout_bytes,
                )
            self._silence_episode_active = False
            yield chunk
        logger.info(
            "process %s stdout reached EOF (pid=%s reads=%d bytes_total=%d)",
            self.process_id,
            self._process.pid,
            self.stdout_reads,
            self.stdout_bytes,
        )

    def events(self) -> AsyncIterator[ProcessEvent]:
        if self._events_consumer_taken:
            msg = "events stream allows a single consumer"
            raise RuntimeError(msg)
        self._events_consumer_taken = True
        return self._events_iter()

    async def _events_iter(self) -> AsyncIterator[ProcessEvent]:
        while True:
            event = await self._event_q.get()
            if event is None:
                return
            yield event

    async def wait(self) -> int | None:
        await self._exit_event.wait()
        return self._exit_code

    async def interrupt(self) -> None:
        """Send a graceful interrupt (SIGINT / CTRL_BREAK) to the process group."""
        if self._process.returncode is not None:
            return
        await self._signal_group(graceful=True)

    async def close(self) -> None:
        await self.shutdown(
            timeout=self._policy.graceful_close_timeout + 2 * self._policy.terminate_escalation + 2
        )

    async def force_terminate(self, *, reason: str | None = "forced") -> None:
        if not self._tree_terminated:
            if self._process.returncode is None:
                self._forced = _ForcedTermination(reason)
            if self._shutdown_task is not None:
                await self._kill_tree(hard=True)
        await self.shutdown(timeout=self._policy.terminate_escalation + 1)

    async def shutdown(self, *, timeout: float = 5.0) -> None:
        """Bound shutdown and always finalize, even if a caller is cancelled.

        All callers join one owned task. Cancellation is re-raised only after
        its cleanup finishes, so repeated calls cannot abandon pipe resources.
        """
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(
                self._shutdown(timeout), name="process-shutdown"
            )
        cancelled = False
        while not self._shutdown_task.done():
            try:
                await asyncio.shield(self._shutdown_task)
            except asyncio.CancelledError:
                cancelled = True
        self._shutdown_task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _shutdown(self, timeout: float) -> None:
        try:
            async with asyncio.timeout(timeout):
                if self._process.returncode is None and self._forced is not None:
                    await self._kill_tree()
                elif self._process.returncode is None:
                    await self._signal_group(graceful=True)
                    try:
                        await asyncio.wait_for(
                            self._process.wait(), timeout=self._policy.graceful_close_timeout
                        )
                    except TimeoutError:
                        self._forced = _ForcedTermination("graceful_close_timeout")
                        await self._kill_tree()
                # Root exit does not establish that its process group/job is empty.
                await self._kill_tree(hard=True)
                await self.wait()
        except TimeoutError:
            if self._process.returncode is None:
                self._forced = _ForcedTermination("shutdown_timeout")
                await self._kill_tree(hard=True)
        finally:
            try:
                await self._kill_tree(hard=True)
            finally:
                await self._finalize()

    async def _finalize(self) -> None:
        pending = [task for task in self._tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        if self._process.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                self._process.kill()
        # asyncio.Process has no public pipe-close API. Closing its transport
        # releases stdout/stderr even when a descendant still holds their writers.
        cast(Any, self._process)._transport.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._process.wait(), timeout=1.0)
        if self._job is not None:
            from tth_antigravity.runtime.windows_job import close_job

            close_job(self._job)
            self._job = None
        self._publish_exit(self._process.returncode)

    def _publish_exit(self, code: int | None) -> None:
        if self._exit_event.is_set():
            return
        self._exit_code = code
        if self._forced is not None:
            self._emit(
                ProcessForcedTerminationEvent(
                    process_id=self.process_id,
                    reason=self._forced.reason,
                )
            )
        else:
            self._emit(ProcessExitedEvent(process_id=self.process_id, exit_code=code))
        self._exit_event.set()
        self._event_q.put_nowait(None)

    async def _read_stderr(self) -> None:
        assert self._process.stderr is not None
        try:
            while True:
                raw = await self._process.stderr.read(65536)
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace")
                redacted = self._redactor.feed(text)
                if redacted:
                    self._append_stderr(redacted)
        finally:
            tail = self._redactor.flush()
            if tail:
                self._append_stderr(tail)

    def _append_stderr(self, text: str) -> None:
        tail = self._stderr_tail
        tail += text.encode("utf-8")
        self._stderr_text = None
        excess = len(tail) - STDERR_RETENTION_BYTES
        if excess > 0:
            # Keep the newest bytes, starting at a character boundary.
            while excess < len(tail) and tail[excess] & 0xC0 == 0x80:
                excess += 1
            del tail[:excess]
            if not self._stderr_truncated:
                self._stderr_truncated = True
                self._emit(
                    ProcessStderrTruncatedEvent(
                        process_id=self.process_id,
                        retained_bytes=len(tail),
                    )
                )

    async def _watch_exit(self) -> None:
        code = await self._process.wait()
        # Stderr is part of the terminal process checkpoint. Drain it, including
        # the streaming redactor carry, before publishing the terminal event.
        await self._stderr_task
        self._publish_exit(code)

    async def _silence_watch(self) -> None:
        interval = min(0.05, self._policy.silence_warning / 4)
        try:
            while not self._exit_event.is_set():
                await asyncio.sleep(interval)
                if self._exit_event.is_set():
                    return
                idle = time.monotonic() - self._last_stdout_at
                if idle >= self._policy.silence_warning and not self._silence_episode_active:
                    self._silence_episode_active = True
                    logger.warning(
                        "process %s silent on stdout for %.0fs (pid=%s reads=%d bytes_total=%d "
                        "returncode=%s)",
                        self.process_id,
                        idle,
                        self._process.pid,
                        self.stdout_reads,
                        self.stdout_bytes,
                        self._process.returncode,
                    )
                    self._emit(ProcessSilenceWarningEvent(process_id=self.process_id))
        except asyncio.CancelledError:
            return

    async def _signal_group(self, *, graceful: bool) -> None:
        if self._process.returncode is not None:
            return
        pid = self._process.pid
        if sys.platform == "win32":
            # CREATE_NEW_PROCESS_GROUP: CTRL_BREAK_EVENT is the portable interrupt.
            ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
            if ctrl_break is not None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    self._process.send_signal(ctrl_break)
            return
        sig = signal.SIGINT if graceful else signal.SIGTERM
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, sig)

    async def _kill_tree(self, *, hard: bool = False) -> None:
        if self._tree_terminated:
            return
        pid = self._process.pid
        if sys.platform == "win32":
            if self._job is not None:
                from tth_antigravity.runtime.windows_job import terminate_job

                terminate_job(self._job, 1)
            if self._process.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    self._process.kill()
            self._tree_terminated = True
            return
        # The session/group is owned independently of its original leader.
        # Even if TERM reaps the leader, descendants can still ignore TERM.
        if not hard:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGTERM)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._process.wait(), timeout=self._policy.terminate_escalation
                )
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
        self._tree_terminated = True
