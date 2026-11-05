"""Resolve repository identity on the host before admitting sandbox mounts."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


def repository_directory(root: Path) -> str | None:
    """Blocking; the common Git directory of the repository ``root`` is in."""
    found = git_directories(root)
    return found[1] if found is not None else None


def main_checkout_git_directory(checkout: str | Path) -> str:
    """The common Git directory of the main checkout at ``checkout``.

    Derived, never discovered: a sandbox can write a companion repository's
    Git directory, so what Git reports for its checkout is not trusted.
    """
    return str(Path(checkout) / ".git")


def git_directories(path: Path) -> tuple[str, str] | None:
    """Blocking; the Git directory of the checkout ``path`` is in and its
    repository's common Git directory, or None outside a repository.

    The two differ in a linked worktree and match in the main checkout.
    """
    result = subprocess.run(
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(path),
            "rev-parse",
            "--path-format=absolute",
            "--git-dir",
            "--git-common-dir",
        ],
        env={
            **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    lines = result.stdout.splitlines()
    if result.returncode != 0 or len(lines) != 2:
        return None
    git_dir, common = (str(Path(line).resolve()) for line in lines)
    return git_dir, common
