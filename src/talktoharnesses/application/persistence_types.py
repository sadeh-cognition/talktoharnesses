"""Persistence value types, command-progress merge rules, and typed handoff DTOs."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from uuid import UUID

from pydantic import Field

from talktoharnesses.application.handoff import HandoffDocument
from talktoharnesses.domain.enums import (
    CommandStatus,
    ObservedDeliveryPhase,
    RecoveryAction,
    RecoveryReasonCode,
    RecoveryResultCode,
    RecoveryTrigger,
)
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import (
    ApprovalRule,
    Command,
    HarnessConfiguration,
    InteractionAnswer,
    InteractionResolutionResult,
)
from talktoharnesses.domain.transitions import ConversationState

TERMINAL_COMMAND_STATUSES = frozenset(
    {
        CommandStatus.SETTLED,
        CommandStatus.COALESCED,
        CommandStatus.OUTCOME_UNKNOWN,
    }
)
# Statuses a writer sets deliberately (terminal outcomes plus the explicit
# release back to ACCEPTED used by failed-steer fallback); these overwrite the
# stored command rather than merge with it.
EXPLICIT_COMMAND_WRITE_STATUSES = TERMINAL_COMMAND_STATUSES | {CommandStatus.ACCEPTED}
_INFLIGHT_COMMAND_RANK = {
    CommandStatus.ACCEPTED: 0,
    CommandStatus.CLAIMED: 1,
    CommandStatus.DELIVERY_STARTED: 2,
    CommandStatus.DELIVERED: 3,
}


def merge_command_progress(stored: Command, incoming: Command) -> Command:
    """Merge an incoming command write with the stored copy so delivery
    progress (attempts, delivery_started_at, delivered_at) is never regressed
    by a writer holding a stale snapshot. delivery_started_at is what keeps
    claim_commands from re-claiming in-flight work, so losing it re-opens the
    double-delivery race."""
    if incoming.status is CommandStatus.ACCEPTED and incoming.attempts < stored.attempts:
        # A deliberate release back to ACCEPTED derives from the stored row
        # and carries its attempts count; a lower count marks a stale
        # pre-claim copy whose write must not erase claim/delivery progress.
        return stored
    if incoming.status in EXPLICIT_COMMAND_WRITE_STATUSES:
        if incoming.attempts >= stored.attempts:
            return incoming
        return incoming.model_copy(update={"attempts": stored.attempts})
    if stored.status in TERMINAL_COMMAND_STATUSES:
        return stored
    status = incoming.status
    if _INFLIGHT_COMMAND_RANK.get(stored.status, 0) > _INFLIGHT_COMMAND_RANK.get(status, 0):
        status = stored.status
    leases = [
        lease for lease in (stored.lease_expires_at, incoming.lease_expires_at) if lease is not None
    ]
    return incoming.model_copy(
        update={
            "status": status,
            "attempts": max(stored.attempts, incoming.attempts),
            "delivery_started_at": incoming.delivery_started_at or stored.delivery_started_at,
            "delivered_at": incoming.delivered_at or stored.delivered_at,
            "target_turn_id": incoming.target_turn_id or stored.target_turn_id,
            "lease_expires_at": max(leases) if leases else None,
            "worker_id": incoming.worker_id or stored.worker_id,
        }
    )


@dataclass(frozen=True, slots=True)
class PruneResult:
    """Outcome of one conversation's history-pruning transaction.

    Carries everything ``run_cleanup`` needs to attempt candidate-runtime
    session rotation without a second read: the previous native session
    identity, the active binding's configuration, the retained handoff to
    seed a replacement session, and the state version/events already
    committed by the prune itself.
    """

    conversation_id: UUID
    owner_id: str
    binding_id: UUID
    previous_native_session_id: str | None
    configuration: HarnessConfiguration
    handoff: HandoffDocument
    version: int
    session_rotated_events: tuple[ConversationEvent, ...] = ()
    pruned_turn_count: int = 0
    cancelled_waiting_count: int = 0


@dataclass(frozen=True, slots=True)
class DryRunCounts:
    """Aggregate read-only retention preview counts across owners."""

    soft_deleted_conversations: int = 0
    history_conversations: int = 0
    terminal_turns: int = 0
    waiting_turns: int = 0


class CommittedInteractionResolution(InteractionResolutionResult):
    """Persistence-layer resolution result carrying the committed state and
    events so ``InteractionBroker`` can publish and release without re-reading."""

    committed_state: ConversationState | None = Field(default=None, exclude=True)
    committed_events: tuple[ConversationEvent, ...] = Field(default=(), exclude=True)


@dataclass(frozen=True, slots=True)
class SwitchPreparation:
    """Aggregate and retained handoff read from one committed version."""

    state: ConversationState
    handoff: HandoffDocument


@dataclass(frozen=True, slots=True)
class ClaimedCommand:
    command: Command
    fence: int


@dataclass(frozen=True, slots=True)
class ConversationOwnership:
    conversation_id: UUID
    worker_id: str
    fence: int
    lease_expires_at: datetime
    recovery_attempt_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class WorkerFence:
    """Paired worker identity and fencing token; half-populated fences cannot exist."""

    worker_id: str
    fence: int

    @classmethod
    def from_optional(cls, worker_id: str | None, fence: int | None) -> WorkerFence | None:
        if worker_id is None and fence is None:
            return None
        if worker_id is None or fence is None:
            raise ValueError("worker_id and fence must both be set or both be None")
        return cls(worker_id=worker_id, fence=fence)


class LeaseStatus(Enum):
    UNOWNED = "unowned"
    HELD_BY_SELF = "held_by_self"
    HELD_BY_OTHER = "held_by_other"
    EXPIRED_TAKEOVER = "expired_takeover"


@dataclass(frozen=True, slots=True)
class ConversationLease:
    """Authoritative classifier for a conversation row's runtime lease state."""

    worker_id: str | None
    fence: int
    expires_at: datetime | None

    def is_live(self, now: datetime) -> bool:
        return self.worker_id is not None and self.expires_at is not None and self.expires_at >= now

    def matches(self, lease: WorkerFence, now: datetime) -> bool:
        return self.is_live(now) and self.worker_id == lease.worker_id and self.fence == lease.fence

    def classify(self, worker_id: str, now: datetime) -> LeaseStatus:
        if self.worker_id is None:
            return LeaseStatus.UNOWNED
        if self.expires_at is not None and self.expires_at >= now:
            if self.worker_id == worker_id:
                return LeaseStatus.HELD_BY_SELF
            return LeaseStatus.HELD_BY_OTHER
        if self.worker_id != worker_id:
            return LeaseStatus.EXPIRED_TAKEOVER
        return LeaseStatus.UNOWNED


