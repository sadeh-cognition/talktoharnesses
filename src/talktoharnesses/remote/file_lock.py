"""An exclusive lock on a file of the proxy's own, on any platform."""

from __future__ import annotations

import errno
import sys
import time
from typing import IO, Any

from talktoharnesses.remote._posix import flock_exclusive

_POLL_SECONDS = 0.02


def lock_exclusive(file: IO[Any]) -> None:
    """Wait for the exclusive lock on ``file``; closing it releases the lock."""
    if sys.platform == "win32":
        import msvcrt

        while True:
            file.seek(0)
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EDEADLK):
                    raise
            time.sleep(_POLL_SECONDS)
    flock_exclusive(file)
