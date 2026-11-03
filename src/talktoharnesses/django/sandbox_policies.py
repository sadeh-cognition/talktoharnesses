"""Owner-scoped policy writes with optimistic concurrency and immutable revisions."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from talktoharnesses.domain.transitions import ConversationState
from pathlib import Path

from asgiref.sync import sync_to_async
from django.db import transaction
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.sandbox import (
    SandboxPolicy,
    SandboxPolicyRef,
    SandboxPolicyRevision,
    SaveSandboxPolicy,
)

from talktoharnesses.django.models import SandboxPolicyRecord, SandboxPolicyRevisionRecord
from talktoharnesses.remote.sandbox_paths import repository_directory
from talktoharnesses.sandbox_policies import ResolvedSandboxPolicy


class DjangoSandboxPolicyStore:
    async def get(
        self, owner_id: str, policy_id: UUID, revision: int | None = None
    ) -> SandboxPolicyRevision:
        return await sync_to_async(self._get, thread_sensitive=True)(owner_id, policy_id, revision)

    def _get(self, owner_id: str, policy_id: UUID, revision: int | None) -> SandboxPolicyRevision:
        policy = SandboxPolicyRecord.objects.filter(pk=policy_id, owner_id=owner_id).first()
        if policy is None:
            raise DomainError(ErrorCode.NOT_FOUND, "Sandbox policy not found.")
        return self.resolve_sync(policy_id, revision or policy.latest_revision).revision

    async def resolve(self, policy_id: UUID, revision: int) -> ResolvedSandboxPolicy:
        return await sync_to_async(self.resolve_sync, thread_sensitive=True)(policy_id, revision)

    def resolve_sync(self, policy_id: UUID, revision: int) -> ResolvedSandboxPolicy:
        row = SandboxPolicyRevisionRecord.objects.filter(
            policy_id=policy_id, revision=revision
        ).first()
        if row is None:
            raise DomainError(ErrorCode.NOT_FOUND, "Sandbox policy revision not found.")
        public = SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=policy_id, revision=revision),
            policy=SandboxPolicy.model_validate(row.rules),
            repository_directory=row.repository_directory,
        )
        metadata = row.companion_directories
        if (
            not isinstance(metadata, dict)
            or any(
                not isinstance(checkout, str)
                or not isinstance(common, str)
                or not Path(checkout).is_absolute()
                or not Path(common).is_absolute()
                or Path(common).parent != Path(checkout)
                for checkout, common in metadata.items()
            )
            or set(metadata) != set(public.policy.companion_repositories)
        ):
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED,
                "Sandbox policy has incomplete or invalid recorded companion identities.",
            )
        return ResolvedSandboxPolicy(public, MappingProxyType(dict(metadata)))

    async def save(
        self, owner_id: str, policy_id: UUID, request: SaveSandboxPolicy
    ) -> SandboxPolicyRevision:
        # The paths and repositories are checked before the transaction: its
        # first write locks the database, and Git takes a while.
        normalized, repository, companions = await sync_to_async(
            _normalize, thread_sensitive=False
        )(request.policy)
        return await sync_to_async(self._save, thread_sensitive=True)(
            owner_id, policy_id, request.expected_revision, normalized, repository, companions
        )

    @transaction.atomic
    def _save(
        self,
        owner_id: str,
        policy_id: UUID,
        expected_revision: int,
        normalized: SandboxPolicy,
        repository: str | None,
        companions: dict[str, str],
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
            companion_directories=companions,
        )
        return SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=policy_id, revision=revision),
            policy=normalized,
            repository_directory=repository,
        )


def _normalize(policy: SandboxPolicy) -> tuple[SandboxPolicy, str | None, dict[str, str]]:
    """Blocking; ``policy`` with its paths resolved, the project's common Git
    directory, and each companion checkout's."""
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
    directories = _check_companions(root, read_only_roots, companions, repository)
    normalized = policy.model_copy(
        update={
            "project_root": str(root),
            "read_only_roots": read_only_roots,
            "companion_repositories": tuple(str(path) for path in companions),
        }
    )
    return normalized, repository, directories


def _check_companions(
    root: Path,
    read_only_roots: tuple[str, ...],
    companions: tuple[Path, ...],
    repository: str | None,
) -> dict[str, str]:
    """Each companion repository's common Git directory, by its checkout.

    Each must be the main checkout of a Git repository, apart from the project
    root and every read-only root: their linked worktrees are mounted writable,
    so no other mount may contain them or lie within them.
    """
    if len(set(companions)) != len(companions):
        raise DomainError(ErrorCode.SANDBOX_POLICY_DENIED, "Companion repositories must be unique.")
    directories: dict[str, str] = {}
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
        if common is None or Path(common).parent != companion:
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED,
                "A companion repository must be the main checkout of a Git repository.",
            )
        if common == repository:
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED,
                "A companion repository must be distinct from the project repository.",
            )
        directories[str(companion)] = common
    return directories


def approval_is_blocked(state: ConversationState, interaction_id: UUID) -> bool:
    from tth_types.harness import ApprovalRequestPayload

    from talktoharnesses.command_policy import approval_argv, check_argv

    binding = state.binding
    interaction = state.interactions.get(interaction_id)
    if binding is None or binding.configuration.sandbox_policy is None or interaction is None:
        return False
    request = interaction.request
    if not isinstance(request, ApprovalRequestPayload):
        return False
    argv = approval_argv(request)
    if argv is None:
        return False
    ref = binding.configuration.sandbox_policy
    resolved = DjangoSandboxPolicyStore().resolve_sync(ref.id, ref.revision)
    return not check_argv(
        argv, binding.configuration.working_directory, resolved.revision.policy.command_rules
    ).allowed
