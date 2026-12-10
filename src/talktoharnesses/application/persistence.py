"""Coarse asynchronous persistence protocols (business operations, not CRUD)."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from tth_types.model_calls import ModelCallSections, TurnModelCalls, TurnModelCallsReport

from talktoharnesses.application.handoff import HandoffDocument, HandoffMark
from talktoharnesses.domain.enums import CommandStatus
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import (
    ActivityProjection,
    ApprovalRule,
    ApprovalRuleProjection,
    Command,
    ConversationSearchHit,
    ConversationShell,
    ConversationSnapshot,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessInstance,
    HarnessProbeProjection,
    HarnessProjection,
    InteractionAnswer,
    InteractionAuditProjection,
    InteractionProjection,
    InteractionResolutionResult,
    LaunchSnapshot,
    MessageProjection,
    Page,
    PlanProjection,
    ProcessRecord,
    RetentionPolicyProjection,
    RetentionPreviewProjection,
    ToolProjection,
    TurnProjection,
)
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.domain.turn_summaries import ConversationUsage, TurnSummaries, TurnSummaryQuery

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
class RecoveryAttempt:
    id: UUID
    conversation_id: UUID
    binding_id: UUID
    command_id: UUID | None
    turn_id: UUID | None
    worker_id: str
    fence: int
    trigger: str
    observed_delivery_phase: str
    action: str
    result: str | None
    reason_code: str
    started_at: datetime
    completed_at: datetime | None


@dataclass(frozen=True, slots=True)
class LostLease:
    conversation_id: UUID
    fence: int


class Persistence(Protocol):
    """Injected durable state boundary required for all execution paths.

    Implementations (e.g. Django) live in later phases. Callers must refuse
    to execute turns when no persistence implementation is configured
    (``ErrorCode.PERSISTENCE_REQUIRED``).
    """

    async def get_snapshot(self, conversation_id: UUID, owner_id: str) -> ConversationState:
        """Load an owner-scoped conversation aggregate snapshot."""
        ...

    async def get_worker_snapshot(self, conversation_id: UUID) -> ConversationState:
        """Load a conversation aggregate for a worker (no owner check)."""
        ...

    async def save_snapshot(self, state: ConversationState) -> ConversationState:
        """Persist a snapshot using optimistic concurrency on ``version``."""
        ...

    async def accept_command(self, command: Command) -> Command:
        """Accept a command idempotently by ``(conversation_id, idempotency_key)``."""
        ...

    async def claim_commands(
        self,
        worker_id: str,
        limit: int,
        *,
        lease_duration: float,
    ) -> Sequence[ClaimedCommand]:
        """Claim accepted work after acquiring/renewing conversation ownership."""
        ...

    async def renew_command_lease(
        self,
        command_id: UUID,
        worker_id: str,
        *,
        lease_duration: float,
        fence: int | None = None,
    ) -> None:
        """Extend a claimed/in-flight command lease owned by ``worker_id``."""
        ...

    async def update_command(
        self,
        command: Command,
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Command:
        """Update command delivery/settlement fields."""
        ...

    async def commit_event_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        """Atomically persist projection state and conversation events."""
        ...

    async def commit_turn_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command] = (),
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        """Atomically persist aggregate, events, and command rows (no process)."""
        ...

    async def commit_runtime_lifecycle(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        process: ProcessRecord | None,
        launch_history_entry: LaunchSnapshot | None,
        events: Sequence[ConversationEvent],
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        """Atomically update aggregate, process record/tail, launch history, events.

        Retries are idempotent by process-incarnation UUID on ``process.id``.
        Sequence allocation uses the same conversation-local scheme as
        ``commit_event_batch``.
        """
        ...

    async def acquire_worker_lease(
        self,
        worker_id: str,
        *,
        lease_duration: float,
        slot: str | None = None,
    ) -> None:
        """Acquire the process worker lease (SQLite singleton or per-worker)."""
        ...

    async def renew_worker_lease(self, worker_id: str, *, lease_duration: float) -> None:
        """Heartbeat-renew the process worker lease owned by ``worker_id``."""
        ...

    async def mark_worker_draining(self, worker_id: str) -> None:
        """Mark the process worker lease as draining."""
        ...

    async def release_worker_lease(self, worker_id: str) -> None:
        """Release the process worker lease owned by ``worker_id``."""
        ...

    async def claim_expired_conversations(
        self,
        worker_id: str,
        limit: int,
        *,
        lease_duration: float,
        trigger: str = "takeover",
    ) -> Sequence[ConversationOwnership]:
        """Take over expired active conversations and start recovery attempts."""
        ...

    async def renew_owned_conversation_leases(
        self,
        worker_id: str,
        *,
        lease_duration: float,
    ) -> Sequence[LostLease]:
        """Renew conversation leases owned by ``worker_id``; return lost fences."""
        ...

    async def expire_conversation_leases(self, worker_id: str) -> int:
        """Expire every conversation lease ``worker_id`` holds; return how many.

        A process that starts under the id of one that died (same host and
        pid, as PID 1 of a restarted container is) backs none of those leases,
        so recovery must claim them rather than the heartbeat renew them.
        """
        ...

    async def release_conversation_lease(
        self,
        conversation_id: UUID,
        worker_id: str,
        fence: int,
    ) -> None:
        """Release an idle conversation lease when ownership still matches."""
        ...

    async def release_conversation_leases(
        self,
        leases: Mapping[UUID, int],
        worker_id: str,
    ) -> None:
        """Release matching conversation leases held by ``worker_id`` in one pass."""
        ...

    async def list_conversations_with_active_commands(
        self,
        conversation_ids: Collection[UUID],
    ) -> set[UUID]:
        """Subset of ``conversation_ids`` holding any claimed or in-flight command."""
        ...

    async def get_conversation_ownership(
        self, conversation_id: UUID
    ) -> ConversationOwnership | None:
        """Return the worker currently holding the conversation lease, if any."""
        ...

    async def has_live_process(self, conversation_id: UUID) -> bool:
        """True while a starting/running process incarnation is recorded."""
        ...

    async def complete_recovery_attempt(
        self,
        attempt_id: UUID,
        *,
        result: str,
        reason_code: str,
        completed_at: datetime,
    ) -> None:
        """Mark an in-progress recovery attempt terminal with fixed codes."""
        ...

    async def commit_recovery_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command],
        *,
        interrupted_turn_id: UUID | None,
        attempt_id: UUID | None,
        command_id: UUID | None,
        turn_id: UUID | None,
        trigger: str,
        observed_delivery_phase: str,
        action: str,
        result: str,
        reason_code: str,
        completed_at: datetime,
        worker_id: str,
        fence: int,
    ) -> Sequence[ConversationEvent]:
        """Atomically persist fenced recovery state, suppression, and attempt metadata."""
        ...

    async def get_open_recovery_attempt(
        self,
        conversation_id: UUID,
        worker_id: str,
        fence: int,
    ) -> RecoveryAttempt | None:
        """Return the unfinished recovery attempt for a fenced owner, if any."""
        ...

    async def update_recovery_attempt(
        self,
        attempt_id: UUID,
        *,
        command_id: UUID | None,
        turn_id: UUID | None,
        trigger: str,
        observed_delivery_phase: str,
        action: str,
        reason_code: str,
        worker_id: str,
        fence: int,
    ) -> None:
        """Persist the classifier decision while fenced ownership is current."""
        ...

    async def mark_incomplete_assistant_messages_interrupted(
        self,
        conversation_id: UUID,
        turn_id: UUID,
    ) -> None:
        """Mark incomplete assistant messages for ``turn_id`` as interrupted."""
        ...

    async def replay(
        self,
        conversation_id: UUID,
        after_sequence: int,
        event_count_limit: int,
        byte_limit: int,
    ) -> Sequence[ConversationEvent]:
        """Replay committed events after ``after_sequence`` within limits."""
        ...

    async def commit_interaction_request(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        interaction_id: UUID,
        provider_correlation: dict[str, str] | None = None,
        request_event_sequence: int,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        """Persist request transition, private correlation, and request event sequence."""
        ...

    async def commit_interaction_resolution(
        self,
        conversation_id: UUID,
        owner_id: str,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        answer: InteractionAnswer,
        *,
        automatic: bool = False,
        create_rule: ApprovalRule | None = None,
        deciding_rule: ApprovalRule | None = None,
        provider_kind: str | None = None,
        provider_request_ids: dict[str, str] | None = None,
        resolution_event_sequence: int,
        mark_policy_evaluated: bool = False,
        interaction_id: UUID | None = None,
        suppress_answer_command: bool = False,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> InteractionResolutionResult:
        """Atomic first-write-wins resolution with optional rule create and audit.

        Does not create the answer_interaction command (publication-gated release).
        When no matching rule exists for automatic evaluation, callers may pass
        empty events and ``mark_policy_evaluated=True`` to stamp evaluation only.
        """
        ...

    async def release_interaction_answer(
        self,
        conversation_id: UUID,
        owner_id: str,
        interaction_id: UUID,
        command: Command,
        *,
        expected_version: int,
        state: ConversationState,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Command:
        """Create or return the unique answer_interaction command after publication."""
        ...

    async def get_interaction_resolution_event(
        self,
        conversation_id: UUID,
        interaction_id: UUID,
    ) -> ConversationEvent:
        """Load the exact committed resolution event recorded for an answer."""
        ...

    async def get_interaction_request_event(
        self,
        conversation_id: UUID,
        interaction_id: UUID,
    ) -> ConversationEvent:
        """Load the exact committed request event recorded for an interaction."""
        ...

    async def complete_suppressed_interaction_resolution(
        self,
        interaction_id: UUID,
        published_at: datetime,
    ) -> bool:
        """Mark a published command-suppressed resolution; return whether suppressed."""
        ...

    async def mark_interaction_policy_evaluated(
        self,
        interaction_id: UUID,
        evaluated_at: datetime,
    ) -> None:
        """Stamp completed no-match policy evaluation (no resolution)."""
        ...

    async def list_unevaluated_open_interactions(self) -> Sequence[tuple[UUID, UUID]]:
        """Return (conversation_id, interaction_id) for open unevaluated requests."""
        ...

    async def is_interaction_unevaluated(
        self,
        conversation_id: UUID,
        interaction_id: UUID,
    ) -> bool:
        """True when one specific open interaction has not been policy-evaluated yet."""
        ...

    async def list_unreleased_resolutions(self) -> Sequence[tuple[UUID, UUID]]:
        """Return (conversation_id, interaction_id) for resolved but unreleased answers."""
        ...

    async def create_approval_rule(self, rule: ApprovalRule) -> ApprovalRuleProjection:
        """Persist a new live approval rule for its principal."""
        ...

    async def get_approval_rule(self, rule_id: UUID, principal_id: str) -> ApprovalRuleProjection:
        """Owner/principal-scoped rule get; cross-owner ≡ missing."""
        ...

    async def replace_approval_rule(self, rule: ApprovalRule) -> ApprovalRuleProjection:
        """Replace decision/scope/matcher for an owned live rule."""
        ...

    async def delete_approval_rule(self, rule_id: UUID, principal_id: str) -> None:
        """Hard-delete only the live rule row."""
        ...

    async def page_approval_rules(
        self,
        principal_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ApprovalRuleProjection]:
        """Keyset-page live rules (created_at DESC, id DESC)."""
        ...

    async def list_applicable_approval_rules(self, principal_id: str) -> Sequence[ApprovalRule]:
        """Load all live rules for a principal (broker evaluation)."""
        ...

    async def get_interaction_audit(
        self, audit_id: UUID, principal_id: str
    ) -> InteractionAuditProjection:
        """Owner-scoped immutable audit get."""
        ...

    async def page_interaction_audits(
        self,
        principal_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[InteractionAuditProjection]:
        """Keyset-page audits (created_at DESC, id DESC)."""
        ...

    async def read_retained_handoff(
        self,
        conversation_id: UUID,
        *,
        owner_id: str | None = None,
        ended_only: bool = False,
    ) -> HandoffDocument:
        """Read the ordered retained canonical handoff for one conversation.

        Owner-scoped (cross-owner ≡ missing) and locked to one committed version
        when ``owner_id`` is given; worker-scoped when omitted, for
        switch/rotation use from the command processor. When ``ended_only`` is
        set (as for a fork), turns still queued, running or waiting are left
        out with every row of theirs. Merges rows by ``(turn.order_index,
        item.order_index, id)``. Reasoning, plans, raw events, and full tool
        output are never read here — see ``application.handoff``.
        """
        ...

    async def read_retained_export(
        self,
        conversation_id: UUID,
        owner_id: str,
    ) -> tuple[HandoffDocument, str]:
        """Read retained handoff and effective title from one committed version."""
        ...

    async def commit_transcript_import(
        self,
        state: ConversationState,
        handoff: HandoffDocument,
        events: Sequence[ConversationEvent],
        *,
        process: ProcessRecord | None = None,
        launch_history_entry: LaunchSnapshot | None = None,
    ) -> Sequence[ConversationEvent]:
        """Atomically create an imported conversation and its retained history.

        Creates the aggregate, active binding, canonical turn/message/tool rows
        from ``handoff``, search document, launch/session state, and the
        bounded ``transcript_imported`` event. Never calls a provider.
        """
        ...

    async def prepare_harness_switch(self, conversation_id: UUID) -> SwitchPreparation:
        """Lock and read the switch aggregate and handoff in one transaction."""
        ...

    async def read_retained_handoff_mark(self, conversation_id: UUID) -> HandoffMark:
        """``handoff_mark`` of the worker-scoped retained handoff, without its rows."""
        ...

    async def commit_harness_switch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        command: Command,
        process: ProcessRecord | None = None,
        launch_history_entry: LaunchSnapshot | None = None,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        """Atomically commit a successful harness switch.

        Closes the previous binding row, inserts the new active binding from
        ``state.binding``, updates aggregate/shell/search projections,
        persists the accepted candidate process/launch record, settles
        ``command``, and inserts ``harness_switched``. The caller closes the
        replaced runtime/session only after this commit succeeds.
        """
        ...

    async def commit_harness_switch_failure(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        command: Command,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        """Atomically commit a failed harness switch against the unchanged binding.

        Settles ``command`` with its sanitized error/message and inserts only
        ``harness_switch_failed``; the current binding and runtime are never
        touched by a failed switch.
        """
        ...

    async def get_retention_policy(self, owner_id: str) -> RetentionPolicyProjection:
        """Return the owner's effective retention policy (absent => months=6)."""
        ...

    async def replace_retention_policy(
        self,
        owner_id: str,
        months: int,
        *,
        now: datetime,
    ) -> RetentionPolicyProjection:
        """Upsert the owner's retention month count."""
        ...

    async def preview_retention(
        self,
        owner_id: str,
        *,
        now: datetime,
    ) -> RetentionPreviewProjection:
        """Read-only eligible retention counts for one owner at ``now``."""
        ...

    async def preview_all_retention(
        self,
        *,
        now: datetime,
    ) -> tuple[int, int, int, int]:
        """Aggregate ``(soft_deleted, history_conversations, terminal_turns, waiting_turns)``
        across every owner in constant queries."""
        ...

    async def list_retention_owner_ids(self) -> Sequence[str]:
        """Return distinct owner IDs that have any conversation (live or deleted)."""
        ...

    async def list_prune_candidates(self, now: datetime) -> Sequence[tuple[UUID, datetime]]:
        """Return ``(conversation_id, cutoff)`` for conversations that may hold expired history.

        ``cutoff`` is the owner's retention cutoff at ``now``. Listed are live,
        non-exempt conversations with an ended turn completed at or before it,
        or a waiting turn begun at or before it; ``prune_expired_history``
        re-checks each one under its lock.
        """
        ...

    async def prune_expired_history(
        self,
        conversation_id: UUID,
        cutoff: datetime,
    ) -> PruneResult | None:
        """Delete one conversation's terminal-expired turn history in one transaction.

        Returns ``None`` when the conversation is retention-exempt, a turn or
        background activity is running, or nothing is eligible. An expired
        ``WAITING`` turn's open interactions are cancelled and settled before
        that turn is pruned. Recomputes the derived title, shell fields, and
        search document, and returns the retained handoff plus the previous
        native session identity needed for rotation.
        """
        ...

    async def commit_session_rotation(
        self,
        conversation_id: UUID,
        expected_version: int,
        *,
        native_session_id: str | None,
        session_model: str | None,
        launch_snapshot: LaunchSnapshot | None,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> None:
        """Commit successful post-prune rotation.

        Records the new native session ID, its session model and launch
        snapshot on the active binding and clears
        ``requires_session_recreation``.
        """
        ...

    async def commit_rotation_requires_recreation(
        self,
        conversation_id: UUID,
        expected_version: int,
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> None:
        """Mark the active binding as requiring recreation after failed rotation.

        History deletion already succeeded; only replacement-session creation
        failed. The next command must create a fresh session.
        """
        ...

    async def purge_soft_deleted(self, now: datetime) -> int:
        """Permanently purge soft-deleted conversations using per-owner cutoffs.

        Each owner's effective policy months determine its cutoff from ``now``.
        Matches ``deleted_at <= cutoff`` so a boundary row is purged on the run
        whose cutoff equals it; exemption does not prevent soft-delete purge.
        """
        ...

    # ------------------------------------------------------------------
    # Phase 5 facade projection surface
    # ------------------------------------------------------------------

    async def create_harness(self, harness: HarnessInstance) -> HarnessProjection:
        """Persist a new owner-scoped harness configuration."""
        ...

    async def list_harnesses(
        self,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[HarnessProjection]:
        """Keyset-page harnesses for one owner (created_at DESC, id DESC)."""
        ...

    async def get_harness(self, harness_id: UUID, owner_id: str) -> HarnessProjection:
        """Load one owner-scoped harness; cross-owner ≡ missing."""
        ...

    async def get_harness_with_probe(
        self,
        harness_id: UUID,
        owner_id: str,
    ) -> tuple[HarnessProjection, HarnessProbeProjection | None]:
        """Load one owner-scoped harness and its latest probe (if any) in one read."""
        ...

    async def harness_exists(self, harness_id: UUID, owner_id: str) -> bool:
        """True when an owned harness exists (without loading its JSON columns)."""
        ...

    async def conversation_exists(self, conversation_id: UUID, owner_id: str) -> bool:
        """True when an owned, non-deleted conversation exists (without loading state)."""
        ...

    async def delete_harness(self, harness_id: UUID, owner_id: str) -> None:
        """Delete an idle owner-scoped harness while retaining copied binding history."""
        ...

    async def save_harness_probe(
        self,
        harness_id: UUID,
        owner_id: str,
        capabilities: HarnessCapabilities,
        *,
        probed_at: datetime,
    ) -> HarnessProbeProjection:
        """Persist the last successful probe for an owned harness."""
        ...

    async def get_harness_probe(
        self,
        harness_id: UUID,
        owner_id: str,
    ) -> HarnessProbeProjection:
        """Return the last successful probe projection for an owned harness."""
        ...

    async def list_configured_harnesses_for_readiness(self) -> Sequence[HarnessProjection]:
        """All configured harnesses ordered by harness_id (no owner filter)."""
        ...

    async def has_fresh_harness_probe(
        self,
        *,
        now: datetime,
        max_age_seconds: int = 300,
    ) -> bool:
        """True when any harness has a successful probe within the freshness window."""
        ...

    async def list_conversations(
        self,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
        include_archived: bool = True,
        ids: Collection[UUID] | None = None,
    ) -> Page[ConversationShell]:
        """Keyset-page conversation shells (updated_at DESC, id DESC). Soft-deleted excluded.

        ``ids``, when given, limits the page to those conversations.
        """
        ...

    async def search_conversations(
        self,
        owner_id: str,
        query: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ConversationSearchHit]:
        """Ranked search over sanitized documents with bounded snippets."""
        ...

    async def get_conversation_snapshot(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        include_deleted: bool = False,
    ) -> ConversationSnapshot:
        """Sequence-stamped detail (20 user-anchored turns) in one transaction."""
        ...

    async def get_high_water_sequence(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        include_deleted: bool = False,
    ) -> int:
        """Committed conversation-local high-water sequence (owner-scoped)."""
        ...

    async def page_turns(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[TurnProjection]: ...

    async def get_turn(
        self,
        conversation_id: UUID,
        owner_id: str,
        turn_id: UUID,
    ) -> TurnProjection:
        """Load one owned conversation's turn by primary key."""
        ...

    async def query_turn_summaries(
        self,
        owner_id: str,
        query: TurnSummaryQuery,
    ) -> TurnSummaries:
        """Turns of the owner's non-deleted conversations among ``query``'s ids,
        newest first (``created_at DESC, turn id DESC``); other ids are ignored."""
        ...

    async def conversation_usage(
        self,
        owner_id: str,
        conversation_ids: Collection[UUID],
    ) -> tuple[ConversationUsage, ...]:
        """Turn count and summed usage of each owned, non-deleted conversation
        among the ids; other ids are ignored."""
        ...

    async def record_turn_model_calls(
        self,
        conversation_id: UUID,
        turn_id: UUID,
        report: TurnModelCallsReport,
        *,
        now: datetime,
    ) -> None:
        """Store what the turn's adapter answered for its model calls, replacing
        an earlier answer for the turn; a turn no longer stored is ignored.

        Each section is kept once per conversation. A section the conversation
        has not sent before is stored with the first call of this turn that
        sent it; one an earlier turn sent keeps that turn's call.
        """
        ...

    async def get_turn_model_calls(
        self,
        conversation_id: UUID,
        owner_id: str,
        turn_id: UUID,
    ) -> TurnModelCalls:
        """The turn's model calls (``application.model_calls.turn_model_calls``),
        each section with its length but not its text; NOT_FOUND for a
        conversation the owner cannot read or a turn not in it."""
        ...

    async def get_model_call_sections(
        self,
        conversation_id: UUID,
        owner_id: str,
        turn_id: UUID,
        index: int,
    ) -> ModelCallSections:
        """The text of every section call ``index`` of the turn sent, once
        each, in the order first sent; NOT_FOUND for a conversation the owner
        cannot read, a turn not in it, or a call not recorded."""
        ...

    async def page_messages(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[MessageProjection]: ...

    async def page_tools(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ToolProjection]: ...

    async def page_plans(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[PlanProjection]: ...

    async def page_activity(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ActivityProjection]: ...

    async def page_pending_interactions(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[InteractionProjection]:
        """Pending/draft interactions ordered created_at ASC, id ASC."""
        ...

    async def commit_facade_mutation(
        self,
        conversation_id: UUID,
        owner_id: str,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command] = (),
        interaction_answers: Sequence[InteractionAnswer] = (),
    ) -> Sequence[ConversationEvent]:
        """Atomic aggregate, projections, events, commands, and answers commit.

        Returns only the committed events for broker publication.
        """
        ...
