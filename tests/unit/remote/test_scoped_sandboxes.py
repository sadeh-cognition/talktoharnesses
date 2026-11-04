import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessConfiguration
from tth_types.sandbox import SandboxPolicy, SandboxStatus, SaveSandboxPolicy

from talktoharnesses.django.models import SandboxPolicyRevisionRecord
from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore
from talktoharnesses.django.sandbox_store import DjangoSandboxStore
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.mount_plan import MountPlan
from talktoharnesses.remote.sandbox import SandboxConfig, SandboxRecordData
from talktoharnesses.remote.scope_layout import SCOPE_NAME, SCOPE_PREFIX
from talktoharnesses.remote.scoped_sandboxes import ScopedSandboxManager


@pytest.mark.django_db(transaction=True)
async def test_policy_scope_reuses_only_compatible_revisions_and_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "initial",
        ],
        check=True,
        capture_output=True,
    )
    worktree = tmp_path / "worktree"
    subprocess.run(
        ["git", "-C", str(root), "worktree", "add", "-b", "work", str(worktree)],
        check=True,
        capture_output=True,
    )
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(policy=SandboxPolicy(project_root=str(root)), expected_revision=0),
    )
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX, working_directory=str(root), sandbox_policy=revision.ref
    )
    first = await manager.for_configuration(configuration)
    assert await manager.for_configuration(configuration) is first
    linked = await manager.for_configuration(
        configuration.model_copy(update={"working_directory": str(worktree)})
    )
    assert linked is not first and str(worktree) in linked.roots
    latest = await policies.save(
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
    policy = SandboxPolicy(project_root=str(root), providers=(HarnessKind.CODEX,))
    if violation == "readonly":
        policy = policy.model_copy(update={"read_only_roots": (str(root),)})
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner", uuid4(), SaveSandboxPolicy(policy=policy, expected_revision=0)
    )
    config = SandboxConfig(
        mount_roots=(str(other if violation == "operator" else tmp_path),),
        auth_files={HarnessKind.CODEX: str(root / "auth.json")}
        if violation == "credentials"
        else {},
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
    manager = ScopedSandboxManager(
        config, store=DjangoSandboxStore(), policies=policies, state_root=state_root
    )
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
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(
            policy=SandboxPolicy(project_root=str(root), read_only_roots=(str(dependency),)),
            expected_revision=0,
        ),
    )
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX,
        working_directory=str(root),
        workspace_roots=(str(dependency),),
        sandbox_policy=revision.ref,
    )
    sandbox = await manager.for_configuration(configuration)
    assert str(dependency) not in sandbox.roots
    assert sandbox.revision.policy.read_only_roots == (str(dependency),)
    for cwd in (dependency, tmp_path / "missing"):
        with pytest.raises(DomainError) as failure:
            await manager.for_configuration(
                configuration.model_copy(update={"working_directory": str(cwd)})
            )
        assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


@pytest.mark.django_db(transaction=True)
async def test_run_directory_beside_the_project_is_a_writable_workspace(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
    run = tmp_path / "project-run-7"
    in_git = tmp_path / "project-run-8"
    unnamed = tmp_path / "run-9"
    nested = tmp_path / "elsewhere" / "project-run-10"
    for directory in (run, in_git, unnamed, nested):
        directory.mkdir(parents=True)
    subprocess.run(["git", "init", str(in_git)], check=True, capture_output=True)
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(
            policy=SandboxPolicy(project_root=str(root), run_directories=True),
            expected_revision=0,
        ),
    )
    closed = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(policy=SandboxPolicy(project_root=str(root)), expected_revision=0),
    )
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX, working_directory=str(run), sandbox_policy=revision.ref
    )
    sandbox = await manager.for_configuration(configuration)
    assert set(sandbox.roots) >= {str(root), str(run)}
    # A policy that does not enable run directories mounts none, whatever its name.
    with pytest.raises(DomainError) as failure:
        await manager.for_configuration(
            configuration.model_copy(update={"sandbox_policy": closed.ref})
        )
    assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED
    for cwd in (in_git, unnamed, nested):
        with pytest.raises(DomainError) as failure:
            await manager.for_configuration(
                configuration.model_copy(update={"working_directory": str(cwd)})
            )
        assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


