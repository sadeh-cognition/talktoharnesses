"""API projection models shared by Python facade, HTTP JSON, and SSE contracts."""

from __future__ import annotations

from typing import Any, Generic, Literal, TypedDict, TypeVar
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
    InteractionRequestPayload,
    PlanItem,
    VersionAdvisory,
)
from tth_types.sandbox import CommandGuardCoverage, SandboxPolicyRef, command_guard_coverage

from talktoharnesses.domain._base import FROZEN, UtcDateTime
from talktoharnesses.domain.approval_rules import InteractionAuditProjection
from talktoharnesses.domain.entities import Command, Conversation, ConversationHarnessBinding
from talktoharnesses.domain.enums import (
    ActivityStatus,
    CommandKind,
    CommandStatus,
    ConversationStatus,
    HarnessKind,
    InteractionKind,
    InteractionStatus,
    MessageRole,
    ToolOutcome,
    TurnStatus,
)

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    """Keyset page shared by facade reads, HTTP JSON, and list endpoints."""

    model_config = FROZEN

    items: tuple[T, ...] = ()
    next_cursor: str | None = None


class ConversationShell(BaseModel):
    model_config = FROZEN

    id: UUID
    title: str
    status: ConversationStatus
    harness_kind: HarnessKind | None = None
    model: str | None = None
    mode: str | None = None
    has_pending_interactions: bool = False
    pinned_at: UtcDateTime | None = None
    archived_at: UtcDateTime | None = None
    snoozed_until: UtcDateTime | None = None
    updated_at: UtcDateTime
    latest_activity_at: UtcDateTime | None = None


class SearchSnippet(BaseModel):
    model_config = FROZEN

    text: str
    matched_terms: tuple[str, ...] = ()


class ConversationSearchHit(BaseModel):
    model_config = FROZEN

    conversation: ConversationShell
    snippet: SearchSnippet | None = None


class RetentionPolicyProjection(BaseModel):
    model_config = FROZEN

    months: int = Field(ge=1, le=120)
    updated_at: UtcDateTime | None = None


class RetentionPreviewProjection(BaseModel):
    model_config = FROZEN

    cutoff: UtcDateTime
    soft_deleted_conversations: int
    history_conversations: int
    terminal_turns: int
    waiting_turns: int


class HarnessProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    owner_id: str
    name: str
    kind: HarnessKind
    configuration: HarnessConfiguration
    created_at: UtcDateTime


class HarnessProbeProjection(BaseModel):
    model_config = FROZEN

    harness_id: UUID
    capabilities: HarnessCapabilities
    probed_at: UtcDateTime
    version_advisory: VersionAdvisory | None = None


class TurnProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    conversation_id: UUID | None = None
    status: TurnStatus
    user_message_id: UUID | None = None
    command_id: UUID | None = None
    created_at: UtcDateTime
    started_at: UtcDateTime | None = None
    completed_at: UtcDateTime | None = None
    terminal_reason: str | None = None
    # True for turns materialized from an import or fork's copied history,
    # rather than turns this conversation ran itself.
    copied: bool = False


class MessageProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    turn_id: UUID
    role: MessageRole
    text: str = ""
    sequence: int = 0
    interrupted: bool = False
    created_at: UtcDateTime
    # Conversation-wide canonical order shared by messages and tools
    # (``ToolProjection.order_index``). An imported or forked conversation's
    # copied rows share one ``created_at``, so this preserves their order.
    order_index: int = 0


class ToolProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    turn_id: UUID
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    outcome: ToolOutcome = ToolOutcome.UNKNOWN
    exit_status: int | None = None
    paths: tuple[str, ...] = ()
    output_tail: str = ""
    # Conversation-wide canonical order shared with messages (``MessageProjection.order_index``).
    order_index: int = 0


class PlanProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    turn_id: UUID
    items: tuple[PlanItem, ...] = ()


class ActivityProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    conversation_id: UUID
    parent_turn_id: UUID
    parent_activity_id: UUID | None = None
    status: ActivityStatus = ActivityStatus.RUNNING
    title: str | None = None
    summary: str | None = None
    created_at: UtcDateTime
    completed_at: UtcDateTime | None = None


class CommandProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    kind: CommandKind
    status: CommandStatus
    target_turn_id: UUID | None = None
    idempotency_key: str
    created_at: UtcDateTime

    @classmethod
    def from_command(cls, command: Command) -> CommandProjection:
        return cls(
            id=command.id,
            kind=command.kind,
            status=command.status,
            target_turn_id=command.target_turn_id,
            idempotency_key=command.idempotency_key,
            created_at=command.created_at,
        )


class InteractionResolutionResult(BaseModel):
    """First-write-wins resolution outcome returned to facade/broker callers."""

    model_config = FROZEN

    answer: InteractionAnswer
    command: CommandProjection | None = None
    was_first_write: bool
    audit: InteractionAuditProjection | None = None


class InteractionProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    kind: InteractionKind
    status: InteractionStatus
    turn_id: UUID
    request: InteractionRequestPayload
    draft: dict[str, Any] | None = None
    created_at: UtcDateTime


class BindingProjection(TypedDict, total=False):
    """The binding fields of a ``ConversationDetail``, spread into its constructor."""

    harness_kind: HarnessKind | None
    harness_id: UUID | None
    model: str | None
    mode: str | None
    effort: str | None
    service_tier: str | None
    yolo: bool | None
    sandbox_policy: SandboxPolicyRef | None
    command_guard: CommandGuardCoverage


class ConversationDetail(BaseModel):
    model_config = FROZEN

    conversation: Conversation
    harness_kind: HarnessKind | None = None
    # The harness the conversation was opened on. None when there is no binding,
    # and on legacy bindings that never recorded one. The harness record itself
    # may since have been deleted; the binding keeps the conversation runnable.
    harness_id: UUID | None = None
    model: str | None = None
    mode: str | None = None
    effort: str | None = None
    service_tier: str | None = None
    # The binding's approval policy, so a client resuming a conversation runs the
    # turn under the policy the conversation was created with rather than one it
    # has to supply itself.
    yolo: bool | None = None
    sandbox_policy: SandboxPolicyRef | None = None
    command_guard: CommandGuardCoverage = "unavailable"
    turns: tuple[TurnProjection, ...] = ()
    messages: tuple[MessageProjection, ...] = ()
    tools: tuple[ToolProjection, ...] = ()
    plans: tuple[PlanProjection, ...] = ()
    activity: tuple[ActivityProjection, ...] = ()
    pending_interactions: tuple[InteractionProjection, ...] = ()
    active_command: CommandProjection | None = None
    # Fork boundary metadata recorded when this conversation was forked:
    # the requested ``through_turn_id`` (None for a whole-chat fork) and the
    # source ``turn_id`` of the last surviving copied entry (None if empty).
    fork_through_turn_id: UUID | None = None
    fork_last_copied_turn_id: UUID | None = None

    @staticmethod
    def binding_projection(
        binding: ConversationHarnessBinding | None,
    ) -> BindingProjection:
        """The binding's fields as the detail publishes them.

        Every persistence builds this detail, and each one projecting the same
        binding field by field is how the projections drift apart.
        """
        if binding is None:
            return {}
        return {
            "harness_kind": binding.kind,
            "harness_id": binding.harness_instance_id,
            "model": binding.configuration.model,
            "mode": binding.configuration.mode,
            "effort": binding.configuration.effort,
            "service_tier": binding.configuration.service_tier,
            "yolo": binding.configuration.yolo,
            "sandbox_policy": binding.configuration.sandbox_policy,
            "command_guard": command_guard_coverage(
                binding.kind,
                yolo=binding.configuration.yolo,
                policy=binding.configuration.sandbox_policy,
            ),
        }


class ConversationSnapshot(BaseModel):
    model_config = FROZEN

    sequence: int = Field(ge=0)
    detail: ConversationDetail


class SyncProjection(BaseModel):
    model_config = FROZEN

    sequence: int = Field(ge=0)


class SubmitTurnResult(BaseModel):
    model_config = FROZEN

    command: CommandProjection
    turn: TurnProjection


class TokenProjection(BaseModel):
    """Bearer token response. Never includes raw jti."""

    model_config = FROZEN

    token: str
    expires_at: UtcDateTime


class ErrorProjection(BaseModel):
    model_config = FROZEN

    code: str
    message: str


class HealthProjection(BaseModel):
    """That the process is up. ``started_at`` says since when; a server from
    before the field does not say."""

    model_config = FROZEN

    status: Literal["ok"]
    started_at: AwareDatetime | None = None


class ReadinessProjection(BaseModel):
    model_config = FROZEN

    ready: bool
    reason: Literal["ready", "not_ready"]
