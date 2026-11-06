"""Workspace permissions for Git-backed Codex sessions."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from tth_types.harness import WorkspaceGrant


def _git_metadata(directory: str) -> list[str]:
    """Blocking; the absolute Git directory and common directory of
    ``directory``, or none when Git finds no repository there."""
    result = subprocess.run(
        [
            "git",
            "-C",
            directory,
            "rev-parse",
            "--path-format=absolute",
            "--git-dir",
            "--git-common-dir",
        ],
        env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if result.returncode:
        return []
    return [str(Path(path).resolve()) for path in result.stdout.splitlines()]


def _granted(cwd: str, grant: WorkspaceGrant) -> dict[str, str]:
    """Exactly what the session's sandbox policy grants, in profile form.

    The working directory is already writable in ``:workspace``; listing it
    again is left out. A worktree's own Git directory must be named: Codex
    keeps it read-only behind the worktree's ``.git`` file otherwise.
    """
    working_directory = Path(cwd).resolve()
    filesystem = {path: "write" for path in grant.writable if Path(path) != working_directory}
    filesystem.update(dict.fromkeys(grant.git_directories, "write"))
    return filesystem


def git_workspace_config(cwd: str, grant: WorkspaceGrant | None = None) -> dict[str, Any] | None:
    """Blocking; allow repository metadata without removing the workspace sandbox.

    Under a sandbox policy, ``grant`` is what the proxy admitted for the
    session: its writable workspace roots, such as linked worktrees of
    companion repositories, and their Git directories. Nothing is discovered
    here, so whatever a session writes into a worktree's Git files cannot
    widen it; what the scope binds read-only inside a granted directory, such
    as a companion's hooks and configuration, stays read-only.

    Without a policy, only the working directory's own repository metadata, as
    Git reports it, is writable; workspace roots stay read-only and no parent
    directory becomes writable. None when there is nothing to add, so the
    session keeps Codex's plain workspace-write sandbox.
    """
    filesystem = (
        _granted(cwd, grant) if grant is not None else dict.fromkeys(_git_metadata(cwd), "write")
    )
    if not filesystem:
        return None
    return {
        "default_permissions": "tth-git-workspace",
        "permissions": {
            "tth-git-workspace": {
                "extends": ":workspace",
                "filesystem": filesystem,
            },
        },
    }
