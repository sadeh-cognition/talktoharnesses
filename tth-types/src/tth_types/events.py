"""Canonical conversation event envelope and typed payloads."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, TypeAdapter, model_validator

from tth_types.base import FROZEN, UtcDateTime
from tth_types.enums import (
    ActivityStatus,
    ApprovalDecision,
    FileOperation,
    HarnessKind,
    InteractionKind,
    ToolOutcome,
    TurnStatus,
)
from tth_types.harness import (
    HarnessConfiguration,
    InteractionRequestPayload,
    PlanItem,
    ToolName,
)

# ---------------------------------------------------------------------------
# Session / process / harness
# ---------------------------------------------------------------------------


class SessionStartedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["session_started"] = "session_started"
    binding_id: UUID
    native_session_id: str | None = None
    harness_kind: HarnessKind
    model: str | None = None
    mode: str | None = None
    effort: str | None = None


class SessionResumedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["session_resumed"] = "session_resumed"
    binding_id: UUID
    native_session_id: str | None = None
    harness_kind: HarnessKind


class SessionReapedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["session_reaped"] = "session_reaped"
    binding_id: UUID
    reason: str | None = None


class SessionRotatedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["session_rotated"] = "session_rotated"
    binding_id: UUID
    reason: str | None = None


class SessionClosedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["session_closed"] = "session_closed"
    binding_id: UUID
    reason: str | None = None


class SessionFailedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["session_failed"] = "session_failed"
    binding_id: UUID | None = None
    error_code: str
    message: str


class WorkspaceSetupStartedPayload(BaseModel):
    """The sandbox began running the working directory's ``.tth/setup.sh``."""

    model_config = FROZEN

    type: Literal["workspace_setup_started"] = "workspace_setup_started"
    binding_id: UUID
    working_directory: str
    setup_file: str
    stamp: str


class WorkspaceSetupCompletedPayload(BaseModel):
    """Outcome of a ``.tth/setup.sh`` run; ``output_tail`` is redacted and bounded."""

    model_config = FROZEN

    type: Literal["workspace_setup_completed"] = "workspace_setup_completed"
    binding_id: UUID
    working_directory: str
    status: Literal["succeeded", "failed", "timed_out"]
    exit_code: int | None = None
    duration_ms: int | None = None
    output_tail: str = ""


class ProcessStderrTruncatedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["process_stderr_truncated"] = "process_stderr_truncated"
    process_id: UUID
    retained_bytes: int


class ProcessHealthPayload(BaseModel):
    model_config = FROZEN

    type: Literal["process_health"] = "process_health"
    process_id: UUID
    healthy: bool
    detail: str | None = None


class ProcessExitedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["process_exited"] = "process_exited"
    process_id: UUID
    exit_code: int | None = None


class ProcessForcedTerminationPayload(BaseModel):
    model_config = FROZEN

    type: Literal["process_forced_termination"] = "process_forced_termination"
    process_id: UUID
    reason: str | None = None


class HarnessSwitchedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["harness_switched"] = "harness_switched"
    previous_binding_id: UUID
    new_binding_id: UUID
    configuration: HarnessConfiguration


class HarnessSwitchFailedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["harness_switch_failed"] = "harness_switch_failed"
    binding_id: UUID
    message: str
    error_code: str | None = None


# ---------------------------------------------------------------------------
# Turn lifecycle
# ---------------------------------------------------------------------------


class TurnQueuedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["turn_queued"] = "turn_queued"
    turn_id: UUID
    command_id: UUID
    prompt: str
    coalesced: bool = False


class TurnStartedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["turn_started"] = "turn_started"
    turn_id: UUID
    command_id: UUID | None = None


class TurnSteeringPayload(BaseModel):
    model_config = FROZEN

    type: Literal["turn_steering"] = "turn_steering"
    turn_id: UUID
    command_id: UUID
    prompt: str


class TurnWaitingPayload(BaseModel):
    model_config = FROZEN

    type: Literal["turn_waiting"] = "turn_waiting"
    turn_id: UUID
    interaction_id: UUID | None = None


class TurnCompletedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["turn_completed"] = "turn_completed"
    turn_id: UUID
    terminal_reason: str | None = None
    has_assistant_message: bool = False


class TurnInterruptedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["turn_interrupted"] = "turn_interrupted"
    turn_id: UUID
    reason: str | None = None


class TurnCancelledPayload(BaseModel):
    model_config = FROZEN

    type: Literal["turn_cancelled"] = "turn_cancelled"
    turn_id: UUID


class TurnFailedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["turn_failed"] = "turn_failed"
    turn_id: UUID
    error_code: str
    message: str


class TurnOutcomeUnknownPayload(BaseModel):
    model_config = FROZEN

    type: Literal["turn_outcome_unknown"] = "turn_outcome_unknown"
    turn_id: UUID
    command_id: UUID | None = None
    delivery_phase: str | None = None
    message: str | None = None


# ---------------------------------------------------------------------------
# Messages / reasoning / plans
# ---------------------------------------------------------------------------


class AssistantMessageStartedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["assistant_message_started"] = "assistant_message_started"
    turn_id: UUID
    message_id: UUID


class AssistantMessageDeltaPayload(BaseModel):
    model_config = FROZEN

    type: Literal["assistant_message_delta"] = "assistant_message_delta"
    turn_id: UUID
    message_id: UUID
    sequence: int
    text: str


class AssistantMessageCompletedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["assistant_message_completed"] = "assistant_message_completed"
    turn_id: UUID
    message_id: UUID
    text: str
    # The model the provider says wrote the message, when it reports one.
    model: str | None = None


class ReasoningStartedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["reasoning_started"] = "reasoning_started"
    turn_id: UUID
    reasoning_id: UUID


class ReasoningDeltaPayload(BaseModel):
    model_config = FROZEN

    type: Literal["reasoning_delta"] = "reasoning_delta"
    turn_id: UUID
    reasoning_id: UUID
    text: str


class ReasoningCompletedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["reasoning_completed"] = "reasoning_completed"
    turn_id: UUID
    reasoning_id: UUID
    text: str


class PlanCreatedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["plan_created"] = "plan_created"
    turn_id: UUID
    plan_id: UUID
    items: tuple[PlanItem, ...] = ()


class PlanUpdatedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["plan_updated"] = "plan_updated"
    turn_id: UUID
    plan_id: UUID
    items: tuple[PlanItem, ...] = ()


# ---------------------------------------------------------------------------
# Tools / in-turn commands / files
# ---------------------------------------------------------------------------


class ToolRequestedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["tool_requested"] = "tool_requested"
    turn_id: UUID
    tool_id: UUID
    tool_name: ToolName
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolStartedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["tool_started"] = "tool_started"
    turn_id: UUID
    tool_id: UUID
    tool_name: ToolName


class ToolOutputDeltaPayload(BaseModel):
    model_config = FROZEN

    type: Literal["tool_output_delta"] = "tool_output_delta"
    turn_id: UUID
    tool_id: UUID
    sequence: int
    text: str


class ToolCompletedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["tool_completed"] = "tool_completed"
    turn_id: UUID
    tool_id: UUID
    tool_name: ToolName
    outcome: ToolOutcome
    exit_status: int | None = None
    output_tail: str = ""


class ToolFailedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["tool_failed"] = "tool_failed"
    turn_id: UUID
    tool_id: UUID
    tool_name: ToolName
    message: str


class CommandRequestedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["command_requested"] = "command_requested"
    turn_id: UUID
    command_id: UUID
    argv: tuple[str, ...]


class CommandOutputPayload(BaseModel):
    model_config = FROZEN

    type: Literal["command_output"] = "command_output"
    turn_id: UUID
    command_id: UUID
    stream: Literal["stdout", "stderr"] = "stdout"
    text: str


class CommandExitedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["command_exited"] = "command_exited"
    turn_id: UUID
    command_id: UUID
    exit_status: int


class FileChangeProposedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["file_change_proposed"] = "file_change_proposed"
    turn_id: UUID
    file_change_id: UUID
    path: str
    operation: FileOperation
    patch: str | None = None


class FileChangeAppliedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["file_change_applied"] = "file_change_applied"
    turn_id: UUID
    file_change_id: UUID
    path: str
    operation: FileOperation


# ---------------------------------------------------------------------------
# Interactions / activity / usage / provider
# ---------------------------------------------------------------------------


class ConversationTitleUpdatedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["conversation_title_updated"] = "conversation_title_updated"
    title_native: str


class ConversationRenamedPayload(BaseModel):
    """Manual title set or cleared by a person or client."""

    model_config = FROZEN

    type: Literal["conversation_renamed"] = "conversation_renamed"
    title_manual: str | None = None


class ConversationMetadataChangedPayload(BaseModel):
    """Complete current metadata values for archive/pin/snooze/delete clients."""

    model_config = FROZEN

    type: Literal["conversation_metadata_changed"] = "conversation_metadata_changed"
    archived_at: UtcDateTime | None = None
    pinned_at: UtcDateTime | None = None
    snoozed_until: UtcDateTime | None = None
    deleted_at: UtcDateTime | None = None


class RetentionExemptionChangedPayload(BaseModel):
    """Conversation-visible retention exemption flag after a committed mutation."""

    model_config = FROZEN

    type: Literal["retention_exemption_changed"] = "retention_exemption_changed"
    retention_exempt: bool


class TranscriptImportedPayload(BaseModel):
    """Bounded notification that imported or forked history was committed."""

    model_config = FROZEN

    type: Literal["transcript_imported"] = "transcript_imported"
    turn_count: int
    message_count: int
    tool_count: int


class InteractionRequestedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["interaction_requested"] = "interaction_requested"
    turn_id: UUID
    interaction_id: UUID
    kind: InteractionKind
    request: InteractionRequestPayload


class InteractionDraftUpdatedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["interaction_draft_updated"] = "interaction_draft_updated"
    interaction_id: UUID
    draft: dict[str, Any] = Field(default_factory=dict)


class InteractionResolvedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["interaction_resolved"] = "interaction_resolved"
    interaction_id: UUID
    turn_id: UUID
    decision: ApprovalDecision | None = None
    answers: dict[str, Any] | None = None
    automatic: bool = False


class ActivityStartedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["activity_started"] = "activity_started"
    activity_id: UUID
    parent_turn_id: UUID
    parent_activity_id: UUID | None = None
    title: str | None = None


class ActivityCompletedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["activity_completed"] = "activity_completed"
    activity_id: UUID
    parent_turn_id: UUID
    status: ActivityStatus
    summary: str | None = None


class UsageUpdatedPayload(BaseModel):
    """A turn's token usage so far, in one meaning for every harness kind.

    ``input_tokens`` is all the input the turn sent, the part served from cache
    included; ``cached_input_tokens`` is that cached part, a subset of
    ``input_tokens``, never an addition to it. An adapter whose provider counts
    cache reads apart from its input adds them back before reporting. A field
    the provider did not report is ``None``, never derived from the others.
    """

    model_config = FROZEN

    type: Literal["usage_updated"] = "usage_updated"
    turn_id: UUID | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None


class CostUpdatedPayload(BaseModel):
    model_config = FROZEN

    type: Literal["cost_updated"] = "cost_updated"
    turn_id: UUID | None = None
    cost: str  # decimal string for wire stability
    # Optional so persisted events from before currency qualification still parse.
    currency: str | None = None


class ProviderWarningPayload(BaseModel):
    model_config = FROZEN

    type: Literal["provider_warning"] = "provider_warning"
    message: str
    code: str | None = None


class ProviderIncompatiblePayload(BaseModel):
    model_config = FROZEN

    type: Literal["provider_incompatible"] = "provider_incompatible"
    harness_kind: HarnessKind
    observed_version: str | None = None
    supported_versions: tuple[str, ...] = ()
    message: str


class ProtocolErrorPayload(BaseModel):
    model_config = FROZEN

    type: Literal["protocol_error"] = "protocol_error"
    error_code: str
    message: str
    correlation_id: str | None = None