@pytest.mark.django_db(transaction=True)
async def test_a_scope_namespace_keeps_proxies_on_one_daemon_apart(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(policy=SandboxPolicy(project_root=str(root)), expected_revision=0),
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX, working_directory=str(root), sandbox_policy=revision.ref
    )

    async def scope_name(environ: dict[str, str], state: str) -> str:
        config = SandboxConfig.from_env({**environ, "TTH_SANDBOX_MOUNT_ROOTS": str(tmp_path)})
        manager = ScopedSandboxManager(
            config, store=DjangoSandboxStore(), policies=policies, state_root=tmp_path / state
        )
        return (await manager.for_configuration(configuration)).name

    default = await scope_name({}, "first")
    # A blank namespace is none: the names scopes always had.
    assert await scope_name({"TTH_SCOPE_NAMESPACE": " "}, "second") == default
    namespaced = await scope_name({"TTH_SCOPE_NAMESPACE": "scbench"}, "third")
    assert namespaced != default
    assert SCOPE_NAME.fullmatch(namespaced)


@pytest.mark.django_db(transaction=True)
async def test_isolation_keys_keep_harnesses_in_separate_scopes(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(policy=SandboxPolicy(project_root=str(root)), expected_revision=0),
    )
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX, working_directory=str(root), sandbox_policy=revision.ref
    )

    def keyed(key: str) -> HarnessConfiguration:
        return HarnessConfiguration.model_validate(
            {**configuration.model_dump(), "isolation_key": key}
        )

    shared = await manager.for_configuration(configuration)
    first = await manager.for_configuration(keyed("person-1"))
    second = await manager.for_configuration(keyed("person-2"))

    # Without a key, the name harnesses always had.
    identity = [revision.ref.model_dump(mode="json"), "codex", [str(root.resolve())]]
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    assert shared.name == SCOPE_PREFIX + digest[:24]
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
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(policy=SandboxPolicy(project_root=str(root)), expected_revision=0),
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX,
        working_directory=str(root),
        sandbox_policy=revision.ref,
        isolation_key="person-1",
    )
    asked: list[str] = []

    async def running_endpoint(self: IsolatedSandbox, kind: HarnessKind) -> None:
        asked.append(self.name)

    monkeypatch.setattr(IsolatedSandbox, "running_endpoint", running_endpoint)

    def manager() -> ScopedSandboxManager:
        # A fresh manager, as after a proxy restart.
        return ScopedSandboxManager(
            SandboxConfig(mount_roots=(str(tmp_path),)),
            store=DjangoSandboxStore(),
            policies=policies,
            state_root=tmp_path / "private",
        )

    prepared = await manager().for_configuration(configuration)
    unkeyed = await manager().for_configuration(
        configuration.model_copy(update={"isolation_key": None})
    )
    # The binding carries its configuration through persistence as JSON.
    persisted = HarnessConfiguration.model_validate_json(configuration.model_dump_json())
    await manager().running_endpoint(persisted)

    assert asked == [prepared.name]
    assert prepared.name != unkeyed.name


@pytest.mark.django_db(transaction=True)
async def test_status_and_prepare_go_to_the_configurations_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(policy=SandboxPolicy(project_root=str(root)), expected_revision=0),
    )
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX, working_directory=str(root), sandbox_policy=revision.ref
    )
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


def _repository(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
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
        ],
        check=True,
        capture_output=True,
    )
    return path


def _worktree(repository: Path, path: Path, branch: str) -> Path:
    subprocess.run(
        ["git", "-C", str(repository), "worktree", "add", "-b", branch, str(path)],
        check=True,
        capture_output=True,
    )
    return path


