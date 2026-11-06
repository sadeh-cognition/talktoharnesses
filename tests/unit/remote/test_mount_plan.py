"""Mount classification and the plan's invariants, with Git faked by a table."""

from pathlib import Path

import pytest
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from talktoharnesses.remote.mount_plan import (
    CompanionWorktree,
    Denied,
    MountOutcome,
    MountPlan,
    MountRules,
    ProjectPath,
    ProjectWorktree,
    ReadOnlyPath,
    RunDirectory,
    companion_protected,
)
from talktoharnesses.remote.sandbox_paths import GitLocation

ROOT = Path("/work/project")
SDK = "/work/sdk"
# Each path's Git directory and common Git directory, as Git would report them.
GIT = {
    "/work/project": GitLocation("/work/project/.git", "/work/project/.git"),
    "/work/project/vendor/lib": GitLocation(
        "/work/project/vendor/lib/.git", "/work/project/vendor/lib/.git"
    ),
    "/work/project/.worktrees/sdk": GitLocation("/work/sdk/.git/worktrees/sdk", "/work/sdk/.git"),
    "/work/project-feat": GitLocation("/work/project/.git/worktrees/feat", "/work/project/.git"),
    "/work/sdk": GitLocation("/work/sdk/.git", "/work/sdk/.git"),
    "/work/sdk-run": GitLocation("/work/sdk/.git/worktrees/sdk-run", "/work/sdk/.git"),
    "/work/other": GitLocation("/work/other/.git", "/work/other/.git"),
    "/work/project/libs/x": GitLocation(
        "/work/project/.git/modules/libs/x", "/work/project/.git/modules/libs/x"
    ),
    "/work/project/repo-a": GitLocation("/work/project/repo-a/.git", "/work/project/repo-a/.git"),
}


def rules(*, companions: bool = True, run_directories: bool = False) -> MountRules:
    return MountRules(
        project_root=ROOT,
        read_only_roots=("/work/deps",),
        run_directories=run_directories,
        repository="/work/project/.git",
        companions={SDK: f"{SDK}/.git"} if companions else {},
    )


def git_lookup(path: Path) -> GitLocation | None:
    return GIT.get(str(path))


def protected_in(common: Path) -> tuple[str, ...]:
    """What :func:`companion_protected` finds in a typical companion."""
    return tuple(f"{common}/{name}" for name in ("hooks", "config", "HEAD", "index", "worktrees"))


def plan(current: MountRules, paths: tuple[str, ...]) -> MountPlan:
    return current.plan(paths, git_lookup, protected_in)


def classify(
    rules: MountRules, path: str, *, working_directory: bool = False, asked: list[str] | None = None
) -> MountOutcome:
    def fake(candidate: Path) -> GitLocation | None:
        if asked is not None:
            asked.append(str(candidate))
        return git_lookup(candidate)

    return rules.classify(Path(path), working_directory=working_directory, git_lookup=fake)


@pytest.mark.parametrize("companions", [False, True])
def test_one_rule_order_whether_or_not_companions_are_configured(companions: bool) -> None:
    current = rules(companions=companions)
    # Anything under the project root, a nested foreign repository included.
    for path in ("/work/project", "/work/project/src", "/work/project/vendor/lib"):
        assert classify(current, path, working_directory=True) == ProjectPath()
    assert classify(current, "/work/project-feat") == ProjectWorktree("/work/project-feat")
    assert classify(current, "/work/deps/pkg") == ReadOnlyPath()
    for path in ("/work/other", "/work/deps/pkg"):
        assert isinstance(classify(current, path, working_directory=True), Denied)


def test_git_is_asked_under_the_root_only_when_companions_could_claim_the_path() -> None:
    asked: list[str] = []
    under_root = ("/work/project", "/work/project/vendor/lib", "/work/project/.worktrees/sdk")
    for path in under_root:
        assert classify(rules(companions=False), path, asked=asked) == ProjectPath()
    assert asked == []
    classify(rules(), "/work/project/vendor/lib", asked=asked)
    assert asked == ["/work/project/vendor/lib"]


def test_companion_worktrees_are_companions_before_project_paths() -> None:
    current = rules()
    assert classify(current, "/work/sdk-run") == CompanionWorktree(
        "/work/sdk-run", f"{SDK}/.git", f"{SDK}/.git/worktrees/sdk-run"
    )
    assert classify(current, "/work/project/.worktrees/sdk") == CompanionWorktree(
        "/work/project/.worktrees/sdk", f"{SDK}/.git", f"{SDK}/.git/worktrees/sdk"
    )
    assert classify(current, SDK) == Denied(
        "A companion repository's main checkout cannot be a writable workspace."
    )
    # Without the companion, its worktree is foreign.
    assert isinstance(classify(rules(companions=False), "/work/sdk-run"), Denied)


