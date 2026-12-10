"""Git repositories and saved sandbox policies for policy and scope tests."""

from __future__ import annotations

import atexit
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4

from tth_types.sandbox import SandboxPolicy, SandboxPolicyRevision, SaveSandboxPolicy

from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore

_TEMPLATE_DIR: tempfile.TemporaryDirectory[str] | None = None


def _git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)


def _create_repo(path: Path, *init: str) -> Path:
    path.mkdir(parents=True)
    _git("init", "-b", "main", *init, str(path))
    _git(
        "-C",
        str(path),
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    return path


def _template_repo() -> Path:
    global _TEMPLATE_DIR
    if _TEMPLATE_DIR is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="tth-git-template-")
        try:
            _create_repo(Path(temp_dir.name) / "repo")
        except BaseException:
            temp_dir.cleanup()
            raise
        _TEMPLATE_DIR = temp_dir
        atexit.register(temp_dir.cleanup)
    return Path(_TEMPLATE_DIR.name) / "repo"


def git_repo(path: Path, *init: str) -> Path:
    """A new repository at ``path`` (created) with one commit; ``init`` are
    extra ``git init`` options."""
    if not init:
        shutil.copytree(_template_repo(), path)
        return path
    return _create_repo(path, *init)


def git_worktree(repository: Path, path: Path, branch: str) -> Path:
    """A linked worktree of ``repository`` at ``path``, on a new ``branch``."""
    _git("-C", str(repository), "worktree", "add", "-b", branch, str(path))
    return path


async def save_policy(root: Path, **fields: Any) -> SandboxPolicyRevision:
    """The first revision of a new policy for project ``root``; ``fields`` are
    the other :class:`SandboxPolicy` fields."""
    return await DjangoSandboxPolicyStore().save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(
            policy=SandboxPolicy(project_root=str(root), **fields), expected_revision=0
        ),
    )
