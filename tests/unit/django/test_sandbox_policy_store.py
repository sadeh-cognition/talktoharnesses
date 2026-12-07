"""DjangoSandboxPolicyStore: what a policy revision may name, and how it is read back."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from tests.sandbox_policy_fixtures import git_repo, git_worktree, save_policy
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.sandbox import SandboxPolicy, SandboxPolicyRef

from talktoharnesses.django.models import SandboxPolicyRecord, SandboxPolicyRevisionRecord
from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("violation", "message"),
    [
        ("read_only", "apart"),
        ("inside_project", "apart"),
        ("nested", "apart"),
        ("duplicate", "unique"),
        ("project_repository", "distinct"),
    ],
)
async def test_companion_repositories_must_be_separate_repositories(
    tmp_path: Path, violation: str, message: str
) -> None:
    root = git_repo(tmp_path / "project")
    sdk = git_repo(tmp_path / "sdk")
    fields: dict[str, object] = {"companion_repositories": (str(sdk),)}
    if violation == "read_only":
        fields["read_only_roots"] = (str(sdk),)
    elif violation == "inside_project":
        fields["companion_repositories"] = (str(root),)
    elif violation == "nested":
        fields["companion_repositories"] = (str(sdk), str(git_repo(sdk / "inner")))
    elif violation == "duplicate":
        # Two names for one checkout.
        alias = tmp_path / "sdk-alias"
        alias.symlink_to(sdk)
        fields["companion_repositories"] = (str(sdk), str(alias))
    else:
        # A project in a linked worktree naming its own main checkout.
        root = git_worktree(root, tmp_path / "project-run", "run")
        fields["companion_repositories"] = (str(tmp_path / "project"),)
    with pytest.raises(DomainError, match=message) as failure:
        await save_policy(root, **fields)
    assert failure.value.code is ErrorCode.SANDBOX_POLICY_DENIED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("checkout", ["not_repository", "linked_worktree", "separate_git_dir"])
async def test_a_companion_must_be_a_main_checkout_with_its_git_directory_at_dot_git(
    tmp_path: Path, checkout: str
) -> None:
    """Sandbox resolution derives a companion's common Git directory as
    ``<checkout>/.git``, so saving refuses any checkout where it is not."""
    root = git_repo(tmp_path / "project")
    companion = tmp_path / "sdk"
    if checkout == "not_repository":
        companion.mkdir()
    elif checkout == "linked_worktree":
        git_worktree(git_repo(tmp_path / "upstream"), companion, "run")
    else:
        git_repo(companion, "--separate-git-dir", str(companion / ".repo"))
    with pytest.raises(DomainError, match="main checkout") as failure:
        await save_policy(root, companion_repositories=(str(companion),))
    assert failure.value.code is ErrorCode.SANDBOX_POLICY_DENIED


@pytest.mark.django_db
@pytest.mark.parametrize("companions", [False, True])
def test_runtime_policy_resolution_queries_one_revision_and_keeps_public_projection(
    tmp_path: Path,
    companions: bool,
) -> None:
    policy_id = uuid4()
    root, sdk = tmp_path / "project", tmp_path / "sdk"
    rules = SandboxPolicy(
        project_root=str(root), companion_repositories=(str(sdk),) if companions else ()
    ).model_dump(mode="json")
    if not companions:
        # The pre-feature wire format had no configured companions.
        rules.pop("companion_repositories", None)
    policy = SandboxPolicyRecord.objects.create(id=policy_id, owner_id="owner", latest_revision=1)
    SandboxPolicyRevisionRecord.objects.create(policy=policy, revision=1, rules=rules)

    with CaptureQueriesContext(connection) as queries:
        resolved = DjangoSandboxPolicyStore().resolve_sync(policy_id, 1)
    assert len(queries) == 1
    assert resolved.ref == SandboxPolicyRef(id=policy_id, revision=1)
    assert resolved.policy.companion_repositories == ((str(sdk),) if companions else ())
    assert set(resolved.model_dump()) == {"ref", "policy", "repository_directory"}


@pytest.mark.django_db
def test_owner_lookup_reads_policy_and_revision_in_one_query() -> None:
    policy_id = uuid4()
    policy = SandboxPolicyRecord.objects.create(id=policy_id, owner_id="owner", latest_revision=2)
    for revision in (1, 2):
        SandboxPolicyRevisionRecord.objects.create(
            policy=policy,
            revision=revision,
            rules=SandboxPolicy(project_root=f"/project-{revision}").model_dump(mode="json"),
        )
    store = DjangoSandboxPolicyStore()

    with CaptureQueriesContext(connection) as queries:
        latest = store._get("owner", policy_id, None)
    assert len(queries) == 1
    assert latest.ref == SandboxPolicyRef(id=policy_id, revision=2)
    assert latest.policy.project_root == "/project-2"
    assert store._get("owner", policy_id, 1).policy.project_root == "/project-1"

    # Another owner's policy looks missing; a missing revision of one's own says so.
    for owner, revision, message in (
        ("intruder", None, "Sandbox policy not found."),
        ("intruder", 1, "Sandbox policy not found."),
        ("owner", 3, "Sandbox policy revision not found."),
    ):
        with pytest.raises(DomainError) as raised:
            store._get(owner, policy_id, revision)
        assert (raised.value.code, raised.value.message) == (ErrorCode.NOT_FOUND, message)
