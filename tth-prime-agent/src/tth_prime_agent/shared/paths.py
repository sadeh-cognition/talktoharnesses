"""Strict path resolution for executables and workspace roots (no creation)."""

from __future__ import annotations

import contextlib
import os
import shutil
import sys
from collections.abc import Generator
from pathlib import Path
from typing import Any

from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError, process_limit_reached

_KIND_EXECUTABLES: dict[HarnessKind, tuple[str, str]] = {
    HarnessKind.PRIME_AGENT: ("prime-agent", "TALKTOHARNESSES_PRIME_AGENT_EXECUTABLE"),
}


def resolve_directory(path: str, *, error_code: ErrorCode) -> Path:
    """Resolve symlinks strictly; require an existing directory. Never create."""
    try:
        resolved = Path(path).resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise DomainError(
            error_code,
            f"directory not found: {path}",
            details={"path": path},
        ) from exc
    if not resolved.is_dir():
        raise DomainError(
            error_code,
            f"path is not a directory: {path}",
            details={"path": path, "resolved": str(resolved)},
        )
    if not _effective_access(resolved):
        raise DomainError(
            error_code,
            f"directory cannot be entered: {path}",
            details={"path": path, "resolved": str(resolved)},
        )
    return resolved


def _program_details(kind: HarnessKind) -> dict[str, str]:
    """What a public message may say about ``kind``'s CLI: its names, never its path.

    ``variable`` is there only when it names the executable in use.
    """
    name, variable = _KIND_EXECUTABLES[kind]
    details = {"kind": kind.value, "executable": name}
    if variable in os.environ:
        details["variable"] = variable
    return details


@contextlib.contextmanager
def naming_executable(kind: HarnessKind) -> Generator[None]:
    """Name ``kind``'s CLI in what fails inside, whether checking it or starting it.

    A refused fork is the sandbox's process limit, not a fault of the CLI.
    """
    try:
        yield
    except DomainError as exc:
        if exc.code in (ErrorCode.INVALID_EXECUTABLE, ErrorCode.EXECUTABLE_OWNER_MISMATCH):
            exc.details.update(_program_details(kind))
        raise
    except OSError as exc:
        if process_limit_reached(exc):
            raise DomainError(
                ErrorCode.SANDBOX_UNAVAILABLE,
                f"no process left to start the {kind.value} CLI: {exc}",
                details={"kind": kind.value, "reason": "process_limit_reached"},
            ) from exc
        raise DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            f"failed to start the {kind.value} CLI: {exc}",
            details={**_program_details(kind), "reason": "spawn_failed"},
        ) from exc


def resolve_kind_executable(kind: HarnessKind) -> Path:
    """Locate the process-bound CLI for ``kind`` from TTH env or PATH."""
    executable = _KIND_EXECUTABLES.get(kind)
    if executable is None:
        raise DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            f"kind {kind.value} does not use an external executable",
            details={"kind": kind.value},
        )
    name, environment_variable = executable
    with naming_executable(kind):
        path = os.environ.get(environment_variable)
        if path is None:
            path = shutil.which(name)
        if path is None:
            raise DomainError(
                ErrorCode.INVALID_EXECUTABLE,
                f"{name} not found on PATH",
                details={"reason": "not_found_on_path", "variable": environment_variable},
            )
        return resolve_executable(path)


def resolve_executable(path: str) -> Path:
    """Resolve executable symlinks; require a regular owned executable file."""
    try:
        resolved = Path(path).resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            f"executable not found: {path}",
            details={"reason": "not_found", "path": path},
        ) from exc

    if not resolved.is_file():
        raise DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            f"executable is not a regular file: {path}",
            details={"reason": "not_a_file", "path": path, "resolved": str(resolved)},
        )

    if not _effective_access(resolved):
        raise DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            f"executable is not executable: {path}",
            details={"reason": "not_executable", "path": path, "resolved": str(resolved)},
        )

    _check_ownership(resolved)
    return resolved


def _effective_access(path: Path) -> bool:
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


def _check_ownership(path: Path) -> None:
    if sys.platform == "win32":
        _check_ownership_windows(path)
        return
    try:
        st = path.stat()
    except OSError as exc:
        raise DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            f"cannot stat executable: {path}",
            details={"reason": "ownership_unreadable", "path": str(path)},
        ) from exc
    if st.st_uid != os.geteuid():
        raise DomainError(
            ErrorCode.EXECUTABLE_OWNER_MISMATCH,
            f"executable owner does not match effective UID: {path}",
            details={
                "reason": "owner_mismatch",
                "path": str(path),
                "owner_uid": st.st_uid,
                "euid": os.geteuid(),
            },
        )


def _windows_file_and_token_sids(path: Path) -> tuple[Any, Any]:
    """Return (file_owner_sid, current_user_sid). Isolated for pywin32 typing."""
    import win32api  # type: ignore[import-not-found,import-untyped]
    import win32security  # type: ignore[import-not-found,import-untyped]

    api: Any = win32api
    sec: Any = win32security
    sd = sec.GetFileSecurity(str(path), sec.OWNER_SECURITY_INFORMATION)
    owner_sid = sd.GetSecurityDescriptorOwner()
    process = api.GetCurrentProcess()
    token = sec.OpenProcessToken(process, sec.TOKEN_QUERY)
    try:
        user_sid = sec.GetTokenInformation(token, sec.TokenUser)[0]
    finally:
        with contextlib.suppress(Exception):
            api.CloseHandle(token)
    return owner_sid, user_sid


def _check_ownership_windows(path: Path) -> None:
    """Compare current-token SID to the file owner SID via pywin32."""
    try:
        owner_sid, user_sid = _windows_file_and_token_sids(path)
    except ImportError as exc:  # pragma: no cover - Windows-only dependency
        raise DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            "pywin32 is required for Windows executable ownership checks",
            details={"reason": "pywin32_missing", "path": str(path)},
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise DomainError(
            ErrorCode.INVALID_EXECUTABLE,
            f"cannot read Windows file ownership: {path}",
            details={"reason": "ownership_unreadable", "path": str(path)},
        ) from exc

    if owner_sid != user_sid:
        raise DomainError(
            ErrorCode.EXECUTABLE_OWNER_MISMATCH,
            f"executable owner SID does not match current token: {path}",
            details={"reason": "owner_mismatch", "path": str(path)},
        )


def resolve_launch_paths(
    *,
    executable_path: str,
    working_directory: str,
    workspace_roots: tuple[str, ...],
) -> tuple[Path, Path, tuple[Path, ...]]:
    """Resolve executable, working directory, and all workspace roots."""
    executable = resolve_executable(executable_path)
    workdir = resolve_directory(
        working_directory,
        error_code=ErrorCode.WORKING_DIRECTORY_NOT_FOUND,
    )
    roots: list[Path] = []
    for root in workspace_roots:
        roots.append(resolve_directory(root, error_code=ErrorCode.WORKSPACE_ROOT_NOT_FOUND))
    return executable, workdir, tuple(roots)
