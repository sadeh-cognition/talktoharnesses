"""Workspace permissions for Git-backed Codex sessions."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tth_types.harness import WorkspaceGrant

# The path-valued toolchain variables the sandbox manager sets in every
# sandbox container (``TOOLCHAIN_ENV`` in the proxy's ``sandbox_workspace``),
# pointing uv, npm, pnpm, corepack and yarn at the ``/data`` volume. A root
# test keeps this list in step with that mapping.
TOOLCHAIN_CACHE_VARIABLES = (
    "UV_CACHE_DIR",
    "UV_PYTHON_INSTALL_DIR",
    "npm_config_cache",
    "COREPACK_HOME",
    "npm_config_store_dir",
    "YARN_CACHE_FOLDER",
)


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


def _toolchain_caches(environ: Mapping[str, str]) -> list[str]:
    """Blocking; the toolchain cache directories ``environ`` names, created.

    Codex cannot create a granted directory whose parent stays read-only, so
    each one is made here, outside the sandbox, before it is granted. Only
    these directories become writable, not the rest of ``/data``, which keeps
    TTH's workspace setup state. Relative values, and directories that cannot
    be created, are left out.
    """
    caches: list[str] = []
    for variable in TOOLCHAIN_CACHE_VARIABLES:
        value = environ.get(variable)
        if not value or not os.path.isabs(value):
            continue
        directory = Path(value)
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        caches.append(str(directory.resolve()))
    return caches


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


def git_workspace_config(
    cwd: str,
    grant: WorkspaceGrant | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Blocking; allow repository metadata and toolchain caches without
    removing the workspace sandbox.

    Under a sandbox policy, ``grant`` is what the proxy admitted for the
    session: its writable workspace roots, such as linked worktrees of
    companion repositories, and their Git directories. Nothing is discovered
    here, so whatever a session writes into a worktree's Git files cannot
    widen it; what the scope binds read-only inside a granted directory, such
    as a companion's hooks and configuration, stays read-only.

    Without a policy, only the working directory's own repository metadata, as
    Git reports it, is writable; workspace roots stay read-only and no parent
    directory becomes writable.

    Either way, the toolchain caches the process environment (``environ``,
    by default ``os.environ``) points uv and the JavaScript package managers
    at are writable, so ``uv run`` or ``npm install`` work without an
    escalation. The session's commands cannot change that environment.

    The profile turns network access on only when the grant says so
    (``WorkspaceGrant.network``): a policy scope's gateway then decides what
    leaves the sandbox, so Codex's own blanket denial would only block what
    the policy allows, such as package downloads and loopback servers a test
    suite binds. Otherwise the sandbox's network is open, and Codex keeps it
    denied.

    None when there is nothing to add, so the session keeps Codex's plain
    workspace-write sandbox.
    """
    granted = (
        _granted(cwd, grant) if grant is not None else dict.fromkeys(_git_metadata(cwd), "write")
    )
    caches = _toolchain_caches(os.environ if environ is None else environ)
    filesystem = granted | dict.fromkeys(caches, "write")
    network = grant is not None and grant.network
    if not filesystem and not network:
        return None
    profile: dict[str, Any] = {"extends": ":workspace", "filesystem": filesystem}
    if network:
        profile["network"] = {"enabled": True}
    return {
        "default_permissions": "tth-git-workspace",
        "permissions": {"tth-git-workspace": profile},
    }
