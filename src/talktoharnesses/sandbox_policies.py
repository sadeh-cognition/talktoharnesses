"""Persistence boundary for immutable project sandbox policies."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from tth_types.sandbox import SandboxPolicyRevision, SaveSandboxPolicy


@dataclass(frozen=True)
class ResolvedSandboxPolicy:
    """One immutable authorization record; ``revision`` is its public projection.

    Companion identities use the persisted direction: checkout to common Git directory.
    """

    revision: SandboxPolicyRevision
    companion_directories: Mapping[str, str]


class SandboxPolicyStore(Protocol):
    async def get(
        self, owner_id: str, policy_id: UUID, revision: int | None = None
    ) -> SandboxPolicyRevision: ...

    async def save(
        self, owner_id: str, policy_id: UUID, request: SaveSandboxPolicy
    ) -> SandboxPolicyRevision: ...

    async def resolve(self, policy_id: UUID, revision: int) -> ResolvedSandboxPolicy:
        """Runtime-only lookup of a binding already authorized by the service."""
        ...
