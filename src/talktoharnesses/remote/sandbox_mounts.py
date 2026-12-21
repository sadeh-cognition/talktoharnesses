"""Mount membership and host-to-sandbox spelling shared by all session paths."""

from __future__ import annotations

import errno
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError

from talktoharnesses.remote.sandbox_workspace import WorkspaceSetupFailed

_WINDOWS_MOUNT_ROOT_RE = re.compile(r"\s*(?:[A-Za-z]:(?=[/\\;:]|$)[^;:]*|[^;:]+)")


def split_mount_roots(raw: str, *, windows: bool | None = None) -> tuple[str, ...]:
    """Split ``TTH_SANDBOX_MOUNT_ROOTS`` into non-empty entries.

    On POSIX, entries are colon-separated. On Windows, semicolons and colons
    both act as separators while preserving drive prefixes such as ``C:\\...``
    or ``C:/...`` so native Windows callers can pass Windows paths as well as
    colon-separated POSIX paths.
    """
    is_windows = sys.platform == "win32" if windows is None else windows
    parts = _WINDOWS_MOUNT_ROOT_RE.findall(raw) if is_windows else raw.split(":")
    return tuple(entry for part in parts if (entry := part.strip()))


def _resolved_strictly(path: str) -> Path | None:
    try:
        return Path(path).resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError, RuntimeError):
        # RuntimeError is how Python <3.13 reports a symlink loop.
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None
        raise


@dataclass(frozen=True)
class MountedPath:
    sandbox: str
    host: Path | None


def resolve_mount(kind: HarnessKind, directory: str, roots: tuple[str, ...]) -> MountedPath:
    """Resolve aliases once, retaining the root spelling used by the bind mount.

    Missing paths and dangling/looping links beneath a configured root are
    admitted so worktrees created later can still be configured.
    """
    try:
        resolved = _resolved_strictly(directory)
        for root in roots:
            resolved_root = _resolved_strictly(root)
            if resolved is not None:
                if resolved_root is not None and resolved.is_relative_to(resolved_root):
                    return MountedPath(
                        str(Path(root) / resolved.relative_to(resolved_root)), resolved
                    )
            elif Path(directory).is_relative_to(root):
                return MountedPath(directory, None)
    except OSError as exc:
        raise WorkspaceSetupFailed(
            "runner_error",
            kind=kind,
            working_directory=directory,
            message=f"could not inspect workspace {directory}: {exc}",
        ) from exc
    raise DomainError(
        ErrorCode.SANDBOX_PATH_NOT_MOUNTED,
        f"{directory} is not mounted into the {kind.value} sandbox",
        details={
            "kind": kind.value,
            "path": directory,
            "mount_roots": [str(Path(root)) for root in roots],
            "reason": "path_not_mounted",
        },
    )
