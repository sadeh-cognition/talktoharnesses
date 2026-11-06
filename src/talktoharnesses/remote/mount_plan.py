"""Workspace bind contract shared by resolution and Docker reconciliation.

:meth:`MountRules.classify` decides one requested path on its own, and
:meth:`MountRules.plan` builds the immutable :class:`MountPlan` from the
outcomes: the binds a scope is named after and its containers are checked
against. :meth:`MountPlan.grant` derives from the plan alone what one session
may write, for a harness that runs its own sandbox inside the scope.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import WorkspaceGrant

from talktoharnesses.remote.sandbox_paths import GitLocation

# Blocking; where Git keeps the state of the checkout a path is in, or None
# outside a repository (see sandbox_paths.git_directories).
GitLookup = Callable[[Path], GitLocation | None]

_NOT_ADMITTED = (
    "Workspace is not in this project, a linked worktree of it or of a "
    "companion repository, or a run directory the policy admits."
)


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
    """A linked worktree of a companion repository, with its common Git
    directory and its own one, which lies in the common one's ``worktrees``."""

    path: str
    common: str
    git_dir: str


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


def resolve_workspace_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """Blocking; ``paths``, the working directory first, resolved and
    deduplicated as every rule here expects them."""
    try:
        return tuple(dict.fromkeys(str(Path(path).resolve(strict=True)) for path in paths))
    except OSError as exc:
        raise DomainError(
            ErrorCode.SANDBOX_PATH_NOT_MOUNTED, "A workspace path does not exist."
        ) from exc


# What Git in a companion's main checkout runs or reads from its common Git
# directory, besides the objects and refs its linked worktrees share: hooks
# and configuration (core.fsmonitor, filters and aliases run commands), the
# main checkout's per-worktree configuration, the Git directories of its
# submodules, and its HEAD and index. The first three are created empty when
# missing, as ``git init`` would leave them, so they can be bound and no
# session creates them; a missing ``modules`` or ``index`` is inert, since the
# read-only configuration and checkout decide whether Git uses one.
_COMPANION_CREATED = (("hooks", True), ("config", False), ("config.worktree", False))
_COMPANION_IF_PRESENT = ("modules", "HEAD", "index")