def test_a_companion_that_is_the_project_repository_is_never_a_project_worktree() -> None:
    """Defence in depth: the store refuses such a companion, and were one
    configured, the companion rule still comes first, so the project's main
    checkout is never admitted as a writable worktree of its linked one."""
    current = MountRules(
        project_root=Path("/work/project-feat"),
        read_only_roots=(),
        run_directories=False,
        repository="/work/project/.git",
        companions={"/work/project": "/work/project/.git"},
    )
    for working_directory in (True, False):
        outcome = classify(current, "/work/project", working_directory=working_directory)
        assert isinstance(outcome, Denied)
    for paths in (("/work/project",), ("/work/project-feat", "/work/project")):
        with pytest.raises(DomainError, match="main checkout") as failure:
            plan(current, paths)
        assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


def test_a_companion_worktree_whose_git_directory_lies_elsewhere_is_denied() -> None:
    """Git keeps every linked worktree's own state in ``worktrees``; a ``.git``
    file naming anything else, such as another checkout's Git directory, was
    written by someone other than Git."""
    current = rules()

    def tampered(path: Path) -> GitLocation | None:
        if str(path) == "/work/sdk-run":
            return GitLocation("/work/project/.git", f"{SDK}/.git")
        return git_lookup(path)

    outcome = current.classify(Path("/work/sdk-run"), working_directory=True, git_lookup=tampered)
    assert outcome == Denied("A companion worktree's Git directory is not its repository's.")


@pytest.mark.parametrize("enabled", [False, True])
def test_a_run_directory_needs_the_policy_and_no_repository(enabled: bool) -> None:
    current = rules(run_directories=enabled)
    run = classify(current, "/work/project-run-1")
    if enabled:
        assert run == RunDirectory("/work/project-run-1")
    else:
        assert isinstance(run, Denied)
    assert isinstance(classify(current, "/work/elsewhere/project-run-2"), Denied)


def test_the_plan_mounts_each_outcome_and_orders_parents_first() -> None:
    planned = plan(
        rules(),
        ("/work/project", "/work/project-feat", "/work/sdk-run", "/work/project/.worktrees/sdk"),
    )
    assert [(m.destination, m.read_only) for m in planned.mounts] == [
        ("/work/deps", True),
        ("/work/project", False),
        ("/work/project-feat", False),
        ("/work/sdk", True),
        ("/work/sdk-run", False),
        ("/work/sdk/.git", False),
        # What Git uses in the companion's other checkouts stays read-only,
        # and each of the session's worktrees keeps its own Git directory.
        ("/work/sdk/.git/HEAD", True),
        ("/work/sdk/.git/config", True),
        ("/work/sdk/.git/hooks", True),
        ("/work/sdk/.git/index", True),
        ("/work/sdk/.git/worktrees", True),
        ("/work/sdk/.git/worktrees/sdk", False),
        ("/work/sdk/.git/worktrees/sdk-run", False),
    ]
    with pytest.raises(DomainError, match="main checkout") as failure:
        plan(rules(), ("/work/project", SDK))
    assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


def test_a_plan_without_a_companion_worktree_protects_nothing() -> None:
    def refuse(common: Path) -> tuple[str, ...]:
        raise AssertionError(f"asked about {common}")

    planned = rules().plan(("/work/project", "/work/project-feat"), git_lookup, refuse)
    assert planned.read_only_roots == ("/work/deps", "/work/sdk")


def git_repository(path: Path) -> Path:
    """A common Git directory as ``git init --template=`` leaves it."""
    common = path / ".git"
    (common / "worktrees" / "run").mkdir(parents=True)
    (common / "HEAD").write_text("ref: refs/heads/main\n")
    return common


def test_a_companion_keeps_what_its_other_checkouts_run_read_only(tmp_path: Path) -> None:
    common = git_repository(tmp_path / "sdk")
    (common / "modules").mkdir()
    (common / "index").write_bytes(b"DIRC")
    protected = companion_protected(common)
    assert protected == tuple(
        str(common / name)
        for name in ("hooks", "config", "config.worktree", "modules", "HEAD", "index", "worktrees")
    )
    # Missing hooks and configuration are created empty, so they can be bound
    # read-only and no session can create them for the main checkout.
    assert (common / "hooks").is_dir() and not any((common / "hooks").iterdir())
    assert (common / "config").read_text() == (common / "config.worktree").read_text() == ""


def test_protecting_a_companion_leaves_what_exists_untouched(tmp_path: Path) -> None:
    common = git_repository(tmp_path / "sdk")
    (common / "hooks").mkdir()
    (common / "hooks" / "pre-commit").write_text("#!/bin/sh\n")
    (common / "config").write_text("[core]\n\tbare = false\n")
    mtime = (common / "config").stat().st_mtime_ns
    protected = companion_protected(common)
    assert str(common / "modules") not in protected and str(common / "index") not in protected
    assert (common / "config").stat().st_mtime_ns == mtime
    assert (common / "hooks" / "pre-commit").exists()


@pytest.mark.parametrize("name", ["hooks", "config", "worktrees"])
def test_a_companion_whose_protected_state_is_a_link_is_refused(tmp_path: Path, name: str) -> None:
    """A bind follows a symbolic link, so the read-only one would land on
    whatever it points at."""
    common = git_repository(tmp_path / "sdk")
    target = tmp_path / "elsewhere"
    target.mkdir()
    if name == "worktrees":
        (common / "worktrees").rename(target / "worktrees")
        (common / "worktrees").symlink_to(target / "worktrees")
    else:
        (common / name).symlink_to(target / name)
    with pytest.raises(DomainError, match="symbolic link") as failure:
        companion_protected(common)
    assert failure.value.code is ErrorCode.SANDBOX_POLICY_DENIED


