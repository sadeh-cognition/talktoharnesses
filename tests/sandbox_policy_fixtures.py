"""Git repositories and saved sandbox policies for policy and scope tests."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

from tth_types.sandbox import SandboxPolicy, SandboxPolicyRevision, SaveSandboxPolicy

from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore


def _git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)


def git_repo(path: Path, *init: str) -> Path:
    """A new repository at ``path`` (created) with one commit; ``init`` are
    extra ``git init`` options."""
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
