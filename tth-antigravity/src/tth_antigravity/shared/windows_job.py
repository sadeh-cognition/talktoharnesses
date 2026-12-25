"""Windows Job Object helpers for kill-on-close process trees."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

# Typed loosely: pywin32 is Windows-only and may be absent on other platforms.
_HANDLE = Any
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_SUSPENDED = 0x00000004
_PROCESS_SUSPEND_RESUME = 0x0800


def create_kill_on_close_job() -> _HANDLE:
    """Create a Job Object that kills assigned processes when the job is closed."""
    if sys.platform != "win32":  # pragma: no cover
        msg = "Job Objects are Windows-only"
        raise RuntimeError(msg)

    import win32api  # type: ignore[import-untyped]
    import win32job  # type: ignore[import-untyped]

    job = win32job.CreateJobObject(None, "")
    info = win32job.QueryInformationJobObject(
        job,
        win32job.JobObjectExtendedLimitInformation,
    )
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(
        job,
        win32job.JobObjectExtendedLimitInformation,
        info,
    )
    # Keep a reference so the handle is not GC'd unexpectedly; caller owns it.
    _ = win32api
    return job


def assign_process_to_job(job: _HANDLE, process_handle: _HANDLE) -> None:
    if sys.platform != "win32":  # pragma: no cover
        msg = "Job Objects are Windows-only"
        raise RuntimeError(msg)
    import win32job  # type: ignore[import-untyped]

    win32job.AssignProcessToJobObject(job, process_handle)


def resume_process(process_handle: _HANDLE) -> None:
    """Resume a process created with CREATE_SUSPENDED after job assignment."""
    if sys.platform != "win32":  # pragma: no cover
        msg = "process suspension is Windows-only"
        raise RuntimeError(msg)
    status = ctypes.windll.ntdll.NtResumeProcess(int(process_handle))  # type: ignore[attr-defined]
    if status != 0:
        raise OSError(status, "NtResumeProcess failed")


def terminate_job(job: _HANDLE, exit_code: int = 1) -> None:
    if sys.platform != "win32":  # pragma: no cover
        return
    import win32job  # type: ignore[import-untyped]

    with contextlib.suppress(Exception):
        win32job.TerminateJobObject(job, exit_code)


def release_job(job: _HANDLE) -> None:
    """Close the job but let what still runs in it live on, as a command's own
    background processes do."""
    if sys.platform != "win32":  # pragma: no cover
        return
    import win32job  # type: ignore[import-untyped]

    with contextlib.suppress(Exception):
        kind = win32job.JobObjectExtendedLimitInformation
        info = win32job.QueryInformationJobObject(job, kind)
        info["BasicLimitInformation"]["LimitFlags"] &= ~win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, kind, info)
    close_job(job)


def close_job(job: _HANDLE) -> None:
    if sys.platform != "win32":  # pragma: no cover
        return
    import win32api  # type: ignore[import-untyped]

    with contextlib.suppress(Exception):
        win32api.CloseHandle(job)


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
                details={"path": program},
            )


async def create_process_in_job(
    program: str,
    args: Sequence[str],
    *,
    stdin: int | None = None,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[asyncio.subprocess.Process, _HANDLE]:
    """Start ``program`` with piped output in a kill-on-close Job Object.

    It starts suspended and is resumed once the job holds it, so none of its
    children can escape the job.
    """
    if sys.platform != "win32":  # pragma: no cover
        msg = "Job Objects are Windows-only"
        raise RuntimeError(msg)
    check_batch_arguments(program, args)
    process = await asyncio.create_subprocess_exec(
        program,
        *args,
        stdin=stdin,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        creationflags=_CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED,
    )
    job: _HANDLE | None = None
    try:
        import win32api  # type: ignore[import-untyped]
        import win32con  # type: ignore[import-untyped]

        job = create_kill_on_close_job()
        access = win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE | _PROCESS_SUSPEND_RESUME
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
    return process, job