@pytest.mark.django_db(transaction=True)
async def test_companion_repository_worktrees_are_writable_workspaces(tmp_path: Path) -> None:
    root = _repository(tmp_path / "project")
    sdk = _repository(tmp_path / "sdk")
    unlisted = _repository(tmp_path / "unlisted")
    run = _worktree(root, tmp_path / "project-run-1", "run-1")
    sdk_run = _worktree(sdk, tmp_path / "sdk-run-1", "run-1")
    unlisted_run = _worktree(unlisted, tmp_path / "unlisted-run-1", "run-1")
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(
            policy=SandboxPolicy(project_root=str(root), companion_repositories=(str(sdk),)),
            expected_revision=0,
        ),
    )
    assert revision.policy.companion_repositories == (str(sdk),)
    closed = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(policy=SandboxPolicy(project_root=str(root)), expected_revision=0),
    )
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX,
        working_directory=str(run),
        workspace_roots=(str(sdk_run),),
        sandbox_policy=revision.ref,
    )
    sandbox = await manager.for_configuration(configuration)
    assert set(sandbox.roots) == {
        str(root),
        str(run),
        str(sdk_run),
        str(sdk / ".git"),
    }
    # The companion's own checkout is readable, mounted before its Git
    # directory inside it, so paths relative to the project resolve.
    assert sandbox.read_only_roots == (str(sdk),)
    binds = list(sandbox._split_binds())
    assert binds.index(str(sdk)) < binds.index(str(sdk / ".git"))
    assert sandbox._split_binds()[str(sdk)] == (str(sdk), True)
    assert sandbox._split_binds()[str(sdk / ".git")] == (str(sdk / ".git"), False)
    # A run's companion worktree is part of its scope's identity.
    alone = await manager.for_configuration(
        configuration.model_copy(update={"workspace_roots": ()})
    )
    assert alone.name != sandbox.name and str(sdk_run) not in alone.roots
    refused = [
        # The companion's own checkout, where someone else may be working, as
        # a writable workspace.
        configuration.model_copy(update={"workspace_roots": (str(sdk),)}),
        # A worktree of a repository the policy does not list.
        configuration.model_copy(update={"workspace_roots": (str(unlisted_run),)}),
        # A policy that lists no companions.
        configuration.model_copy(update={"sandbox_policy": closed.ref}),
    ]
    for denied in refused:
        with pytest.raises(DomainError) as failure:
            await manager.for_configuration(denied)
        assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED
    outside = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(root), str(run))),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    with pytest.raises(DomainError) as failure:
        await outside.for_configuration(configuration)
    assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("inside_project", [False, True])
async def test_companion_worktrees_inside_the_checkout_are_writable_workspaces(
    tmp_path: Path,
    inside_project: bool,
) -> None:
    root = _repository(tmp_path / "project")
    sdk = _repository(tmp_path / "sdk")
    (sdk / "src").mkdir()
    parent = root if inside_project else sdk
    nested = _worktree(sdk, parent / ".worktrees" / "feat", "feat")
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(
            policy=SandboxPolicy(project_root=str(root), companion_repositories=(str(sdk),)),
            expected_revision=0,
        ),
    )
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX,
        working_directory=str(root),
        workspace_roots=(str(nested),),
        sandbox_policy=revision.ref,
    )
    sandbox = await manager.for_configuration(configuration)
    expected = {str(root), str(sdk / ".git")}
    if not inside_project:
        expected.add(str(nested))
    assert set(sandbox.roots) == expected
    assert sandbox.read_only_roots == (str(sdk),)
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
    assert str(sdk / ".git") not in alone.roots
    # A directory of the companion's own checkout stays read-only.
    with pytest.raises(DomainError) as failure:
        await manager.for_configuration(
            configuration.model_copy(update={"workspace_roots": (str(sdk / "src"),)})
        )
    assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("inside_project", [False, True])
async def test_a_companion_git_directory_cannot_redirect_the_next_sandbox(
    tmp_path: Path, inside_project: bool
) -> None:
    """A sandbox writes a companion's Git directory; pointing it at another
    repository must not make that repository writable in the next sandbox."""
    root = _repository(tmp_path / "project")
    sdk = _repository(tmp_path / "sdk")
    secret = _repository(tmp_path / "secret")
    sdk_run = _worktree(sdk, (root if inside_project else tmp_path) / "sdk-run-1", "run-1")
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(
            policy=SandboxPolicy(project_root=str(root), companion_repositories=(str(sdk),)),
            expected_revision=0,
        ),
    )
    assert (
        await policies.resolve(revision.ref.id, revision.ref.revision)
    ).companion_directories == {str(sdk): str(sdk / ".git")}
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX,
        working_directory=str(root),
        workspace_roots=(str(sdk_run),),
        sandbox_policy=revision.ref,
    )
    sandbox = await manager.for_configuration(configuration)
    assert str(sdk / ".git") in sandbox.roots
    # What an agent can do with the companion's Git directory mounted writable.
    (sdk / ".git" / "commondir").write_text(f"{secret / '.git'}\n")
    (sdk / ".git" / "worktrees" / "sdk-run-1" / "commondir").write_text(f"{secret / '.git'}\n")
    manager.instances.clear()
    with pytest.raises(DomainError) as failure:
        await manager.for_configuration(configuration)
    assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED
    # Neither is the redirected repository mounted beside the project.
    alone = await manager.for_configuration(
        configuration.model_copy(update={"workspace_roots": ()})
    )
    assert not any(Path(path).is_relative_to(secret) for path in alone._mount_roots())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("violation", ["read_only", "inside_project", "not_repository", "nested"])
