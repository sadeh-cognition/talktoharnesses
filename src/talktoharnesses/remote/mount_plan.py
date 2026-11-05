"""Workspace bind contract shared by resolution and Docker reconciliation.

:meth:`MountRules.classify` decides one requested path on its own, and
:meth:`MountRules.plan` builds the immutable :class:`MountPlan` from the
outcomes: the binds a scope is named after and its containers are checked
against.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

# Blocking; the Git directory of the checkout a path is in and its
# repository's common Git directory, or None outside a repository
# (see sandbox_paths.git_directories).
GitDirectories = Callable[[Path], tuple[str, str] | None]


@dataclass(frozen=True)
class ProjectPath:
    """Within the project root, which is always mounted writable."""


@dataclass(frozen=True)
class ReadOnlyPath:
    """A workspace root, not the working directory, within a read-only root."""


@dataclass(frozen=True)
class ProjectWorktree:
    """A linked worktree of the project's repository outside the project root."""

    path: str


@dataclass(frozen=True)
class RunDirectory:
    """A run's own directory beside the project (see :func:`is_run_directory`)."""

    path: str


@dataclass(frozen=True)
class CompanionWorktree:
    """A linked worktree of a companion repository, with its common Git directory."""

    path: str
    common: str


@dataclass(frozen=True)
class Denied:
    reason: str


MountOutcome = (
    ProjectPath | ReadOnlyPath | ProjectWorktree | RunDirectory | CompanionWorktree | Denied
)


def is_run_directory(path: Path, root: Path) -> bool:
    """Whether ``path`` can be a run's own directory beside the project.

    A client that runs a job apart from the project's repository gives it a
    fresh directory where a linked worktree would go: beside the project and
    named after it. It is admitted only when the policy enables run
    directories and no Git repository contains it.
    """
    return path.parent == root.parent and path.name.startswith(f"{root.name}-")


@dataclass(frozen=True)
class MountRules:
    """What one policy revision admits as workspace paths."""

    project_root: Path
    read_only_roots: tuple[str, ...]
    run_directories: bool
    # The project's common Git directory, recorded when the revision was saved.
    repository: str | None
    # Each companion checkout's common Git directory.
    companions: Mapping[str, str]

    def classify(
        self, path: Path, *, working_directory: bool, git_directories: GitDirectories
    ) -> MountOutcome:
        """Blocking; one resolved ``path``, by one rule order whether or not
        companions are configured.

        A path in a companion repository is a companion's (a worktree, or its
        refused main checkout) before anything else; otherwise any path under
        the project root is the project's, whatever repository contains it.
        """
        if not working_directory and any(path.is_relative_to(r) for r in self.read_only_roots):
            return ReadOnlyPath()
        inside = path.is_relative_to(self.project_root)
        # Without companions nothing under the root classifies differently,
        # so Git is not asked there.
        found = git_directories(path) if self.companions or not inside else None
        git_dir, common = found if found is not None else (None, None)
        if common is not None and common in self.companions.values():
            if git_dir == common:
                return Denied(
                    "A companion repository's main checkout cannot be a writable workspace."
                )
            return CompanionWorktree(str(path), common)
        if inside:
            return ProjectPath()
        if common is None and self.run_directories and is_run_directory(path, self.project_root):
            return RunDirectory(str(path))
        if common is not None and common == self.repository:
            return ProjectWorktree(str(path))
        return Denied(
            "Workspace is not in this project, a linked worktree of it or of a "
            "companion repository, or a run directory the policy admits."
        )

    def plan(self, paths: tuple[str, ...], git_directories: GitDirectories) -> MountPlan:
        """Blocking; the binds for resolved ``paths``, the working directory first."""
        root = self.project_root
        writable = {str(root)}
        for index, raw in enumerate(paths):
            outcome = self.classify(
                Path(raw), working_directory=index == 0, git_directories=git_directories
            )
            match outcome:
                case Denied(reason):
                    raise DomainError(ErrorCode.SANDBOX_PATH_NOT_MOUNTED, reason)
                case ProjectWorktree(path) | RunDirectory(path):
                    writable.add(path)
                case CompanionWorktree(path, common):
                    # The worktree and the repository's common Git directory
                    # are writable; the checkout itself only read-only.
                    writable.add(common)
                    if not Path(path).is_relative_to(root):
                        writable.add(path)
                case ProjectPath() | ReadOnlyPath():
                    pass
        if self.repository and not Path(self.repository).is_relative_to(root):
            writable.add(self.repository)
        # A companion's own checkout is readable, so paths relative to the
        # project (such as a path dependency on it) resolve.
        return MountPlan.for_roots(tuple(writable), self.read_only_roots, tuple(self.companions))


@dataclass(frozen=True)
class WorkspaceMount:
    destination: str
    read_only: bool


@dataclass(frozen=True)
class MountPlan:
    """The workspace binds, sorted by destination.

    Ordering invariant: a path sorts after its own prefix, so every bind comes
    after the binds that contain it. Docker applies binds in this order, which
    keeps a writable bind inside a read-only one (a companion's Git directory
    or worktree in its checkout) from being hidden by it.
    """

    mounts: tuple[WorkspaceMount, ...]

    @classmethod
    def for_roots(
        cls,
        writable: tuple[str, ...],
        read_only: tuple[str, ...],
        companions: tuple[str, ...] = (),
    ) -> MountPlan:
        """``companions`` are read-only checkouts that writable binds may lie
        in; no read-only destination may lie in a writable one, and no other
        may contain one."""
        reads = (*read_only, *companions)
        if any(Path(read).is_relative_to(write) for read in reads for write in writable) or any(
            Path(write).is_relative_to(read) for read in read_only for write in writable
        ):
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED,
                "Read-only dependencies must be outside the writable project roots.",
            )
        modes = {path: False for path in writable} | {path: True for path in reads}
        return cls(tuple(WorkspaceMount(path, modes[path]) for path in sorted(modes)))

    @property
    def writable_roots(self) -> tuple[str, ...]:
        return tuple(m.destination for m in self.mounts if not m.read_only)

    @property
    def read_only_roots(self) -> tuple[str, ...]:
        return tuple(m.destination for m in self.mounts if m.read_only)
