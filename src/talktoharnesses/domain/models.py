"""Frozen domain entity, value, and API projection models."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Annotated, Any, Generic, Literal, TypedDict, TypeVar, cast
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    field_validator,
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
from tth_types.sandbox import CommandGuardCoverage, SandboxPolicyRef, command_guard_coverage

from talktoharnesses.domain._base import FROZEN, UtcDateTime
from talktoharnesses.domain.enums import (
    ActivityStatus,
    ApprovalDecision,
    ApprovalRuleDecision,
    CommandKind,
    CommandStatus,
    ConversationStatus,
    FileOperation,
    HarnessKind,
    InteractionKind,
    InteractionStatus,
    MessageRole,
    ProcessStatus,
    ToolOutcome,
    TurnStatus,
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


# ---------------------------------------------------------------------------
# Persistent approval rules and audits
# ---------------------------------------------------------------------------


class ConversationRuleScope(BaseModel):
    model_config = FROZEN

    kind: Literal["conversation"] = "conversation"
    conversation_id: UUID


class HarnessInstanceRuleScope(BaseModel):
    model_config = FROZEN

    kind: Literal["harness_instance"] = "harness_instance"
    harness_instance_id: UUID


class ExecutableRuleScope(BaseModel):
    model_config = FROZEN

    kind: Literal["executable"] = "executable"
    resolved_executable: str = Field(min_length=1)


class SubjectRuleScope(BaseModel):
    """Every conversation created with this ``approval_subject``: a client's
    own name for whom the rule speaks, such as one of its users."""

    model_config = FROZEN

    kind: Literal["subject"] = "subject"
    subject: str = Field(min_length=1)


class UserRuleScope(BaseModel):
    model_config = FROZEN

    kind: Literal["user"] = "user"
    user_id: str = Field(min_length=1)


class PrincipalGlobalRuleScope(BaseModel):
    model_config = FROZEN

    kind: Literal["principal_global"] = "principal_global"


ApprovalRuleScope = Annotated[
    ConversationRuleScope
    | HarnessInstanceRuleScope
    | ExecutableRuleScope
    | SubjectRuleScope
    | UserRuleScope
    | PrincipalGlobalRuleScope,
    Field(discriminator="kind"),
]


class ExactArgvMatcher(BaseModel):
    model_config = FROZEN

    kind: Literal["exact_argv"] = "exact_argv"
    argv: tuple[str, ...] = Field(min_length=1)


class ExactPathMatcher(BaseModel):
    model_config = FROZEN

    kind: Literal["exact_path"] = "exact_path"
    path: str = Field(min_length=1)
    operation: FileOperation


class RecursiveDirectoryMatcher(BaseModel):
    model_config = FROZEN

    kind: Literal["recursive_directory"] = "recursive_directory"
    directory: str = Field(min_length=1)
    operation: FileOperation


class CommandPrefixMatcher(BaseModel):
    """Every command whose words start with ``prefix``. A command using shell
    control syntax (a pipe, list, substitution or redirection) never
    matches: its later commands are not the prefix's."""

    model_config = FROZEN

    kind: Literal["command_prefix"] = "command_prefix"
    prefix: tuple[str, ...] = Field(min_length=1)


class AnyActionMatcher(BaseModel):
    """Every approval request, whatever it asks for."""

    model_config = FROZEN

    kind: Literal["any"] = "any"


class BlanketNetworkMatcher(BaseModel):
    model_config = FROZEN

    kind: Literal["blanket_network"] = "blanket_network"


class McpServerMatcher(BaseModel):
    """Every tool of one MCP server, by the name harnesses give its tools:
    ``mcp__<server>__<tool>``."""

    model_config = FROZEN

    kind: Literal["mcp_server"] = "mcp_server"
    server: str = Field(min_length=1)


ApprovalMatcher = Annotated[
    ExactArgvMatcher
    | ExactPathMatcher
    | RecursiveDirectoryMatcher
    | CommandPrefixMatcher
    | AnyActionMatcher
    | BlanketNetworkMatcher
    | McpServerMatcher,
    Field(discriminator="kind"),
]


class ApprovalRuleInput(BaseModel):
    """Shared create/replace approval-rule body (no server-owned identity fields)."""

    model_config = FROZEN

    decision: ApprovalRuleDecision
    scope: ApprovalRuleScope
    matcher: ApprovalMatcher

    @field_validator("scope", mode="before")
    @classmethod
    def _scope(cls, value: object) -> ApprovalRuleScope:
        encoded = value.model_dump_json() if isinstance(value, BaseModel) else json.dumps(value)
        return cast(
            ApprovalRuleScope,
            TypeAdapter(ApprovalRuleScope).validate_json(encoded),
        )

    @field_validator("matcher", mode="before")
    @classmethod
    def _matcher(cls, value: object) -> ApprovalMatcher:
        encoded = value.model_dump_json() if isinstance(value, BaseModel) else json.dumps(value)
        return cast(
            ApprovalMatcher,
            TypeAdapter(ApprovalMatcher).validate_json(encoded),
        )