async def test_companion_repositories_must_be_separate_repositories(
    tmp_path: Path, violation: str
) -> None:
    root = _repository(tmp_path / "project")
    sdk = _repository(tmp_path / "sdk")
    plain = tmp_path / "plain"
    plain.mkdir()
    policy = SandboxPolicy(project_root=str(root), companion_repositories=(str(sdk),))
    if violation == "read_only":
        policy = policy.model_copy(update={"read_only_roots": (str(sdk),)})
    elif violation == "inside_project":
        policy = policy.model_copy(update={"companion_repositories": (str(root),)})
    elif violation == "not_repository":
        policy = policy.model_copy(update={"companion_repositories": (str(plain),)})
    else:
        inner = _repository(sdk / "inner")
        policy = policy.model_copy(update={"companion_repositories": (str(sdk), str(inner))})
    with pytest.raises(DomainError) as failure:
        await DjangoSandboxPolicyStore().save(
            "owner", uuid4(), SaveSandboxPolicy(policy=policy, expected_revision=0)
        )
    assert failure.value.code is ErrorCode.SANDBOX_POLICY_DENIED


@pytest.mark.django_db(transaction=True)
async def test_a_project_worktree_cannot_register_its_main_checkout_as_a_companion(
    tmp_path: Path,
) -> None:
    main = _repository(tmp_path / "project")
    linked = _worktree(main, tmp_path / "project-run", "run")
    policies = DjangoSandboxPolicyStore()
    policy = SandboxPolicy(project_root=str(linked), companion_repositories=(str(main),))
    with pytest.raises(DomainError, match="distinct") as failure:
        await policies.save("owner", uuid4(), SaveSandboxPolicy(policy=policy, expected_revision=0))
    assert failure.value.code is ErrorCode.SANDBOX_POLICY_DENIED

    # A previously saved conflicting revision must also deny the companion's
    # main checkout rather than fall through to primary-repository access.
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(policy=SandboxPolicy(project_root=str(linked)), expected_revision=0),
    )
    await SandboxPolicyRevisionRecord.objects.filter(policy_id=revision.ref.id).aupdate(
        rules=policy.model_dump(mode="json"),
        companion_directories={str(main): str(main / ".git")},
    )
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    for working, workspaces in ((str(main), ()), (str(linked), (str(main),))):
        with pytest.raises(DomainError, match="main checkout") as failure:
            await manager.for_configuration(
                HarnessConfiguration(
                    kind=HarnessKind.CODEX,
                    working_directory=working,
                    workspace_roots=workspaces,
                    sandbox_policy=revision.ref,
                )
            )
        assert failure.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


@pytest.mark.django_db(transaction=True)
async def test_companion_availability_does_not_change_the_mount_contract(
    tmp_path: Path,
) -> None:
    root = _repository(tmp_path / "project")
    sdk = _repository(tmp_path / "sdk")
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(
            policy=SandboxPolicy(project_root=str(root), companion_repositories=(str(sdk),)),
            expected_revision=0,
        ),
    )
    config = SandboxConfig(mount_roots=(str(tmp_path),))
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX, working_directory=str(root), sandbox_policy=revision.ref
    )

    def manager() -> ScopedSandboxManager:
        return ScopedSandboxManager(
            config, store=DjangoSandboxStore(), policies=policies, state_root=tmp_path / "private"
        )

    cached = manager()
    original = await cached.for_configuration(configuration)
    # Preserve names of scopes whose recorded contract has not changed.
    identity = [revision.ref.model_dump(mode="json"), "codex", [str(root)]]
    assert (
        original.name
        == SCOPE_PREFIX
        + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
    )
    sdk.rename(tmp_path / "unavailable-sdk")
    assert await cached.for_configuration(configuration) is original
    fresh = await manager().for_configuration(configuration)
    assert fresh.name == original.name
    assert fresh.mount_plan == original.mount_plan
    assert fresh.read_only_roots == (str(sdk),)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("metadata", [{}, {"/missing": "/missing/.git"}, [], None, {"/sdk": 3}])
