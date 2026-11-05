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
    assert classify(current, "/work/sdk-run") == CompanionWorktree("/work/sdk-run", f"{SDK}/.git")
    assert classify(current, "/work/project/.worktrees/sdk") == CompanionWorktree(
        "/work/project/.worktrees/sdk", f"{SDK}/.git"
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
            current.plan(paths, git_lookup)
        assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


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
    plan = rules().plan(
        ("/work/project", "/work/project-feat", "/work/sdk-run", "/work/project/.worktrees/sdk"),
        git_lookup,
    )
    assert [(m.destination, m.read_only) for m in plan.mounts] == [
        ("/work/deps", True),
        ("/work/project", False),
        ("/work/project-feat", False),
        ("/work/sdk", True),
        ("/work/sdk-run", False),
        ("/work/sdk/.git", False),
    ]
    with pytest.raises(DomainError, match="main checkout") as failure:
        rules().plan(("/work/project", SDK), git_lookup)
    assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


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