EventPayload = Annotated[
    SessionStartedPayload
    | SessionResumedPayload
    | SessionReapedPayload
    | SessionRotatedPayload
    | SessionClosedPayload
    | SessionFailedPayload
    | WorkspaceSetupStartedPayload
    | WorkspaceSetupCompletedPayload
    | ProcessStderrTruncatedPayload
    | ProcessHealthPayload
    | ProcessExitedPayload
    | ProcessForcedTerminationPayload
    | HarnessSwitchedPayload
    | HarnessSwitchFailedPayload
    | TurnQueuedPayload
    | TurnStartedPayload
    | TurnSteeringPayload
    | TurnWaitingPayload
    | TurnCompletedPayload
    | TurnInterruptedPayload
    | TurnCancelledPayload
    | TurnFailedPayload
    | TurnOutcomeUnknownPayload
    | AssistantMessageStartedPayload
    | AssistantMessageDeltaPayload
    | AssistantMessageCompletedPayload
    | ReasoningStartedPayload
    | ReasoningDeltaPayload
    | ReasoningCompletedPayload
    | PlanCreatedPayload
    | PlanUpdatedPayload
    | ToolRequestedPayload
    | ToolStartedPayload
    | ToolOutputDeltaPayload
    | ToolCompletedPayload
    | ToolFailedPayload
    | CommandRequestedPayload
    | CommandOutputPayload
    | CommandExitedPayload
    | FileChangeProposedPayload
    | FileChangeAppliedPayload
    | ConversationTitleUpdatedPayload
    | ConversationRenamedPayload
    | ConversationMetadataChangedPayload
    | RetentionExemptionChangedPayload
    | TranscriptImportedPayload
    | InteractionRequestedPayload
    | InteractionDraftUpdatedPayload
    | InteractionResolvedPayload
    | ActivityStartedPayload
    | ActivityCompletedPayload
    | UsageUpdatedPayload
    | CostUpdatedPayload
    | ProviderWarningPayload
    | ProviderIncompatiblePayload
    | ProtocolErrorPayload,
    Field(discriminator="type"),
]


class ConversationEvent(BaseModel):
    """Durable conversation-local event envelope."""

    model_config = FROZEN

    event_id: UUID = Field(default_factory=uuid4)
    conversation_id: UUID
    sequence: int = Field(ge=1)
    timestamp: UtcDateTime
    type: str
    payload: EventPayload

    @model_validator(mode="after")
    def _type_matches_payload(self) -> ConversationEvent:
        if self.type != self.payload.type:
            msg = f"event type {self.type!r} does not match payload {self.payload.type!r}"
            raise ValueError(msg)
        return self


def event_turn_id(
    event: ConversationEvent,
    interaction_turn_ids: Mapping[UUID, UUID] | None = None,
) -> UUID | None:
    """Return the turn an event belongs to, or ``None`` for conversation-level events.

    Turn-owned retention deletion links each committed event to its turn.
    Payloads usually name the turn as ``turn_id`` or ``parent_turn_id``.
    Interaction-only payloads resolve through the optional durable interaction
    mapping supplied by persistence.
    """
    payload = event.payload
    turn_id = getattr(payload, "turn_id", None)
    if turn_id is None:
        turn_id = getattr(payload, "parent_turn_id", None)
    if isinstance(turn_id, UUID):
        return turn_id
    interaction_id = getattr(payload, "interaction_id", None)
    if isinstance(interaction_id, UUID) and interaction_turn_ids is not None:
        return interaction_turn_ids.get(interaction_id)
    return None


# Adapter-facing normalized stream items reuse the same payload vocabulary.
HarnessEvent = EventPayload

conversation_event_adapter: TypeAdapter[ConversationEvent] = TypeAdapter(ConversationEvent)
event_payload_adapter: TypeAdapter[EventPayload] = TypeAdapter(EventPayload)

# Keep TurnStatus import used for type completeness in callers/tests.
_ = TurnStatus