async def test_incomplete_or_malformed_companion_metadata_is_denied_without_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: object
) -> None:
    root = _repository(tmp_path / "project")
    sdk = _repository(tmp_path / "sdk")
    second = _repository(tmp_path / "second")
    policies = DjangoSandboxPolicyStore()
    revision = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(
            policy=SandboxPolicy(
                project_root=str(root), companion_repositories=(str(sdk), str(second))
            ),
            expected_revision=0,
        ),
    )
    # None is not stored by JSONField; exercise an invalid scalar as well as
    # missing, partial and wrongly typed identity maps.
    stored = {str(sdk): str(sdk / ".git")} if metadata is None else metadata
    await SandboxPolicyRevisionRecord.objects.filter(policy_id=revision.ref.id).aupdate(
        companion_directories=stored
    )

    def no_discovery(*args: object) -> None:
        pytest.fail("runtime metadata rejection must not discover Git identities")

    monkeypatch.setattr("talktoharnesses.remote.sandbox_paths.repository_directory", no_discovery)
    monkeypatch.setattr("talktoharnesses.remote.scoped_sandboxes.git_directories", no_discovery)
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),)),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    with pytest.raises(DomainError, match="recorded companion identities") as failure:
        await manager.for_configuration(
            HarnessConfiguration(
                kind=HarnessKind.CODEX, working_directory=str(root), sandbox_policy=revision.ref
            )
        )
    assert failure.value.code is ErrorCode.SANDBOX_POLICY_DENIED


@pytest.mark.django_db
@pytest.mark.parametrize("companions", [False, True])
def test_runtime_policy_resolution_queries_one_revision_and_keeps_public_projection(
    tmp_path: Path,
    companions: bool,
) -> None:
    from tth_types.sandbox import SandboxPolicyRef

    from talktoharnesses.django.models import SandboxPolicyRecord

    policy_id = uuid4()
    root, sdk = tmp_path / "project", tmp_path / "sdk"
    rules = SandboxPolicy(
        project_root=str(root), companion_repositories=(str(sdk),) if companions else ()
    ).model_dump(mode="json")
    identities: dict[str, str] = {str(sdk): str(sdk / ".git")} if companions else {}
    if not companions:
        # The pre-feature wire format had neither configured companions nor identities.
        rules.pop("companion_repositories", None)
    policy = SandboxPolicyRecord.objects.create(id=policy_id, owner_id="owner", latest_revision=1)
    SandboxPolicyRevisionRecord.objects.create(
        policy=policy,
        revision=1,
        rules=rules,
        companion_directories=identities,
    )
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        resolved = DjangoSandboxPolicyStore().resolve_sync(policy_id, 1)
    assert len(queries) == 1
    assert resolved.companion_directories == identities
    assert resolved.revision.ref == SandboxPolicyRef(id=policy_id, revision=1)
    assert set(resolved.revision.model_dump()) == {"ref", "policy", "repository_directory"}


def test_scope_contract_distinguishes_read_only_destinations_and_modes() -> None:
    policy = SandboxPolicy(
        project_root="/allowed/project", companion_repositories=("/allowed/sdk",)
    )
    full = MountPlan.for_roots(("/allowed/project",), ("/allowed/sdk",))
    missing = MountPlan.for_roots(("/allowed/project",), ())
    writable = MountPlan.for_roots(("/allowed/project", "/allowed/sdk"), ())
    other = MountPlan.for_roots(("/allowed/project",), ("/allowed/other",))
    # The immutable policy's exact contract keeps its established scope key.
    assert full.scope_key(policy) == ("/allowed/project",)
    assert (
        len(
            {
                json.dumps(p.scope_key(policy), sort_keys=True)
                for p in (full, missing, writable, other)
            }
        )
        == 4
    )