def companion_protected(common: Path) -> tuple[str, ...]:
    """Blocking; what in a companion's common Git directory ``common`` stays
    read-only while the directory itself is writable.

    ``worktrees`` is among it: the other checkouts' Git directories, whose
    ``commondir`` and ``config.worktree`` Git reads when it runs in them. A
    session's own worktree's Git directory is bound writable inside it.
    """
    for name, directory in _COMPANION_CREATED:
        path = common / name
        if path.is_symlink() or path.exists():
            continue
        try:
            if directory:
                path.mkdir()
            else:
                path.touch(exist_ok=False)
        except FileExistsError:
            pass
        except OSError as exc:
            raise DomainError(
                ErrorCode.SANDBOX_UNAVAILABLE,
                f"A companion repository's Git {name} cannot be created to protect it.",
            ) from exc
    names = (*(name for name, _ in _COMPANION_CREATED), *_COMPANION_IF_PRESENT, "worktrees")
    protected = [common / name for name in names]
    if any(path.is_symlink() for path in protected):
        # A bind would follow it to wherever it points.
        raise DomainError(
            ErrorCode.SANDBOX_POLICY_DENIED,
            "A companion repository's Git hooks, configuration or worktrees are a symbolic link.",
        )
    return tuple(str(path) for path in protected if path.exists())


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
        self, path: Path, *, working_directory: bool, git_lookup: GitLookup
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
        if inside and not self.companions:
            # No companion can claim it, so Git is not asked.
            return ProjectPath()
        found = git_lookup(path)
        if found is not None and found.common in self.companions.values():
            if found.git_dir == found.common:
                return Denied(
                    "A companion repository's main checkout cannot be a writable workspace."
                )
            if Path(found.git_dir).parent != Path(found.common) / "worktrees":
                # Git keeps every linked worktree's own state there; a ``.git``
                # file naming anything else was not written by Git.
                return Denied("A companion worktree's Git directory is not its repository's.")
            return CompanionWorktree(str(path), found.common, found.git_dir)
        if inside:
            return ProjectPath()
        if found is None:
            if self.run_directories and is_run_directory(path, self.project_root):
                return RunDirectory(str(path))
            return Denied(_NOT_ADMITTED)
        if found.common == self.repository:
            return ProjectWorktree(str(path))
        return Denied(_NOT_ADMITTED)

    def plan(
        self,
        paths: tuple[str, ...],
        git_lookup: GitLookup,
        protected_in: Callable[[Path], tuple[str, ...]] = companion_protected,
    ) -> MountPlan:
        """Blocking; the binds for resolved ``paths``, the working directory
        first, with ``protected_in`` a writable companion Git directory kept
        read-only within it."""
        root = self.project_root
        writable = {str(root)}
        companion_commons: set[str] = set()
        for index, raw in enumerate(paths):
            outcome = self.classify(Path(raw), working_directory=index == 0, git_lookup=git_lookup)
            match outcome:
                case Denied(reason):
                    raise DomainError(ErrorCode.SANDBOX_PATH_NOT_MOUNTED, reason)
                case ProjectWorktree(path) | RunDirectory(path):
                    writable.add(path)
                case CompanionWorktree(path, common, git_dir):
                    # The worktree and the repository's common Git directory
                    # are writable, apart from what Git uses in the
                    # companion's other checkouts; the checkout itself is
                    # only read-only.
                    writable.update((common, git_dir))
                    companion_commons.add(common)
                    if not Path(path).is_relative_to(root):
                        writable.add(path)
                case ProjectPath() | ReadOnlyPath():
                    pass
        if self.repository and not Path(self.repository).is_relative_to(root):
            writable.add(self.repository)
        protected = tuple(
            path for common in sorted(companion_commons) for path in protected_in(Path(common))
        )
        # A companion's own checkout is readable, so paths relative to the
        # project (such as a path dependency on it) resolve.
        return MountPlan.for_roots(
            tuple(writable), self.read_only_roots, tuple(self.companions), protected
        )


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
        protected: tuple[str, ...] = (),
    ) -> MountPlan:
        """``companions`` are read-only checkouts that writable binds may lie
        in, and ``protected`` read-only binds within writable ones (see
        :func:`companion_protected`), which writable binds may lie in too; no
        other read-only destination may lie in a writable one, and no
        dependency may contain one."""
        reads = (*read_only, *companions)
        if any(Path(read).is_relative_to(write) for read in reads for write in writable) or any(
            Path(write).is_relative_to(read) for read in read_only for write in writable
        ):
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED,
                "Read-only dependencies must be outside the writable project roots.",
            )
        modes = {path: False for path in writable} | {path: True for path in (*reads, *protected)}
        return cls(tuple(WorkspaceMount(path, modes[path]) for path in sorted(modes)))

    def is_writable(self, path: Path) -> bool:
        """Whether the innermost bind containing ``path`` is writable."""
        containing = [m for m in self.mounts if path.is_relative_to(m.destination)]
        return bool(containing) and not containing[-1].read_only

    def grant(self, paths: tuple[str, ...], git_lookup: GitLookup | None) -> WorkspaceGrant:
        """Blocking; what a session on resolved ``paths``, the working
        directory first, may write here: the paths this plan binds writable
        and, with ``git_lookup``, the Git directories of their checkouts that
        it binds writable too.

        What Git reports may have been written by a session (a worktree's
        ``.git`` file or ``commondir``), so nothing outside the writable binds
        counts, and read-only binds within them, such as a companion's hooks
        and configuration, stay read-only whatever is granted.
        """
        writable = tuple(path for path in paths if self.is_writable(Path(path)))
        if git_lookup is None:
            return WorkspaceGrant(writable=writable)
        git: dict[str, None] = {}
        for path in writable:
            for directory in git_lookup(Path(path)) or ():
                if self.is_writable(Path(directory)):
                    git[directory] = None
        return WorkspaceGrant(writable=writable, git_directories=tuple(git))

    @property
    def writable_roots(self) -> tuple[str, ...]:
        return tuple(m.destination for m in self.mounts if not m.read_only)

    @property
    def read_only_roots(self) -> tuple[str, ...]:
        return tuple(m.destination for m in self.mounts if m.read_only)