class ApprovalRule(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    principal_id: str
    decision: ApprovalRuleDecision
    scope: ApprovalRuleScope
    matcher: ApprovalMatcher
    created_at: UtcDateTime
    updated_at: UtcDateTime


class ApprovalRuleProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    principal_id: str
    decision: ApprovalRuleDecision
    scope: ApprovalRuleScope
    matcher: ApprovalMatcher
    created_at: UtcDateTime
    updated_at: UtcDateTime


class InteractionAuditProjection(BaseModel):
    """Immutable outcome snapshot for approvals and structured questions."""

    model_config = FROZEN

    id: UUID
    principal_id: str
    interaction_id: UUID
    conversation_id: UUID
    turn_id: UUID
    kind: InteractionKind
    decision: ApprovalDecision | None = None
    answers: dict[str, Any] | None = None
    automatic: bool = False
    created_at: UtcDateTime
    provider_kind: HarnessKind | None = None
    provider_request_ids: dict[str, str] = Field(default_factory=dict)
    deciding_rule_id: UUID | None = None
    rule_decision: ApprovalRuleDecision | None = None
    rule_scope: ApprovalRuleScope | None = None
    rule_matcher: ApprovalMatcher | None = None
    request_action: ApprovalAction | None = None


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


class UsageRecord(BaseModel):
    model_config = FROZEN

    turn_id: UUID | None = None
    conversation_id: UUID
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None
    cost: Decimal | None = None
    currency: str | None = None


# ---------------------------------------------------------------------------
# API projections (shared Python / HTTP / SSE contracts)
# ---------------------------------------------------------------------------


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


TURN_SUMMARY_PROMPT_CHARS = 500
MAX_TURN_QUERY_CONVERSATIONS = 1000


class TurnUsageProjection(BaseModel):
    """A turn's reported usage; ``cost`` is the decimal string as stored."""

    model_config = FROZEN

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None
    cost: str | None = None
    currency: str | None = None


class TurnSummary(BaseModel):
    """One turn across conversations, with its prompt, tool count and usage."""

    model_config = FROZEN

    id: UUID
    conversation_id: UUID
    status: TurnStatus
    created_at: UtcDateTime
    started_at: UtcDateTime | None = None
    completed_at: UtcDateTime | None = None
    terminal_reason: str | None = None
    # The turn's user message text, cut to TURN_SUMMARY_PROMPT_CHARS.
    prompt: str = ""
    tool_calls: int = 0
    usage: TurnUsageProjection | None = None
    # The conversation's current harness kind and model.
    harness_kind: HarnessKind | None = None
    model: str | None = None


class TurnSummaries(BaseModel):
    model_config = FROZEN

    items: tuple[TurnSummary, ...] = ()
    has_more: bool = False


class TurnSummaryQuery(BaseModel):
    """Filter and keyset for turns across the owner's conversations.

    Turns are ordered ``created_at DESC, id DESC``. ``before`` with
    ``before_id`` continues after that turn; ``before`` alone keeps turns
    created strictly earlier. An empty filter list matches nothing. ``text``
    matches the turn's message, ignoring case; with ``text_before`` it
    matches only the message's part before that marker's first occurrence,
    leaving out context the client appended after it.
    """

    model_config = FROZEN

    conversation_ids: tuple[UUID, ...] = Field(
        min_length=1, max_length=MAX_TURN_QUERY_CONVERSATIONS
    )
    before: UtcDateTime | None = None
    before_id: UUID | None = None
    since: UtcDateTime | None = None
    statuses: tuple[TurnStatus, ...] | None = None
    harness_kinds: tuple[HarnessKind, ...] | None = None
    models: tuple[str, ...] | None = None
    text: str | None = None
    text_before: str | None = None
    limit: int = 50

    @model_validator(mode="after")
    def _before_id_needs_before(self) -> TurnSummaryQuery:
        if self.before_id is not None and self.before is None:
            raise ValueError("before_id requires before")
        return self


class TokenTotals(BaseModel):
    """Token sums; a field is None when no counted turn reported it."""

    model_config = FROZEN

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None


class CostTotal(BaseModel):
    model_config = FROZEN

    currency: str | None = None
    # Decimal sum as a plain decimal string (no exponent).
    amount: str


class ConversationUsage(BaseModel):
    """A conversation's turn count and summed usage."""

    model_config = FROZEN

    conversation_id: UUID
    turns: int
    first_turn_at: UtcDateTime | None = None
    last_turn_at: UtcDateTime | None = None
    # Turns with a usage row; ``tokens`` sums over them.
    reported_turns: int
    tokens: TokenTotals
    # Cost per currency over usage rows with a cost, ordered by currency.
    costs: tuple[CostTotal, ...] = ()
    # Tokens of usage rows without a cost, for a caller to price.
    uncosted_tokens: TokenTotals


class MessageProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    turn_id: UUID
    role: MessageRole
    text: str = ""
    sequence: int = 0
    interrupted: bool = False
    created_at: UtcDateTime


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


class ReadinessProjection(BaseModel):
    model_config = FROZEN

    ready: bool
    reason: Literal["ready", "not_ready"]