@dataclass(frozen=True, slots=True)
class ManualInteractionResolution:
    expected_version: int
    state: ConversationState
    events: Sequence[ConversationEvent]
    answer: InteractionAnswer
    resolution_event_sequence: int
    create_rule: ApprovalRule | None = None
    deciding_rule: ApprovalRule | None = None
    provider_kind: str | None = None
    provider_request_ids: dict[str, str] | None = None
    mark_policy_evaluated: bool = False
    lease: WorkerFence | None = None


@dataclass(frozen=True, slots=True)
class CancelInteractionResolution:
    expected_version: int
    state: ConversationState
    events: Sequence[ConversationEvent]
    answer: InteractionAnswer
    resolution_event_sequence: int
    lease: WorkerFence | None = None


@dataclass(frozen=True, slots=True)
class AutomaticPolicyEvaluation:
    interaction_id: UUID
    evaluated_at: datetime
    lease: WorkerFence | None = None


InteractionResolutionCommand = (
    ManualInteractionResolution | CancelInteractionResolution | AutomaticPolicyEvaluation
)


@dataclass(frozen=True, slots=True)
class RecoveryClassification:
    command_id: UUID | None
    turn_id: UUID | None
    trigger: RecoveryTrigger
    observed_delivery_phase: ObservedDeliveryPhase
    action: RecoveryAction
    reason_code: RecoveryReasonCode


@dataclass(frozen=True, slots=True)
class RecoveryCompletion:
    attempt_id: UUID
    classification: RecoveryClassification
    result: RecoveryResultCode
    completed_at: datetime


@dataclass(frozen=True, slots=True)
class RecoveryAttempt:
    id: UUID
    conversation_id: UUID
    binding_id: UUID
    command_id: UUID | None
    turn_id: UUID | None
    worker_id: str
    fence: int
    trigger: RecoveryTrigger | str
    observed_delivery_phase: ObservedDeliveryPhase | str
    action: RecoveryAction | str
    result: RecoveryResultCode | str | None
    reason_code: RecoveryReasonCode | str
    started_at: datetime
    completed_at: datetime | None


@dataclass(frozen=True, slots=True)
class LostLease:
    conversation_id: UUID
    fence: int
