"""Secure process supervisor — direct exec, no shell."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from uuid import uuid4

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import HarnessCapabilities, LaunchSnapshot
from tth_types.process import ProcessEvent

from tth_antigravity.runtime.handle import ProcessHandle
from tth_antigravity.runtime.spec import ProcessSpec
from tth_antigravity.shared.paths import resolve_launch_paths
from tth_antigravity.shared.policy import RuntimePolicy
from tth_antigravity.shared.redaction import StreamingTextRedactor


class ProcessSupervisor:
    """Spawn and supervise harness child processes under a runtime policy."""

    def __init__(
        self,
        policy: RuntimePolicy | None = None,
        *,
        redaction_patterns: Sequence[str] = (),
    ) -> None:
        self.policy = policy or RuntimePolicy()
        self._redaction_patterns = tuple(redaction_patterns)
        self._closing = False
        self._shutdown_task: asyncio.Task[None] | None = None
        self._creation_tasks: set[
            asyncio.Task[tuple[asyncio.subprocess.Process, object | None]]
        ] = set()
        self._late_cleanup_tasks: set[asyncio.Task[None]] = set()

    def build_launch_snapshot(
        self,
        *,
        executable_path: str,
        working_directory: str,
        workspace_roots: tuple[str, ...] = (),
        capabilities: HarnessCapabilities,
        model: str | None,
        mode: str | None,
        adapter_version: str,
        effort: str | None = None,
    ) -> LaunchSnapshot:
        """Resolve paths (no creation) and build an immutable launch snapshot."""
        executable, workdir, roots = resolve_launch_paths(
            executable_path=executable_path,
            working_directory=working_directory,
            workspace_roots=workspace_roots,
        )
        return LaunchSnapshot(
            resolved_executable=str(executable),
            harness_version=capabilities.version,
            working_directory=str(workdir),
            workspace_roots=tuple(str(r) for r in roots),
            model=model,
            mode=mode,
            effort=effort,
            adapter_version=adapter_version,
            capabilities=capabilities,
        )

    async def spawn(
        self,
        spec: ProcessSpec,
        *,
        on_lifecycle: Callable[[ProcessEvent], None] | None = None,
        redaction_patterns: Sequence[str] | None = None,
    ) -> ProcessHandle:
        """Launch ``resolved_executable + argv`` under creation timeout."""
        if self._closing:
            raise RuntimeError("process supervisor is shut down")
        launch = spec.launch
        if not launch.resolved_executable:
            raise DomainError(
                ErrorCode.INVALID_EXECUTABLE,
                "launch snapshot missing resolved_executable",
            )
        executable = Path(launch.resolved_executable)
        # Re-validate security on the resolved path at spawn time.
        from tth_antigravity.shared.paths import resolve_directory, resolve_executable

        resolve_executable(str(executable))
        resolve_directory(
            launch.working_directory,
            error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND,
        )
        for root in launch.workspace_roots:
            resolve_directory(root, error_code=ErrorCode.WORKSPACE_ROOT_NOT_FOUND)

        patterns = (
            self._redaction_patterns if redaction_patterns is None else tuple(redaction_patterns)
        )
        redactor = StreamingTextRedactor(patterns)

        creation = asyncio.create_task(
            self._create_process(spec),
            name=f"create-process-{spec.process_id}",
        )
        self._creation_tasks.add(creation)
        try:
            process, job = await asyncio.wait_for(
                asyncio.shield(creation),
                timeout=self.policy.creation_timeout,
            )
        except TimeoutError as exc:
            self._schedule_late_cleanup(creation)
            self._creation_tasks.discard(creation)
            raise DomainError(
                ErrorCode.RUNTIME_TIMEOUT,
                "process creation timed out",
                details={"process_id": str(spec.process_id)},
            ) from exc
        except asyncio.CancelledError:
            self._schedule_late_cleanup(creation)
            self._creation_tasks.discard(creation)
            raise
        except Exception:
            self._creation_tasks.discard(creation)
            raise

        if self._closing:
            self._schedule_late_cleanup(creation)
            self._creation_tasks.discard(creation)
            raise RuntimeError("process supervisor shut down during creation")

        self._creation_tasks.discard(creation)
        return ProcessHandle(
            process_id=spec.process_id,
            process=process,
            policy=self.policy,
            redactor=redactor,
            job=job,
            on_lifecycle=on_lifecycle,
        )

    def _schedule_late_cleanup(
        self,
        creation: asyncio.Task[tuple[asyncio.subprocess.Process, object | None]],
    ) -> None:
        cleanup = asyncio.create_task(
            self._cleanup_late_creation(creation),
            name="late-process-cleanup",
        )
        self._late_cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(self._late_cleanup_tasks.discard)

    def stop_admission(self) -> None:
        """Reject new spawns before independent shutdown drains are scheduled."""
        self._closing = True

    async def shutdown(self) -> None:
        """Stop admission and drain shielded creation and its late cleanup.

        Creation cannot safely be abandoned: it may produce a child after the
        caller times out. The lifecycle owner waits until that child is reaped.
        """
        self.stop_admission()
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(
                self._drain_creation(), name="supervisor-shutdown"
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

    async def _drain_creation(self) -> None:
        while self._creation_tasks or self._late_cleanup_tasks:
            await asyncio.gather(
                *self._creation_tasks, *self._late_cleanup_tasks, return_exceptions=True
            )
            # Spawn may still need to transfer a completed creation to cleanup.
            await asyncio.sleep(0)

    async def _cleanup_late_creation(
        self,
        creation: asyncio.Task[tuple[asyncio.subprocess.Process, object | None]],
    ) -> None:
        try:
            process, job = await creation
        except (asyncio.CancelledError, Exception):
            return
        handle = ProcessHandle(
            process_id=uuid4(),
            process=process,
            policy=self.policy,
            redactor=StreamingTextRedactor(self._redaction_patterns),
            job=job,
        )
        await handle.force_terminate(reason="late_creation")

    async def _create_process(
        self,
        spec: ProcessSpec,
    ) -> tuple[asyncio.subprocess.Process, object | None]:
        assert spec.launch.resolved_executable is not None
        program = spec.launch.resolved_executable
        args = list(spec.argv)
        cwd = spec.launch.working_directory
        env = {**os.environ, **spec.environment} if spec.environment else None

        if sys.platform == "win32":
            return await self._create_process_windows(program, args, cwd, env)
        process = await asyncio.create_subprocess_exec(
            program,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
        return process, None

    async def _create_process_windows(
        self,
        program: str,
        args: list[str],
        cwd: str,
        env: dict[str, str] | None = None,
    ) -> tuple[asyncio.subprocess.Process, object]:
        """Create suspended process, attach kill-on-close Job Object, resume.

        Pass CREATE_SUSPENDED through asyncio's creation flags, attach the Job
        Object, and resume only after assignment succeeds.
        """
        import subprocess

        from tth_antigravity.runtime.windows_job import (
            assign_process_to_job,
            close_job,
            create_kill_on_close_job,
            resume_process,
        )

        creationflags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)) | int(
            getattr(subprocess, "CREATE_SUSPENDED", 0x00000004)
        )
        process = await asyncio.create_subprocess_exec(
            program,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            creationflags=creationflags,
        )
        job: object | None = None
        try:
            import win32api  # type: ignore[import-untyped]
            import win32con  # type: ignore[import-untyped]

            job = create_kill_on_close_job()
            access = win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE | 0x0800
            handle = win32api.OpenProcess(access, False, process.pid)
            try:
                assign_process_to_job(job, handle)
                resume_process(handle)
            finally:
                win32api.CloseHandle(handle)
        except Exception:
            # A suspended child must never escape supervision.
            if job is not None:
                close_job(job)
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()
            with contextlib.suppress(Exception):
                await process.wait()
            raise
        assert job is not None
        return process, job
