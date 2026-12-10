import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.sandbox_policy_fixtures import git_repo, git_worktree, save_policy
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration
from tth_types.sandbox import SandboxPolicyRevision, SandboxStatus, SaveSandboxPolicy

from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore
from talktoharnesses.django.sandbox_store import DjangoSandboxStore
from talktoharnesses.remote import sandbox_paths
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.mount_plan import companion_protected
from talktoharnesses.remote.sandbox import SandboxConfig, SandboxRecordData
from talktoharnesses.remote.scope_layout import SCOPE_NAME, SCOPE_PREFIX
from talktoharnesses.remote.scoped_sandboxes import ScopedSandboxManager


def scoped_manager(
    tmp_path: Path, config: SandboxConfig | None = None, *, state_root: Path | None = None
) -> ScopedSandboxManager:
    """A manager whose operator approves ``tmp_path`` unless ``config`` says otherwise."""
    return ScopedSandboxManager(
        config or SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=DjangoSandboxPolicyStore(),
        state_root=state_root or tmp_path / "private",
    )


def codex(
    revision: SandboxPolicyRevision, cwd: Path, *workspaces: Path, **fields: Any
) -> HarnessConfiguration:
    return HarnessConfiguration(
        kind=HarnessKind.CODEX,
        working_directory=str(cwd),
        workspace_roots=tuple(str(path) for path in workspaces),
        sandbox_policy=revision.ref,
        **fields,
    )


def scope_name(revision: SandboxPolicyRevision, writable: list[str]) -> str:
    """The name the scope of an unkeyed Codex configuration has always had."""
    identity = [revision.ref.model_dump(mode="json"), "codex", writable]
    return (
        SCOPE_PREFIX
        + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
    )


def protected(checkout: Path) -> tuple[str, ...]:
    """What a companion's Git directory keeps read-only (see companion_protected)."""
    return companion_protected(checkout / ".git")


async def assert_not_mounted(manager: ScopedSandboxManager, *refused: HarnessConfiguration) -> None:
    for configuration in refused:
        with pytest.raises(DomainError) as failure:
            await manager.for_configuration(configuration)
        assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


