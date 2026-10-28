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

from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore
from talktoharnesses.django.sandbox_store import DjangoSandboxStore
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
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
