"""POSIX-only host guards for TalkToHarnesses' sandbox runtime.

The TalkToHarnesses client, shared types, and sandbox configuration helpers
import and run on any platform, including Windows. The host/proxy runtime
itself manages Linux Docker sandboxes via POSIX file locks, Unix domain
sockets, and host UID/GID mapping, so on Windows it runs in Docker (or WSL2).
"""

from __future__ import annotations

import os
import sys
from typing import IO, Any

POSIX_HOST_REQUIRED_MESSAGE = (
    "TalkToHarnesses host runtime requires a POSIX host (Linux/macOS); "
    "on Windows, run it in Docker or WSL2."
)


def ensure_posix_host() -> None:
    """Fail fast when host-only sandbox runtime code is invoked on Windows."""
    if sys.platform == "win32":
        raise RuntimeError(POSIX_HOST_REQUIRED_MESSAGE)


def flock_exclusive(file: IO[Any], *, blocking: bool = True) -> bool:
    """Acquire an exclusive POSIX ``flock`` on ``file``; return ``False`` when busy."""
    ensure_posix_host()
    import fcntl

    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    try:
        fcntl.flock(file, flags)
    except BlockingIOError:
        return False
    return True


def host_uid_gid() -> tuple[int, int]:
    """Return the POSIX ``(uid, gid)`` for Docker image build arguments."""
    ensure_posix_host()
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if getuid is None or getgid is None:
        raise RuntimeError(POSIX_HOST_REQUIRED_MESSAGE)
    return int(getuid()), int(getgid())
