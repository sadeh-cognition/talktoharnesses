"""Frozen domain entity, value, and API projection models."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)
from tth_types.harness import CANONICAL_TOOL_TAIL_BYTES as CANONICAL_TOOL_TAIL_BYTES
from tth_types.harness import MAX_TOOL_NAME_CHARS as MAX_TOOL_NAME_CHARS
from tth_types.harness import ApprovalAction as ApprovalAction
from tth_types.harness import ApprovalRequestPayload as ApprovalRequestPayload
from tth_types.harness import CanonicalQuestion as CanonicalQuestion
from tth_types.harness import CanonicalQuestionOption as CanonicalQuestionOption
from tth_types.harness import CanonicalToolResult as CanonicalToolResult
from tth_types.harness import CommandApprovalAction as CommandApprovalAction
from tth_types.harness import FileApprovalAction as FileApprovalAction
from tth_types.harness import HarnessCapabilities as HarnessCapabilities
from tth_types.harness import HarnessConfiguration as HarnessConfiguration
from tth_types.harness import HarnessEffortInfo as HarnessEffortInfo
from tth_types.harness import HarnessMcpHeader as HarnessMcpHeader
from tth_types.harness import HarnessMcpServer as HarnessMcpServer
from tth_types.harness import HarnessModeInfo as HarnessModeInfo
from tth_types.harness import HarnessModelInfo as HarnessModelInfo
from tth_types.harness import HarnessProviderInfo as HarnessProviderInfo
from tth_types.harness import HarnessServiceTierInfo as HarnessServiceTierInfo
from tth_types.harness import InteractionAnswer as InteractionAnswer
from tth_types.harness import InteractionRequestPayload as InteractionRequestPayload
from tth_types.harness import LaunchSnapshot as LaunchSnapshot
from tth_types.harness import NetworkApprovalAction as NetworkApprovalAction
from tth_types.harness import PlanItem as PlanItem
from tth_types.harness import StructuredQuestionPayload as StructuredQuestionPayload
from tth_types.harness import VersionAdvisory as VersionAdvisory
from tth_types.harness import limit_tool_name as limit_tool_name
from tth_types.harness import limit_tool_output_tail as limit_tool_output_tail
from tth_types.usage import SessionUsageTotals as SessionUsageTotals

from talktoharnesses.domain._base import FROZEN, UtcDateTime
from talktoharnesses.domain.approval_rules import (
    AnyActionMatcher as AnyActionMatcher,
)
from talktoharnesses.domain.approval_rules import (
    ApprovalMatcher as ApprovalMatcher,
)
from talktoharnesses.domain.approval_rules import (
    ApprovalRule as ApprovalRule,
)
from talktoharnesses.domain.approval_rules import (
    ApprovalRuleInput as ApprovalRuleInput,
)
from talktoharnesses.domain.approval_rules import (
    ApprovalRuleProjection as ApprovalRuleProjection,
)
from talktoharnesses.domain.approval_rules import (
    ApprovalRuleScope as ApprovalRuleScope,
)
from talktoharnesses.domain.approval_rules import (
    BlanketNetworkMatcher as BlanketNetworkMatcher,
)
from talktoharnesses.domain.approval_rules import (
    CommandPrefixMatcher as CommandPrefixMatcher,
)
from talktoharnesses.domain.approval_rules import (
    ConversationRuleScope as ConversationRuleScope,
)
from talktoharnesses.domain.approval_rules import (
    ExactArgvMatcher as ExactArgvMatcher,
)
from talktoharnesses.domain.approval_rules import (
    ExactPathMatcher as ExactPathMatcher,
)
from talktoharnesses.domain.approval_rules import (
    ExecutableRuleScope as ExecutableRuleScope,
)
from talktoharnesses.domain.approval_rules import (
    HarnessInstanceRuleScope as HarnessInstanceRuleScope,
)
from talktoharnesses.domain.approval_rules import (
    InteractionAuditProjection as InteractionAuditProjection,
)
from talktoharnesses.domain.approval_rules import (
    InteractionResolutionInput as InteractionResolutionInput,
)
from talktoharnesses.domain.approval_rules import (
    McpServerMatcher as McpServerMatcher,
)
from talktoharnesses.domain.approval_rules import (
    PrincipalGlobalRuleScope as PrincipalGlobalRuleScope,
)
from talktoharnesses.domain.approval_rules import (
    RecursiveDirectoryMatcher as RecursiveDirectoryMatcher,
)
from talktoharnesses.domain.approval_rules import (
    SubjectRuleScope as SubjectRuleScope,
)
from talktoharnesses.domain.approval_rules import (
    UserRuleScope as UserRuleScope,
)
from talktoharnesses.domain.enums import (
    TERMINAL_COMMAND_STATUSES,
    ActivityStatus,
    CommandKind,
    CommandStatus,
    ConversationStatus,
    FileOperation,
    HarnessKind,
    InteractionKind,
    InteractionStatus,
    MessageRole,
    ProcessStatus,
    TurnStatus,
)
from talktoharnesses.domain.projections import (
    ActivityProjection as ActivityProjection,
)
from talktoharnesses.domain.projections import (
    BindingProjection as BindingProjection,
)
from talktoharnesses.domain.projections import (
    CommandProjection as CommandProjection,
)
from talktoharnesses.domain.projections import (
    ConversationDetail as ConversationDetail,
)
from talktoharnesses.domain.projections import (
    ConversationSearchHit as ConversationSearchHit,
)
from talktoharnesses.domain.projections import (
    ConversationShell as ConversationShell,
)
from talktoharnesses.domain.projections import (
    ConversationSnapshot as ConversationSnapshot,
)
from talktoharnesses.domain.projections import (
    ErrorProjection as ErrorProjection,
)
from talktoharnesses.domain.projections import (
    HarnessProbeProjection as HarnessProbeProjection,
)
from talktoharnesses.domain.projections import (
    HarnessProjection as HarnessProjection,
)
from talktoharnesses.domain.projections import (
    InteractionProjection as InteractionProjection,
)
from talktoharnesses.domain.projections import (
    InteractionResolutionResult as InteractionResolutionResult,
)
from talktoharnesses.domain.projections import (
    MessageProjection as MessageProjection,
)
from talktoharnesses.domain.projections import (
    Page as Page,
)
from talktoharnesses.domain.projections import (
    PlanProjection as PlanProjection,
)
from talktoharnesses.domain.projections import (
    ReadinessProjection as ReadinessProjection,
)
from talktoharnesses.domain.projections import (
    RetentionPolicyProjection as RetentionPolicyProjection,
)
from talktoharnesses.domain.projections import (
    RetentionPreviewProjection as RetentionPreviewProjection,
)
from talktoharnesses.domain.projections import (
    SearchSnippet as SearchSnippet,
)
from talktoharnesses.domain.projections import (
    SubmitTurnResult as SubmitTurnResult,
)
from talktoharnesses.domain.projections import (
    SyncProjection as SyncProjection,
)
from talktoharnesses.domain.projections import (
    TokenProjection as TokenProjection,
)
from talktoharnesses.domain.projections import (
    ToolProjection as ToolProjection,
)
from talktoharnesses.domain.projections import (
    TurnProjection as TurnProjection,
)

# ---------------------------------------------------------------------------
# Harness instances
# ---------------------------------------------------------------------------


class HarnessInstance(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    owner_id: str
    name: str
    kind: HarnessKind
    configuration: HarnessConfiguration
    created_at: UtcDateTime


# ---------------------------------------------------------------------------
# Conversations and bindings
# ---------------------------------------------------------------------------


class Conversation(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    owner_id: str
    status: ConversationStatus = ConversationStatus.IDLE
    title_manual: str | None = None
    title_native: str | None = None
    title_derived: str | None = None
    pinned_at: UtcDateTime | None = None
    archived_at: UtcDateTime | None = None
    snoozed_until: UtcDateTime | None = None
    deleted_at: UtcDateTime | None = None
    retention_exempt: bool = False
    # Whose standing approval rules apply here (``SubjectRuleScope``), as the
    # client names them; set once, when the conversation is created.
    approval_subject: str | None = None
    version: int = 0
    next_event_sequence: int = 1
    active_turn_id: UUID | None = None
    current_binding_id: UUID | None = None
    created_at: UtcDateTime
    updated_at: UtcDateTime

    @property
    def display_title(self) -> str:
        if self.title_native:
            return self.title_native
        if self.title_manual:
            return self.title_manual
        if self.title_derived:
            return self.title_derived
        return "Untitled conversation"


class ConversationHarnessBinding(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    conversation_id: UUID
    kind: HarnessKind
    configuration: HarnessConfiguration
    # Immutable source harness for harness_instance rule scope. None on legacy
    # bindings that cannot match harness-instance rules.
    harness_instance_id: UUID | None = None
    native_session_id: str | None = None
    # The model the native session runs on when a turn names none, as its
    # adapter reported it on the last start or resume (``HarnessSession.
    # session_model``); passed back on resume so a per-turn override the
    # previous runtime left in place is undone. None where the adapter does not
    # track it, and on bindings recorded before it was kept.
    session_model: str | None = None
    # Cumulative per-turn usage and cost committed on this native session so
    # far, passed back on resume so providers whose native result frames report
    # session-cumulative totals emit per-turn deltas.
    session_usage: SessionUsageTotals | None = None
    launch_snapshot: LaunchSnapshot | None = None
    requires_session_recreation: bool = False
    is_active: bool = True
    created_at: UtcDateTime
    closed_at: UtcDateTime | None = None


# ---------------------------------------------------------------------------
# Turns, messages, content
# ---------------------------------------------------------------------------


class Turn(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    conversation_id: UUID
    status: TurnStatus
    user_message_id: UUID | None = None
    command_id: UUID | None = None
    terminal_reason: str | None = None
    created_at: UtcDateTime
    started_at: UtcDateTime | None = None
    completed_at: UtcDateTime | None = None


class Message(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    turn_id: UUID
    role: MessageRole
    text: str = ""
    sequence: int = 0
    interrupted: bool = False
    completed: bool = False
    created_at: UtcDateTime


class MessageChunk(BaseModel):
    model_config = FROZEN

    message_id: UUID
    sequence: int
    text: str


class ReasoningBlock(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    turn_id: UUID
    text: str = ""
    completed: bool = False


class Plan(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    turn_id: UUID
    items: tuple[PlanItem, ...] = ()


class ToolOutputChunk(BaseModel):
    model_config = FROZEN

    tool_id: UUID
    sequence: int
    text: str


class FileChange(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    turn_id: UUID
    path: str
    operation: FileOperation
    patch: str | None = None
    summary: str | None = None


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


class SubmitTurnPayload(BaseModel):
    model_config = FROZEN

    kind: Literal["submit_turn"] = "submit_turn"
    prompt: str
    model: str | None = None


class SteerPayload(BaseModel):
    model_config = FROZEN

    kind: Literal["steer"] = "steer"
    prompt: str


class EditQueuedPayload(BaseModel):
    model_config = FROZEN

    kind: Literal["edit_queued"] = "edit_queued"
    prompt: str


class CancelQueuedPayload(BaseModel):
    model_config = FROZEN

    kind: Literal["cancel_queued"] = "cancel_queued"


class InterruptPayload(BaseModel):
    model_config = FROZEN

    kind: Literal["interrupt"] = "interrupt"


class AnswerInteractionPayload(BaseModel):
    model_config = FROZEN

    kind: Literal["answer_interaction"] = "answer_interaction"
    interaction_id: UUID


class SwitchHarnessPayload(BaseModel):
    model_config = FROZEN

    kind: Literal["switch_harness"] = "switch_harness"
    configuration: HarnessConfiguration
    # Resolved target harness instance ID, when the switch targets an owned
    # HarnessRecord rather than an ad hoc configuration.
    harness_instance_id: UUID | None = None
    # Whether the owner asked for the binding's sandbox policy refresh rather
    # than a harness; an Idempotency-Key replay must match the request kind.
    sandbox_policy_refresh: bool = False

    @model_serializer(mode="wrap")
    def _omit_plain_switch_flag(self, handler: SerializerFunctionWrapHandler) -> Any:
        # The model forbids extra fields, so a build that predates the refresh
        # flag cannot load a row that carries it. Only a refresh writes it,
        # which keeps plain switch rows readable across a rollback.
        data = handler(self)
        if not self.sandbox_policy_refresh and isinstance(data, dict):
            data.pop("sandbox_policy_refresh", None)
        return data


CommandPayload = Annotated[
    SubmitTurnPayload
    | SteerPayload
    | EditQueuedPayload
    | CancelQueuedPayload
    | InterruptPayload
    | AnswerInteractionPayload
    | SwitchHarnessPayload,
    Field(discriminator="kind"),
]


class Command(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    conversation_id: UUID
    kind: CommandKind
    status: CommandStatus = CommandStatus.ACCEPTED
    idempotency_key: str
    target_turn_id: UUID | None = None
    coalesced_into_command_id: UUID | None = None
    worker_id: str | None = None
    lease_expires_at: UtcDateTime | None = None
    attempts: int = 0
    delivery_started_at: UtcDateTime | None = None
    delivered_at: UtcDateTime | None = None
    settled_at: UtcDateTime | None = None
    native_session_id: str | None = None
    recovery_attempt_id: UUID | None = None
    payload: CommandPayload
    created_at: UtcDateTime

    @model_validator(mode="after")
    def _kind_matches_payload(self) -> Command:
        if self.kind.value != self.payload.kind:
            msg = f"command kind {self.kind.value!r} does not match payload {self.payload.kind!r}"
            raise ValueError(msg)
        return self

    def is_ambiguous_delivery(self) -> bool:
        """True when native delivery may have started without a settled outcome."""
        return self.status is CommandStatus.DELIVERY_STARTED or (
            self.status is CommandStatus.CLAIMED and self.delivery_started_at is not None
        )

    def is_terminal(self) -> bool:
        return self.status in TERMINAL_COMMAND_STATUSES

    def start_delivery(self, now: datetime, *, target_turn_id: UUID | None = None) -> Command:
        update: dict[str, Any] = {
            "status": CommandStatus.DELIVERY_STARTED,
            "delivery_started_at": now,
        }
        if target_turn_id is not None:
            update["target_turn_id"] = target_turn_id
        return self.model_copy(update=update)

    def mark_delivered(self, now: datetime) -> Command:
        return self.model_copy(
            update={
                "status": CommandStatus.DELIVERED,
                "delivered_at": now,
            }
        )

    def settle(self, now: datetime, *, clear_lease: bool = True) -> Command:
        update: dict[str, Any] = {
            "status": CommandStatus.SETTLED,
            "settled_at": now,
        }
        if clear_lease:
            update["worker_id"] = None
            update["lease_expires_at"] = None
        return self.model_copy(update=update)

    def release_to_accepted(self) -> Command:
        return self.model_copy(
            update={
                "status": CommandStatus.ACCEPTED,
                "worker_id": None,
                "lease_expires_at": None,
                "delivery_started_at": None,
            }
        )

    def coalesce_into(self, target_command_id: UUID, *, target_turn_id: UUID) -> Command:
        return self.model_copy(
            update={
                "status": CommandStatus.COALESCED,
                "coalesced_into_command_id": target_command_id,
                "target_turn_id": target_turn_id,
            }
        )

    def mark_outcome_unknown(self, *, recovery_attempt_id: UUID | None = None) -> Command:
        return self.model_copy(
            update={
                "status": CommandStatus.OUTCOME_UNKNOWN,
                "recovery_attempt_id": recovery_attempt_id,
                "worker_id": None,
                "lease_expires_at": None,
            }
        )


# ---------------------------------------------------------------------------
# Interactions and activities
# ---------------------------------------------------------------------------


class PendingInteraction(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    conversation_id: UUID
    turn_id: UUID
    kind: InteractionKind
    status: InteractionStatus = InteractionStatus.PENDING
    request: InteractionRequestPayload
    draft: dict[str, Any] | None = None
    created_at: UtcDateTime

    @model_validator(mode="after")
    def _kind_matches_request(self) -> PendingInteraction:
        if self.kind.value != self.request.kind:
            msg = (
                f"interaction kind {self.kind.value!r} does not match "
                f"request kind {self.request.kind!r}"
            )
            raise ValueError(msg)
        return self


class BackgroundActivity(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    conversation_id: UUID
    parent_turn_id: UUID
    parent_activity_id: UUID | None = None
    status: ActivityStatus = ActivityStatus.RUNNING
    title: str | None = None
    summary: str | None = None
    created_at: UtcDateTime
    completed_at: UtcDateTime | None = None


# ---------------------------------------------------------------------------
# Process and usage
# ---------------------------------------------------------------------------


class ProcessRecord(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    conversation_id: UUID
    binding_id: UUID | None = None
    status: ProcessStatus
    pid: int | None = None
    started_at: UtcDateTime | None = None
    exited_at: UtcDateTime | None = None
    orphaned_at: UtcDateTime | None = None
    exit_code: int | None = None
    redacted_stderr_tail: str = ""


class SplitStreamCursor(BaseModel):
    """Where a remote runtime's split event stream was last committed.

    Saved with each event batch, so a restarted proxy can reattach to a split
    session that outlived it and replay only the frames it never committed.
    """

    model_config = FROZEN

    binding_id: UUID
    session_id: UUID
    frame_id: int = 0


class TokenCounts(BaseModel):
    """Token counts; a field is None when nothing reported it."""

    model_config = FROZEN

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None


class TurnUsageProjection(TokenCounts):
    """A turn's reported usage; ``cost`` is None when unset or not a finite
    decimal."""

    cost: Decimal | None = None
    currency: str | None = None


class UsageRecord(TurnUsageProjection):
    model_config = FROZEN

    turn_id: UUID | None = None
    conversation_id: UUID


ConversationDetail.model_rebuild(
    _types_namespace={
        "Conversation": Conversation,
        "ConversationHarnessBinding": ConversationHarnessBinding,
    }
)
ConversationSnapshot.model_rebuild(_types_namespace={"ConversationDetail": ConversationDetail})