@pytest.mark.django_db(transaction=True)
async def test_policy_scope_reuses_only_compatible_revisions_and_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = git_repo(tmp_path / "project")
    worktree = git_worktree(root, tmp_path / "worktree", "work")
    revision = await save_policy(root)
    manager = scoped_manager(tmp_path)
    configuration = codex(revision, root)
    first = await manager.for_configuration(configuration)
    assert await manager.for_configuration(configuration) is first
    linked = await manager.for_configuration(
        configuration.model_copy(update={"working_directory": str(worktree)})
    )
    assert linked is not first and str(worktree) in linked.mount_plan.writable_roots
    latest = await manager.policies.save(
        "owner", revision.ref.id, SaveSandboxPolicy(policy=revision.policy, expected_revision=1)
    )
    assert await manager.for_configuration(configuration) is first
    assert (
        await manager.for_configuration(
            configuration.model_copy(update={"sandbox_policy": latest.ref})
        )
        is not first
    )
    other_provider = await manager.for_configuration(
        configuration.model_copy(update={"kind": HarnessKind.CLAUDE})
    )
    assert other_provider.name != first.name
    now = datetime.now(UTC)
    await manager.store.upsert(
        SandboxRecordData(
            kind=HarnessKind.CODEX,
            scope=first.name,
            container_name=first.name,
            image="tth-codex:test",
            host_port=1234,
            base_url="http://127.0.0.1:1234/split",
            split_token="host-token",
            status="ready",
            created_at=now,
            updated_at=now,
        )
    )

    running_containers = {first.name, first.name + "-gateway"}

    def running(instance: IsolatedSandbox, name: str) -> bool:
        return name in running_containers

    monkeypatch.setattr(IsolatedSandbox, "_container_running", running)
    # A restarted proxy must find the persisted scope without an in-memory cache.
    manager.instances.clear()
    endpoint = await manager.running_endpoint(configuration)
    assert endpoint is not None
    assert endpoint.base_url == "http://127.0.0.1:1234/split"
    assert endpoint.token == "host-token"
    for different in (
        configuration.model_copy(update={"kind": HarnessKind.CLAUDE}),
        configuration.model_copy(update={"working_directory": str(worktree)}),
        configuration.model_copy(update={"sandbox_policy": latest.ref}),
    ):
        assert await manager.running_endpoint(different) is None
    running_containers.remove(first.name + "-gateway")
    assert await manager.running_endpoint(configuration) is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "violation",
    [
        "missing",
        "provider",
        "workspace",
        "operator",
        "private",
        "private_on_host",
        "private_data",
        "private_logins",
        "credentials",
        "readonly",
    ],
)
async def test_scope_admission_rejects_mount_and_policy_violations(
    tmp_path: Path, violation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    revision = await save_policy(
        root,
        providers=(HarnessKind.CODEX,),
        read_only_roots=(str(root),) if violation == "readonly" else (),
    )
    config = SandboxConfig(
        mount_roots=(str(other if violation == "operator" else tmp_path),),
        auth_files={HarnessKind.CODEX: str(root / "auth.json")}
        if violation == "credentials"
        else {},
        # The logins made through the API are the proxy's own state too.
        login_dir=str(root / "logins") if violation == "private_logins" else None,
        # A proxy in a container: its state is a host directory in the project.
        host_path_map={"/var/lib/tth-test": str(root / "data")}
        if violation == "private_on_host"
        else None,
    )
    if violation == "private_data":
        monkeypatch.setenv("TTH_DB_PATH", str(root / "db" / "db.sqlite3"))
    state_root = tmp_path / "state"
    if violation == "private":
        state_root = root / "state"
    elif violation == "private_on_host":
        state_root = Path("/var/lib/tth-test/sandboxes")
    manager = scoped_manager(tmp_path, config, state_root=state_root)
    configuration = HarnessConfiguration(
        kind=HarnessKind.CLAUDE if violation == "provider" else HarnessKind.CODEX,
        working_directory=str(other if violation == "workspace" else root),
        sandbox_policy=None if violation == "missing" else revision.ref,
    )
    with pytest.raises(DomainError) as failure:
        await manager.for_configuration(configuration)
    if violation.startswith("private"):
        assert failure.value.code is ErrorCode.SANDBOX_POLICY_DENIED
    assert failure.value.code in {
        ErrorCode.SANDBOX_POLICY_REQUIRED,
        ErrorCode.SANDBOX_POLICY_DENIED,
        ErrorCode.SANDBOX_PATH_NOT_MOUNTED,
    }


@pytest.mark.django_db(transaction=True)
async def test_dependency_roots_remain_read_only_and_cannot_be_session_cwd(tmp_path: Path) -> None:
    root, dependency = tmp_path / "project", tmp_path / "dependency"
    root.mkdir()
    dependency.mkdir()
    revision = await save_policy(root, read_only_roots=(str(dependency),))
    manager = scoped_manager(tmp_path)
    configuration = codex(revision, root, dependency)
    sandbox = await manager.for_configuration(configuration)
    assert str(dependency) not in sandbox.mount_plan.writable_roots
    assert sandbox.revision.policy.read_only_roots == (str(dependency),)
    await assert_not_mounted(
        manager,
        *(
            configuration.model_copy(update={"working_directory": str(cwd)})
            for cwd in (dependency, tmp_path / "missing")
        ),
    )


@pytest.mark.django_db(transaction=True)
async def test_run_directory_beside_the_project_is_a_writable_workspace(tmp_path: Path) -> None:
    root = git_repo(tmp_path / "project")
    run = tmp_path / "project-run-7"
    in_git = git_repo(tmp_path / "project-run-8")
    unnamed = tmp_path / "run-9"
    nested = tmp_path / "elsewhere" / "project-run-10"
    for directory in (run, unnamed, nested):
        directory.mkdir(parents=True)
    revision = await save_policy(root, run_directories=True)
    closed = await save_policy(root)
    manager = scoped_manager(tmp_path)
    configuration = codex(revision, run)
    sandbox = await manager.for_configuration(configuration)
    assert set(sandbox.mount_plan.writable_roots) >= {str(root), str(run)}
    await assert_not_mounted(
        manager,
        # A policy that does not enable run directories mounts none, whatever its name.
        configuration.model_copy(update={"sandbox_policy": closed.ref}),
        *(
            configuration.model_copy(update={"working_directory": str(cwd)})
            for cwd in (in_git, unnamed, nested)
        ),
    )


@pytest.mark.django_db(transaction=True)
async def test_a_scope_namespace_keeps_proxies_on_one_daemon_apart(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    revision = await save_policy(root)
    configuration = codex(revision, root)

    async def name(environ: dict[str, str], state: str) -> str:
        config = SandboxConfig.from_env({**environ, "TTH_SANDBOX_MOUNT_ROOTS": str(tmp_path)})
        manager = scoped_manager(tmp_path, config, state_root=tmp_path / state)
        return (await manager.for_configuration(configuration)).name

    default = await name({}, "first")
    # A blank namespace is none: the names scopes always had.
    assert await name({"TTH_SCOPE_NAMESPACE": " "}, "second") == default
    namespaced = await name({"TTH_SCOPE_NAMESPACE": "scbench"}, "third")
    assert namespaced != default
    assert SCOPE_NAME.fullmatch(namespaced)


@pytest.mark.django_db(transaction=True)
async def test_isolation_keys_keep_harnesses_in_separate_scopes(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    revision = await save_policy(root)
    manager = scoped_manager(tmp_path)
    configuration = codex(revision, root)

    def keyed(key: str) -> HarnessConfiguration:
        return HarnessConfiguration.model_validate(
            {**configuration.model_dump(), "isolation_key": key}
        )

    shared = await manager.for_configuration(configuration)
    first = await manager.for_configuration(keyed("person-1"))
    second = await manager.for_configuration(keyed("person-2"))

    # Without a key, the name harnesses always had.
    assert shared.name == scope_name(revision, [str(root.resolve())])
    assert len({shared.name, first.name, second.name}) == 3
    assert len({shared.state, first.state, second.state}) == 3
    assert all(SCOPE_NAME.fullmatch(scope.name) for scope in (first, second))
    # The same key, in another harness with the same scope, shares it.
    assert await manager.for_configuration(keyed("person-1")) is first
    assert (
        await manager.for_configuration(
            keyed("person-1").model_copy(update={"model": "gpt-5", "mcp_servers": ()})
        )
        is first
    )


@pytest.mark.django_db(transaction=True)
async def test_a_keyed_harness_reattaches_to_its_own_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reattach after a proxy restart and rotation resolve the scope the same way."""
    root = tmp_path / "project"
    root.mkdir()
    revision = await save_policy(root)
    configuration = codex(revision, root, isolation_key="person-1")
    asked: list[str] = []

    async def running_endpoint(
        self: IsolatedSandbox, kind: HarnessKind, *, require_ready: bool = True
    ) -> None:
        asked.append(self.name)

    monkeypatch.setattr(IsolatedSandbox, "running_endpoint", running_endpoint)

    # A fresh manager each time, as after a proxy restart.
    prepared = await scoped_manager(tmp_path).for_configuration(configuration)
    unkeyed = await scoped_manager(tmp_path).for_configuration(
        configuration.model_copy(update={"isolation_key": None})
    )
    # The binding carries its configuration through persistence as JSON.
    persisted = HarnessConfiguration.model_validate_json(configuration.model_dump_json())
    await scoped_manager(tmp_path).running_endpoint(persisted)

    assert asked == [prepared.name]
    assert prepared.name != unkeyed.name


async def test_credentials_follow_the_proxy_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XAI_API_KEY", "xai-key")
    config = SandboxConfig(env_passthrough={HarnessKind.GROK: ("XAI_API_KEY",)})

    statuses = await scoped_manager(tmp_path, config).credentials()

    assert [status.kind for status in statuses] == list(HarnessKind)
    by_kind = {status.kind: status for status in statuses}
    assert (by_kind[HarnessKind.GROK].state, by_kind[HarnessKind.GROK].source) == (
        "authenticated",
        "api_key",
    )
    assert by_kind[HarnessKind.CODEX].state == "unauthenticated"


@pytest.mark.django_db(transaction=True)
async def test_status_and_prepare_go_to_the_configurations_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    revision = await save_policy(root)
    manager = scoped_manager(tmp_path)
    configuration = codex(revision, root)
    started: list[tuple[str, HarnessKind, tuple[str, ...]]] = []

    async def start_preparing(
        self: IsolatedSandbox, kind: HarnessKind, required_paths: tuple[str, ...] = ()
    ) -> None:
        started.append((self.name, kind, required_paths))

    async def status(self: IsolatedSandbox, kind: HarnessKind) -> SandboxStatus:
        return SandboxStatus(state="preparing" if started else "stopped")

    monkeypatch.setattr(IsolatedSandbox, "start_preparing", start_preparing)
    monkeypatch.setattr(IsolatedSandbox, "status", status)

    assert await manager.status(configuration) == SandboxStatus(state="stopped")
    assert await manager.prepare(configuration) == SandboxStatus(state="preparing")
    scope = await manager.for_configuration(configuration)
    assert started == [(scope.name, HarnessKind.CODEX, (str(root),))]

    # A configuration that cannot have a sandbox says why instead of raising.
    unmounted = configuration.model_copy(update={"working_directory": str(tmp_path / "gone")})
    failed = await manager.prepare(unmounted)
    assert failed.state == "failed"
    assert failed.error == "A workspace path does not exist."
    assert await manager.status(unmounted) == failed


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("companions", [False, True])
async def test_a_nested_foreign_repository_in_the_project_is_a_project_path(
    tmp_path: Path, companions: bool
) -> None:
    """Whether the policy lists companions does not change how a path under
    the project root is admitted."""
    root = git_repo(tmp_path / "project")
    vendored = git_repo(root / "vendor" / "lib")
    sdk = git_repo(tmp_path / "sdk")
    revision = await save_policy(root, companion_repositories=(str(sdk),) if companions else ())
    sandbox = await scoped_manager(tmp_path).for_configuration(codex(revision, vendored))
    assert sandbox.mount_plan.writable_roots == (str(root),)


@pytest.mark.django_db(transaction=True)
async def test_companion_repository_worktrees_are_writable_workspaces(tmp_path: Path) -> None:
    root = git_repo(tmp_path / "project")
    sdk = git_repo(tmp_path / "sdk")
    unlisted = git_repo(tmp_path / "unlisted")
    run = git_worktree(root, tmp_path / "project-run-1", "run-1")
    sdk_run = git_worktree(sdk, tmp_path / "sdk-run-1", "run-1")
    unlisted_run = git_worktree(unlisted, tmp_path / "unlisted-run-1", "run-1")
    revision = await save_policy(root, companion_repositories=(str(sdk),))
    assert revision.policy.companion_repositories == (str(sdk),)
    closed = await save_policy(root)
    manager = scoped_manager(tmp_path)
    configuration = codex(revision, run, sdk_run)
    sandbox = await manager.for_configuration(configuration)
    assert set(sandbox.mount_plan.writable_roots) == {
        str(root),
        str(run),
        str(sdk_run),
        str(sdk / ".git"),
        str(sdk / ".git" / "worktrees" / "sdk-run-1"),
    }
    # The companion's own checkout is readable, mounted before its Git
    # directory inside it, so paths relative to the project resolve; what
    # Git runs and reads in the companion's other checkouts is read-only
    # inside that, apart from the session's own worktree's Git directory.
    assert sandbox.mount_plan.read_only_roots == (str(sdk), *sorted(protected(sdk)))
    assert {str(sdk / ".git" / name) for name in ("hooks", "config", "worktrees")} <= set(
        protected(sdk)
    )
    binds = list(sandbox._split_binds().items())
    order = [target for target, _ in binds]
    assert order.index(str(sdk)) < order.index(str(sdk / ".git"))
    for path in protected(sdk):
        assert order.index(str(sdk / ".git")) < order.index(path)
    assert order.index(str(sdk / ".git" / "worktrees")) < order.index(
        str(sdk / ".git" / "worktrees" / "sdk-run-1")
    )
    binds_by_target = dict(binds)
    assert binds_by_target[str(sdk)] == (str(sdk), True)
    assert binds_by_target[str(sdk / ".git")] == (str(sdk / ".git"), False)
    assert binds_by_target[str(sdk / ".git" / "hooks")] == (str(sdk / ".git" / "hooks"), True)
    # A run's companion worktree is part of its scope's identity.
    alone = await manager.for_configuration(
        configuration.model_copy(update={"workspace_roots": ()})
    )
    assert alone.name != sandbox.name and str(sdk_run) not in alone.mount_plan.writable_roots
    await assert_not_mounted(
        manager,
        # The companion's own checkout, where someone else may be working, as
        # a writable workspace.
        configuration.model_copy(update={"workspace_roots": (str(sdk),)}),
        # A worktree of a repository the policy does not list.
        configuration.model_copy(update={"workspace_roots": (str(unlisted_run),)}),
        # A policy that lists no companions.
        configuration.model_copy(update={"sandbox_policy": closed.ref}),
    )
    outside = scoped_manager(tmp_path, SandboxConfig(mount_roots=(str(root), str(run))))
    await assert_not_mounted(outside, configuration)


@pytest.mark.django_db(transaction=True)
async def test_a_workspace_of_side_by_side_worktrees_is_writable(tmp_path: Path) -> None:
    """A client's workspace holds a linked worktree of the project and of each
    companion, named like the repositories. Each is bound at its own path, so
    ``../sdk`` from the project's worktree is the workspace's own worktree of
    the companion in the sandbox too; the session's grant names both
    worktrees with their Git directories."""
    root = git_repo(tmp_path / "project")
    sdk = git_repo(tmp_path / "sdk")
    workspace = tmp_path / ".workspaces" / "feature-x"
    run = git_worktree(root, workspace / "project", "feature/x")
    sdk_run = git_worktree(sdk, workspace / "sdk", "feature/x")
    revision = await save_policy(root, companion_repositories=(str(sdk),))
    sandbox = await scoped_manager(tmp_path).for_configuration(codex(revision, run, sdk_run))
    sdk_git = sdk / ".git" / "worktrees" / "sdk"
    assert set(sandbox.mount_plan.writable_roots) == {
        str(root),
        str(run),
        str(sdk_run),
        str(sdk / ".git"),
        str(sdk_git),
    }
    assert sandbox.mount_plan.read_only_roots == (str(sdk), *sorted(protected(sdk)))
    binds = sandbox._split_binds()
    assert binds[str(run)] == (str(run), False)
    assert binds[str(sdk_run)] == (str(sdk_run), False)
    grant = await sandbox.workspace_grant((str(run), str(sdk_run)), git=True)
    assert grant.writable == (str(run), str(sdk_run))
    # The scope's gateway decides what leaves the sandbox, not the harness.
    assert grant.network
    assert set(grant.git_directories) == {
        str(root / ".git"),
        str(root / ".git" / "worktrees" / "project"),
        str(sdk / ".git"),
        str(sdk_git),
    }
    # A kind that needs no Git directories gets none, and Git is not asked.
    assert (
        await sandbox.workspace_grant((str(run), str(sdk_run)), git=False)
    ).git_directories == ()
    # A session that points its worktree at another repository on the host
    # gains nothing there when it starts again.
    other = git_repo(tmp_path / "other")
    (sdk_git / "commondir").write_text(f"{other / '.git'}\n")
    regranted = await sandbox.workspace_grant((str(run), str(sdk_run)), git=True)
    assert not any(path.startswith(str(other)) for path in regranted.git_directories)
    # A workspace path removed since the scope was resolved is refused.
    sdk_run.rename(tmp_path / "gone")
    with pytest.raises(DomainError) as failure:
        await sandbox.workspace_grant((str(run), str(sdk_run)), git=True)
    assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


@pytest.mark.django_db(transaction=True)
async def test_a_project_of_several_repositories_grants_each_their_git_directories(
    tmp_path: Path,
) -> None:
    """A project root that is a folder of repositories, made after the policy
    was saved: each is bound writable with the root, so its Git directory is
    granted."""
    root = tmp_path / "project"
    root.mkdir()
    revision = await save_policy(root)
    assert revision.repository_directory is None
    repo = git_repo(root / "repo-a")
    sandbox = await scoped_manager(tmp_path).for_configuration(codex(revision, repo))
    grant = await sandbox.workspace_grant((str(repo),), git=True)
    assert grant.writable == (str(repo),)
    assert grant.git_directories == (str(repo / ".git"),)


@pytest.mark.django_db(transaction=True)
async def test_git_that_cannot_be_asked_fails_resolution_as_a_domain_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = git_repo(tmp_path / "project")
    sdk = git_repo(tmp_path / "sdk")
    sdk_run = git_worktree(sdk, tmp_path / "sdk-run-1", "run-1")
    revision = await save_policy(root, companion_repositories=(str(sdk),))
    manager = scoped_manager(tmp_path)
    configuration = codex(revision, root, sdk_run)
    sandbox = await manager.for_configuration(configuration)
    manager.instances.clear()

    def hung(path: Path) -> object:
        raise sandbox_paths.subprocess.TimeoutExpired(["git"], 10)

    monkeypatch.setattr(sandbox_paths, "_rev_parse", hung)
    for attempt in (
        manager.for_configuration(configuration),
        sandbox.workspace_grant((str(root), str(sdk_run)), git=True),
    ):
        with pytest.raises(DomainError) as failure:
            await attempt
        assert failure.value.code is ErrorCode.SANDBOX_UNAVAILABLE
        assert failure.value.details == {"reason": "git_unavailable"}


@pytest.mark.django_db(transaction=True)
async def test_what_a_companion_protects_is_part_of_the_scope(tmp_path: Path) -> None:
    """A protected file that appears later, such as the Git directories of a
    submodule the companion's owner initialized, needs a bind the running
    scope lacks, so the configuration resolves to a new scope."""
    root = git_repo(tmp_path / "project")
    sdk = git_repo(tmp_path / "sdk")
    sdk_run = git_worktree(sdk, tmp_path / "sdk-run-1", "run-1")
    revision = await save_policy(root, companion_repositories=(str(sdk),))
    manager = scoped_manager(tmp_path)
    configuration = codex(revision, root, sdk_run)
    sandbox = await manager.for_configuration(configuration)
    (sdk / ".git" / "modules").mkdir()
    grown = await manager.for_configuration(configuration)
    assert grown.name != sandbox.name
    assert str(sdk / ".git" / "modules") in grown.mount_plan.read_only_roots


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("inside_project", [False, True])
async def test_companion_worktrees_inside_the_checkout_are_writable_workspaces(
    tmp_path: Path,
    inside_project: bool,
) -> None:
    root = git_repo(tmp_path / "project")
    sdk = git_repo(tmp_path / "sdk")
    (sdk / "src").mkdir()
    parent = root if inside_project else sdk
    nested = git_worktree(sdk, parent / ".worktrees" / "feat", "feat")
    revision = await save_policy(root, companion_repositories=(str(sdk),))
    manager = scoped_manager(tmp_path)
    configuration = codex(revision, root, nested)
    sandbox = await manager.for_configuration(configuration)
    expected = {str(root), str(sdk / ".git"), str(sdk / ".git" / "worktrees" / "feat")}
    if not inside_project:
        expected.add(str(nested))
    assert set(sandbox.mount_plan.writable_roots) == expected
    assert sandbox.mount_plan.read_only_roots == (str(sdk), *sorted(protected(sdk)))
    # Parents first: the read-only checkout, then the writable binds inside it.
    binds = list(sandbox._split_binds())
    assert binds.index(str(sdk)) < binds.index(str(sdk / ".git"))
    if not inside_project:
        assert binds.index(str(sdk)) < binds.index(str(nested))
    assert sandbox._split_binds()[str(sdk / ".git")] == (str(sdk / ".git"), False)
    alone = await manager.for_configuration(
        configuration.model_copy(update={"workspace_roots": ()})
    )
    assert alone.name != sandbox.name
    assert str(sdk / ".git") not in alone.mount_plan.writable_roots
    # A directory of the companion's own checkout stays read-only.
    await assert_not_mounted(
        manager, configuration.model_copy(update={"workspace_roots": (str(sdk / "src"),)})
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("inside_project", [False, True])
async def test_a_companion_git_directory_cannot_redirect_the_next_sandbox(
    tmp_path: Path, inside_project: bool
) -> None:
    """A sandbox writes a companion's Git directory; pointing it at another
    repository must not make that repository writable in the next sandbox."""
    root = git_repo(tmp_path / "project")
    sdk = git_repo(tmp_path / "sdk")
    secret = git_repo(tmp_path / "secret")
    sdk_run = git_worktree(sdk, (root if inside_project else tmp_path) / "sdk-run-1", "run-1")
    revision = await save_policy(root, companion_repositories=(str(sdk),))
    manager = scoped_manager(tmp_path)
    configuration = codex(revision, root, sdk_run)
    sandbox = await manager.for_configuration(configuration)
    assert str(sdk / ".git") in sandbox.mount_plan.writable_roots
    # What an agent can do with the companion's Git directory mounted writable.
    (sdk / ".git" / "commondir").write_text(f"{secret / '.git'}\n")
    (sdk / ".git" / "worktrees" / "sdk-run-1" / "commondir").write_text(f"{secret / '.git'}\n")
    manager.instances.clear()
    if inside_project:
        # Under the project root the worktree is only a project path, so
        # nothing beyond the project is writable.
        redirected = await manager.for_configuration(configuration)
        assert redirected.mount_plan.writable_roots == (str(root),)
    else:
        await assert_not_mounted(manager, configuration)
    # Neither is the redirected repository mounted beside the project.
    alone = await manager.for_configuration(
        configuration.model_copy(update={"workspace_roots": ()})
    )
    assert not any(Path(path).is_relative_to(secret) for path in alone._mount_roots())


@pytest.mark.django_db(transaction=True)
async def test_resolution_never_discovers_a_companion_checkouts_git_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = git_repo(tmp_path / "project")
    sdk = git_repo(tmp_path / "sdk")
    sdk_run = git_worktree(sdk, tmp_path / "sdk-run-1", "run-1")
    revision = await save_policy(root, companion_repositories=(str(sdk),))
    looked_up: list[Path] = []

    def git_directories(path: Path) -> sandbox_paths.GitLocation | None:
        # Resolution's only Git seam. A companion's Git directory is derived
        # from its checkout (``main_checkout_git_directory``), never asked.
        looked_up.append(path)
        return sandbox_paths.git_directories(path)

    monkeypatch.setattr("talktoharnesses.remote.scoped_sandboxes.git_directories", git_directories)
    sandbox = await scoped_manager(tmp_path).for_configuration(codex(revision, root, sdk_run))
    assert str(sdk / ".git") in sandbox.mount_plan.writable_roots
    # Git is asked only about the requested paths, never the companion checkout.
    assert looked_up == [root, sdk_run]


@pytest.mark.django_db(transaction=True)
async def test_companion_availability_does_not_change_the_mount_contract(
    tmp_path: Path,
) -> None:
    root = git_repo(tmp_path / "project")
    sdk = git_repo(tmp_path / "sdk")
    revision = await save_policy(root, companion_repositories=(str(sdk),))
    configuration = codex(revision, root)
    cached = scoped_manager(tmp_path)
    original = await cached.for_configuration(configuration)
    # Preserve names of scopes whose recorded contract has not changed.
    assert original.name == scope_name(revision, [str(root)])
    sdk.rename(tmp_path / "unavailable-sdk")
    assert await cached.for_configuration(configuration) is original
    fresh = await scoped_manager(tmp_path).for_configuration(configuration)
    assert fresh.name == original.name
    assert fresh.mount_plan == original.mount_plan
    assert fresh.mount_plan.read_only_roots == (str(sdk),)
