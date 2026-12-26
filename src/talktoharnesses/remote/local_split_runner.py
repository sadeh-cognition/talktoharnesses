"""Serve one split as an ordinary local process (``TTH_SANDBOX_BACKEND=none``).

:class:`~talktoharnesses.remote.local_splits.LocalSplits` runs this file by path
with the split's own interpreter, so it imports only the standard library and
the split's uvicorn, never ``talktoharnesses``.

The proxy holds the other end of this process's standard input and writes
nothing to it. End of file therefore means the proxy asked for a stop or is
gone, however it ended, and the split shuts down: its sessions close and their
harness processes end. That is also the only graceful stop Windows offers a
process without a console. What outlives the grace period is killed with this
process: on Windows it runs in a Job Object that dies with it, elsewhere it
leads its own process group.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import socket
import sys
import threading
from pathlib import Path
from typing import Any

HOST = "127.0.0.1"
# How long open requests, then the whole shutdown, may take.
REQUEST_GRACE_SECONDS = 3
SHUTDOWN_GRACE_SECONDS = 8.0


def bind(port: int) -> socket.socket:
    """A loopback socket on ``port``, or on a free one when that is taken."""
    for candidate in dict.fromkeys((port, 0)):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if sys.platform != "win32":
            # On Windows the option would let two processes share the port.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((HOST, candidate))
        except OSError:
            listener.close()
            if candidate == 0:
                raise
            continue
        return listener
    raise AssertionError("unreachable: port 0 binds or raises")


def write_port(path: Path, port: int) -> None:
    """Publish the port atomically: the proxy never reads half a number."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(str(port), encoding="ascii")
    os.replace(temporary, path)


def take_stdin() -> int:
    """The proxy's pipe as a private descriptor; standard input becomes empty,
    so no harness inherits, reads or keeps open the pipe."""
    lifeline = os.dup(0)
    os.set_inheritable(lifeline, False)
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, 0)
    os.close(empty)
    return lifeline


def kill_tree() -> None:
    """End this process and everything it started."""
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            if os.getpgrp() == os.getpid():
                os.killpg(os.getpid(), signal.SIGKILL)
    os._exit(1)


def stop_at_end_of_input(lifeline: int, server: Any) -> None:
    """Blocking; shut ``server`` down once the proxy's end of the pipe closes."""
    with contextlib.suppress(OSError):
        while os.read(lifeline, 1024):
            pass
    server.should_exit = True
    deadline = threading.Timer(SHUTDOWN_GRACE_SECONDS, kill_tree)
    deadline.daemon = True
    deadline.start()


def enter_kill_on_close_job() -> None:
    """Windows: tie every descendant's life to this process.

    The Job Object's only handle belongs to this process, so the system closes
    it, and ends the job's processes, whichever way this process ends. ctypes
    rather than pywin32, which not every split depends on.
    """
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    extended_limit_information = 9
    kill_on_job_close = 0x2000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    )
    kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = kill_on_job_close
    job = kernel32.CreateJobObjectW(None, None)
    if (
        not job
        or not kernel32.SetInformationJobObject(
            job, extended_limit_information, ctypes.byref(limits), ctypes.sizeof(limits)
        )
        or not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())
    ):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    # The handle is never closed on purpose: it lives as long as the process.


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="serve one split on loopback")
    parser.add_argument("--app", required=True)
    parser.add_argument("--port-file", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0, help="preferred port")
    args = parser.parse_args(argv)
    lifeline = take_stdin()
    enter_kill_on_close_job()

    import uvicorn

    listener = bind(args.port)
    server = uvicorn.Server(
        uvicorn.Config(args.app, timeout_graceful_shutdown=REQUEST_GRACE_SECONDS)
    )
    threading.Thread(target=stop_at_end_of_input, args=(lifeline, server), daemon=True).start()
    write_port(args.port_file, listener.getsockname()[1])
    server.run(sockets=[listener])
    return 0


if __name__ == "__main__":
    sys.exit(main())