@pytest.mark.parametrize(
    ("writable", "read_only", "companions"),
    [
        # A read-only root inside, equal to, or containing a writable one.
        (("/work/project",), ("/work/project/deps",), ()),
        (("/work/project",), ("/work/project",), ()),
        (("/work/deps/project",), ("/work/deps",), ()),
        # A companion checkout inside or equal to a writable root.
        (("/work",), (), ("/work/sdk",)),
        (("/work/sdk",), (), ("/work/sdk",)),
    ],
)
def test_one_check_keeps_read_only_destinations_out_of_writable_ones(
    writable: tuple[str, ...], read_only: tuple[str, ...], companions: tuple[str, ...]
) -> None:
    with pytest.raises(DomainError) as failure:
        MountPlan.for_roots(writable, read_only, companions)
    assert failure.value.code is ErrorCode.SANDBOX_POLICY_DENIED


def test_writable_binds_may_lie_only_in_a_companion_checkout() -> None:
    plan = MountPlan.for_roots(("/work/sdk/.git", "/work/sdk/run"), (), ("/work/sdk",))
    assert plan.read_only_roots == ("/work/sdk",)
    assert plan.writable_roots == ("/work/sdk/.git", "/work/sdk/run")


def test_protected_binds_may_lie_in_writable_ones_and_hold_writable_ones() -> None:
    planned = MountPlan.for_roots(
        ("/work/sdk/.git", "/work/sdk/.git/worktrees/run"),
        (),
        ("/work/sdk",),
        ("/work/sdk/.git/config", "/work/sdk/.git/worktrees"),
    )
    assert planned.read_only_roots == (
        "/work/sdk",
        "/work/sdk/.git/config",
        "/work/sdk/.git/worktrees",
    )
    assert planned.is_writable(Path("/work/sdk/.git/objects"))
    assert not planned.is_writable(Path("/work/sdk/.git/config"))
    assert not planned.is_writable(Path("/work/sdk/.git/worktrees/other"))
    assert planned.is_writable(Path("/work/sdk/.git/worktrees/run/index"))
    assert not planned.is_writable(Path("/work/elsewhere"))


PATHS = ("/work/project", "/work/project-feat", "/work/sdk-run")


def test_a_grant_names_the_writable_paths_and_git_directories_of_their_checkouts() -> None:
    planned = plan(rules(), (*PATHS, "/work/deps/x"))
    granted = planned.grant((*PATHS, "/work/deps/x"), git_lookup)
    # A read-only root stays read-only.
    assert granted.writable == PATHS
    assert set(granted.git_directories) == {
        "/work/project/.git",
        "/work/project/.git/worktrees/feat",
        "/work/sdk/.git",
        "/work/sdk/.git/worktrees/sdk-run",
    }
    # Without the lookup, Git is not asked.
    assert planned.grant(PATHS, None).git_directories == ()


@pytest.mark.parametrize(
    ("working_directory", "git_directory"),
    [
        # A project root holding several repositories, one created after the
        # policy was saved.
        ("/work/project/repo-a", "/work/project/repo-a/.git"),
        # A submodule, whose Git directory lies in the project's.
        ("/work/project/libs/x", "/work/project/.git/modules/libs/x"),
        ("/work/project/vendor/lib", "/work/project/vendor/lib/.git"),
    ],
)
def test_a_repository_in_the_project_root_has_its_git_directories(
    working_directory: str, git_directory: str
) -> None:
    """The project root is bound writable, so so is every repository in it."""
    granted = plan(rules(), (working_directory,)).grant((working_directory,), git_lookup)
    assert granted.writable == (working_directory,)
    assert granted.git_directories == (git_directory,)


@pytest.mark.parametrize(
    ("tampered", "granted"),
    [
        # The worktree's ``commondir`` names another repository.
        (
            GitLocation("/work/sdk/.git/worktrees/sdk-run", "/work/other/.git"),
            ("/work/sdk/.git/worktrees/sdk-run",),
        ),
        # Its ``.git`` file names another of the companion's worktrees.
        (GitLocation("/work/sdk/.git/worktrees/main", "/work/sdk/.git"), ("/work/sdk/.git",)),
        # It names the companion's hooks.
        (GitLocation("/work/sdk/.git/hooks", "/work/sdk/.git/hooks"), ()),
    ],
)
def test_what_a_session_writes_into_a_worktree_cannot_widen_its_grant(
    tampered: GitLocation, granted: tuple[str, ...]
) -> None:
    def lookup(path: Path) -> GitLocation | None:
        # Planned as it was admitted; asked again once the session has run.
        return tampered if str(path) == "/work/sdk-run" else git_lookup(path)

    planned = plan(rules(), ("/work/sdk-run",))
    assert planned.grant(("/work/sdk-run",), lookup).git_directories == granted
