"""Owner-scoped policy writes with optimistic concurrency and immutable revisions."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from talktoharnesses.domain.transitions import ConversationState
from pathlib import Path

from asgiref.sync import sync_to_async
from django.db import models, transaction
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.sandbox import (
    SandboxPolicy,
    SandboxPolicyRef,
    SandboxPolicyRevision,
    SaveSandboxPolicy,
)

from talktoharnesses.django.models import SandboxPolicyRecord, SandboxPolicyRevisionRecord
from talktoharnesses.remote.sandbox_paths import (
    main_checkout_git_directory,
    repository_directory,
)


def _revision(policy_id: UUID, row: SandboxPolicyRevisionRecord) -> SandboxPolicyRevision:
    return SandboxPolicyRevision(
        ref=SandboxPolicyRef(id=policy_id, revision=row.revision),
        policy=SandboxPolicy.model_validate(row.rules),
        repository_directory=row.repository_directory,
    )


class DjangoSandboxPolicyStore:
    async def get(
        self, owner_id: str, policy_id: UUID, revision: int | None = None
    ) -> SandboxPolicyRevision:
        return await sync_to_async(self._get, thread_sensitive=True)(owner_id, policy_id, revision)

    def _get(self, owner_id: str, policy_id: UUID, revision: int | None) -> SandboxPolicyRevision:
        # The owner's policy and the revision asked for (its latest when none
        # is) in one query.
        rows = SandboxPolicyRevisionRecord.objects.filter(
            policy_id=policy_id, policy__owner_id=owner_id
        )
        rows = (
            rows.filter(revision=revision)
            if revision
            else rows.filter(revision=models.F("policy__latest_revision"))
        )
        row = rows.only("id", "revision", "rules", "repository_directory").first()
        if row is None:
            if not SandboxPolicyRecord.objects.filter(pk=policy_id, owner_id=owner_id).exists():
                raise DomainError(ErrorCode.NOT_FOUND, "Sandbox policy not found.")
            raise DomainError(ErrorCode.NOT_FOUND, "Sandbox policy revision not found.")
        return _revision(policy_id, row)

    async def resolve(self, policy_id: UUID, revision: int) -> SandboxPolicyRevision:
        return await sync_to_async(self.resolve_sync, thread_sensitive=True)(policy_id, revision)

    def resolve_sync(self, policy_id: UUID, revision: int) -> SandboxPolicyRevision:
        row = (
            SandboxPolicyRevisionRecord.objects.filter(policy_id=policy_id, revision=revision)
            .only("id", "revision", "rules", "repository_directory")
            .first()
        )
        if row is None:
            raise DomainError(ErrorCode.NOT_FOUND, "Sandbox policy revision not found.")
        return _revision(policy_id, row)

    async def save(
        self, owner_id: str, policy_id: UUID, request: SaveSandboxPolicy
    ) -> SandboxPolicyRevision:
        # The paths and repositories are checked before the transaction: its
        # first write locks the database, and Git takes a while.
        normalized, repository = await sync_to_async(_normalize, thread_sensitive=False)(
            request.policy
        )
        return await sync_to_async(self._save, thread_sensitive=True)(
            owner_id, policy_id, request.expected_revision, normalized, repository
        )

    @transaction.atomic
    def _save(
        self,
        owner_id: str,
        policy_id: UUID,
        expected_revision: int,
        normalized: SandboxPolicy,
        repository: str | None,
    ) -> SandboxPolicyRevision:
        policy, _ = SandboxPolicyRecord.objects.get_or_create(
            pk=policy_id, defaults={"owner_id": owner_id}
        )
        if policy.owner_id != owner_id:
            raise DomainError(ErrorCode.NOT_FOUND, "Sandbox policy not found.")
        changed = SandboxPolicyRecord.objects.filter(
            pk=policy_id, latest_revision=expected_revision
        ).update(latest_revision=expected_revision + 1)
        if not changed:
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "Sandbox policy changed; reload it.")
        revision = expected_revision + 1
        SandboxPolicyRevisionRecord.objects.create(
            policy=policy,
            revision=revision,
            rules=normalized.model_dump(mode="json"),
            repository_directory=repository,
        )
        return SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=policy_id, revision=revision),
            policy=normalized,
            repository_directory=repository,
        )


def _normalize(policy: SandboxPolicy) -> tuple[SandboxPolicy, str | None]:
    """Blocking; ``policy`` with its paths resolved, and the project's common
    Git directory."""
    try:
        root = Path(policy.project_root).resolve(strict=True)
        read_only_roots = tuple(
            str(Path(path).resolve(strict=True)) for path in policy.read_only_roots
        )
        companions = tuple(
            Path(path).resolve(strict=True) for path in policy.companion_repositories
        )
    except OSError as exc:
        raise DomainError(
            ErrorCode.SANDBOX_POLICY_DENIED, "A sandbox mount path does not exist."
        ) from exc
    if not root.is_dir():
        raise DomainError(ErrorCode.SANDBOX_POLICY_DENIED, "Project root is not a directory.")
    repository = repository_directory(root)
    _check_companions(root, read_only_roots, companions, repository)
    normalized = policy.model_copy(
        update={
            "project_root": str(root),
            "read_only_roots": read_only_roots,
            "companion_repositories": tuple(str(path) for path in companions),
        }
    )
    return normalized, repository


def _check_companions(
    root: Path,
    read_only_roots: tuple[str, ...],
    companions: tuple[Path, ...],
    repository: str | None,
) -> None:
    """Each companion must be the main checkout of a Git repository, whose
    common Git directory is ``<checkout>/.git`` (sandbox resolution derives it
    so), apart from the project root and every read-only root: their linked
    worktrees are mounted writable, so no other mount may contain them or lie
    within them.
    """
    if len(set(companions)) != len(companions):
        raise DomainError(ErrorCode.SANDBOX_POLICY_DENIED, "Companion repositories must be unique.")
    for companion in companions:
        others = (
            root,
            *(Path(path) for path in read_only_roots),
            *(other for other in companions if other != companion),
        )
        if any(
            companion.is_relative_to(other) or other.is_relative_to(companion) for other in others
        ):
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED,
                "Companion repositories must be apart from each other, the project root "
                "and the read-only roots.",
            )
        common = repository_directory(companion) if companion.is_dir() else None
        if common != main_checkout_git_directory(companion):
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED,
                "A companion repository must be the main checkout of a Git repository.",
            )
        if common == repository:
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED,
                "A companion repository must be distinct from the project repository.",
            )


def approval_is_blocked(state: ConversationState, interaction_id: UUID) -> bool:
    from tth_types.harness import ApprovalRequestPayload

    from talktoharnesses.command_policy import check_approval_request, has_approval_command

    binding = state.binding
    interaction = state.interactions.get(interaction_id)
    if binding is None or binding.configuration.sandbox_policy is None or interaction is None:
        return False
    request = interaction.request
    if not isinstance(request, ApprovalRequestPayload):
        return False
    if not has_approval_command(request):
        return False
    ref = binding.configuration.sandbox_policy
    revision = DjangoSandboxPolicyStore().resolve_sync(ref.id, ref.revision)
    decision = check_approval_request(
        request, binding.configuration.working_directory, revision.policy.command_rules
    )
    return decision is not None and not decision.allowed
