"""Exercise the Docker gate's policy boundary without starting containers."""

from pathlib import Path
from uuid import uuid4

import pytest
from tests.live.test_sandbox_docker import _OnePolicy
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessConfiguration
from tth_types.sandbox import SandboxPolicy, SandboxPolicyRef, SandboxPolicyRevision

from talktoharnesses.django.sandbox_store import DjangoSandboxStore
from talktoharnesses.remote.sandbox import SandboxConfig
from talktoharnesses.remote.scoped_sandboxes import ScopedSandboxManager
from talktoharnesses.sandbox_policies import SandboxPolicyStore


async def test_live_policy_fixture_resolves_isolation_keys_without_docker(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    revision = SandboxPolicyRevision(
        ref=SandboxPolicyRef(id=uuid4(), revision=1),
        policy=SandboxPolicy(project_root=str(root)),
    )
    policies: SandboxPolicyStore = _OnePolicy(revision)
    resolved = await policies.resolve(revision.ref.id, revision.ref.revision)
    assert resolved.revision is revision and not resolved.companion_directories
    with pytest.raises(TypeError):
        resolved.companion_directories["checkout"] = "git"  # type: ignore[index]
    manager = ScopedSandboxManager(
        SandboxConfig(mount_roots=(str(root),), host_path_map={}),
        store=DjangoSandboxStore(),
        policies=policies,
        state_root=tmp_path / "private",
    )
    configuration = HarnessConfiguration(
        kind=HarnessKind.CODEX,
        working_directory=str(root),
        sandbox_policy=revision.ref,
        isolation_key="person-1",
    )
    first = await manager.for_configuration(configuration)
    second = await manager.for_configuration(
        configuration.model_copy(update={"isolation_key": "person-2"})
    )
    same = await manager.for_configuration(configuration.model_copy(update={"model": "gpt-5"}))
    assert first.name != second.name
    assert same is first
