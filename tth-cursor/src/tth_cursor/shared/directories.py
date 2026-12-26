"""Strict resolution of the directories a harness works in (no creation)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from tth_types.enums import DirectoryReason, ErrorCode
from tth_types.errors import DomainError


def resolve_directory(path: str, *, error_code: ErrorCode) -> Path:
    """Resolve symlinks strictly; require an existing directory. Never create."""
    try:
        resolved = Path(path).resolve(strict=True)
    except PermissionError as exc:
        # A directory above it that cannot be entered.
        raise DomainError(
            error_code,
            f"directory cannot be reached: {path}",
            details={"reason": DirectoryReason.CANNOT_ENTER, "path": path},
        ) from exc
    except OSError as exc:
        raise DomainError(
            error_code,
            f"directory not found: {path}",
            details={"path": path},
        ) from exc
    if not resolved.is_dir():
        raise DomainError(
            error_code,
            f"path is not a directory: {path}",
            details={
                "reason": DirectoryReason.NOT_A_DIRECTORY,
                "path": path,
                "resolved": str(resolved),
            },
        )
    if not effective_access(resolved):
        raise DomainError(
            error_code,
            f"directory cannot be entered: {path}",
            details={
                "reason": DirectoryReason.CANNOT_ENTER,
                "path": path,
                "resolved": str(resolved),
            },
        )
    return resolved


def effective_access(path: Path) -> bool:
    """Check execute (for a directory, enter) permission with the credentials used for ownership."""
    if sys.platform == "win32":
        return os.access(path, os.X_OK)
    try:
        return os.access(path, os.X_OK, effective_ids=True)
    except (NotImplementedError, TypeError):
        st = path.stat()
        mode = st.st_mode
        if st.st_uid == os.geteuid():
            return bool(mode & 0o100)
        if st.st_gid == os.getegid() or st.st_gid in os.getgroups():
            return bool(mode & 0o010)
        return bool(mode & 0o001)
