"""Statically exhaustive event classification and row handlers for Django materialization."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Flag, auto
from typing import Any, assert_never
from uuid import UUID, uuid4

from django.db import models

from talktoharnesses.django._orm import upsert_row
from talktoharnesses.django.models import (
    ActivityRecord,
    ConversationAggregate,
    InteractionRecord,
    MessageRecord,
    PlanRecord,
    ReasoningRecord,
    ToolRecord,
    TurnRecord,
    UsageRecordRow,
)
from talktoharnesses.domain.enums import (
    ActivityStatus,
    ApprovalDecision,
    InteractionStatus,
    MessageRole,
    ToolOutcome,
    TurnStatus,
)
from talktoharnesses.domain.events import (
    ActivityCompletedPayload,
    ActivityStartedPayload,
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    CommandExitedPayload,
    CommandOutputPayload,
    CommandRequestedPayload,
    ConversationEvent,
    ConversationMetadataChangedPayload,
    ConversationRenamedPayload,
    ConversationTitleUpdatedPayload,
    CostUpdatedPayload,
    FileChangeAppliedPayload,
    FileChangeProposedPayload,
    HarnessSwitchedPayload,
    HarnessSwitchFailedPayload,
    InteractionDraftUpdatedPayload,
    InteractionRequestedPayload,
    InteractionResolvedPayload,
    PlanCreatedPayload,
    PlanUpdatedPayload,
    ProcessExitedPayload,
    ProcessForcedTerminationPayload,
    ProcessHealthPayload,
    ProcessStderrTruncatedPayload,
    ProtocolErrorPayload,
    ProviderIncompatiblePayload,
    ProviderWarningPayload,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    RetentionExemptionChangedPayload,
    SessionClosedPayload,
    SessionFailedPayload,
    SessionReapedPayload,
    SessionResumedPayload,
    SessionRotatedPayload,
    SessionStartedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolOutputDeltaPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TranscriptImportedPayload,
    TurnCancelledPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
    TurnOutcomeUnknownPayload,
    TurnQueuedPayload,
    TurnStartedPayload,
    TurnSteeringPayload,
    TurnWaitingPayload,
    UsageUpdatedPayload,
    WorkspaceSetupCompletedPayload,
    WorkspaceSetupStartedPayload,
)

_ORDERED_ITEM_MODELS: tuple[type[MessageRecord | ToolRecord | PlanRecord], ...] = (
    MessageRecord,
    ToolRecord,
    PlanRecord,
)


class ProjectionEffects(Flag):
    """Side effects a committed event batch triggers outside per-event row handlers."""

    NONE = 0
    # Event transitions active/queued turn state outside its row handler
    # (e.g., entering/leaving WAITING on interactions).
    SYNC_TURN_STATE = auto()
    # Event introduces or changes the active binding row.
    SYNC_BINDING = auto()
    # Event requires rebuilding the full search body from messages and tools.
    REBUILD_SEARCH_BODY = auto()
    # Event can add, edit, or import the earliest user message (title_derived).
    RECOMPUTE_DERIVED_TITLE = auto()
    # Event changes only the title in the search document.
    REFRESH_SEARCH_TITLE = auto()


@dataclass(frozen=True, slots=True)
class InteractionProjectionMeta:
    """Broker-owned ``InteractionRecord`` fields folded into projection writes."""

    interaction_id: UUID
    provider_correlation: dict[str, str] | None = None
    request_event_sequence: int | None = None
    policy_evaluated_at: datetime | None = None


class PendingInteractionMeta:
    """Track broker-owned interaction columns until folded into an event write or flushed."""

    __slots__ = ("_interaction_id", "_request_updates", "_policy_evaluated_at")

    def __init__(self, meta: InteractionProjectionMeta) -> None:
        self._interaction_id = meta.interaction_id
        self._request_updates: dict[str, Any] = {}
        if meta.provider_correlation is not None:
            self._request_updates["provider_correlation"] = meta.provider_correlation
        if meta.request_event_sequence is not None:
            self._request_updates["request_event_sequence"] = meta.request_event_sequence
        self._policy_evaluated_at = meta.policy_evaluated_at

    def take_request(self, interaction_id: UUID) -> dict[str, Any]:
        if interaction_id != self._interaction_id or not self._request_updates:
            return {}
        updates = self._request_updates
        self._request_updates = {}
        return updates

    def take_policy(self, interaction_id: UUID) -> dict[str, Any]:
        if interaction_id != self._interaction_id or self._policy_evaluated_at is None:
            return {}
        evaluated_at = self._policy_evaluated_at
        self._policy_evaluated_at = None
        return {"policy_evaluated_at": evaluated_at}

    def flush(self) -> None:
        updates = dict(self._request_updates)
        if self._policy_evaluated_at is not None:
            updates["policy_evaluated_at"] = self._policy_evaluated_at
        if updates:
            InteractionRecord.objects.filter(interaction_id=self._interaction_id).update(**updates)


class ItemOrderAllocator:
    """Allocate canonical item order indexes with at most one max query per commit."""

    __slots__ = ("_conversation_id", "_highest")

    def __init__(self, conversation_id: UUID) -> None:
        self._conversation_id = conversation_id
        self._highest: int | None = None

    def next(self, event_sequence: int) -> int:
        if self._highest is None:
            self._highest = _highest_item_order_index(self._conversation_id)
        allocated = max(event_sequence, self._highest + 1)
        self._highest = allocated
        return allocated


@dataclass(frozen=True, slots=True)
class EventContext:
    conversation_id: UUID
    event: ConversationEvent
    known_turns: set[UUID]
    order_allocator: ItemOrderAllocator
    pending_meta: PendingInteractionMeta | None


def next_turn_order_index(conversation_id: UUID) -> int:
    last = (
        TurnRecord.objects.filter(conversation_id=conversation_id)
        .order_by("-order_index")
        .values_list("order_index", flat=True)
        .first()
    )
    return int(last or 0) + 1


def _highest_item_order_index(conversation_id: UUID) -> int:
    """Highest existing item order_index across messages, tools, and plans in one query."""
    highest_per_model = {
        f"last_{index}": models.Subquery(
            model.objects.filter(conversation_id=models.OuterRef("conversation_id"))
            .order_by("-order_index")
            .values("order_index")[:1]
        )
        for index, model in enumerate(_ORDERED_ITEM_MODELS)
    }
    row = (
        ConversationAggregate.objects.filter(conversation_id=conversation_id)
        .annotate(**highest_per_model)
        .values_list(*highest_per_model)
        .first()
    )
    return max((int(last) for last in row or () if last is not None), default=0)


def _upsert_ordered_item(
    model: type[MessageRecord | ToolRecord | PlanRecord],
    item_id: UUID,
    event_sequence: int,
    values: dict[str, Any],
    order_allocator: ItemOrderAllocator,
    *,
    prefer_insert: bool = False,
) -> None:
    """Write an item row, preserving an existing ``order_index`` or allocating
    the next one.

    When ``prefer_insert=True`` (newly started items), uses one ``INSERT ...
    ON CONFLICT DO UPDATE`` leaving ``order_index`` out of ``update_fields``
    so a new row avoids a doomed 0-row ``UPDATE`` while a replay still keeps
    its original ``order_index``.
    """
    if prefer_insert:
        pk_name = model._meta.pk.name
        upsert_row(
            model,
            pk_name,
            item_id,
            values,
            insert_only={"order_index": order_allocator.next(event_sequence)},
        )
        return
    if model.objects.filter(pk=item_id).update(**values):
        return
    model.objects.create(
        pk=item_id,
        order_index=order_allocator.next(event_sequence),
        **values,
    )


def _ensure_turn(
    conversation_id: UUID, turn_id: UUID, known_turns: set[UUID], *, at: datetime
) -> None:
    if turn_id in known_turns:
        return
    if not TurnRecord.objects.filter(turn_id=turn_id).exists():
        TurnRecord.objects.create(
            turn_id=turn_id,
            conversation_id=conversation_id,
            status=TurnStatus.RUNNING.value,
            created_at=at,
            order_index=next_turn_order_index(conversation_id),
        )
    known_turns.add(turn_id)


def classify_events(events: Sequence[ConversationEvent]) -> tuple[ProjectionEffects, set[UUID]]:
    """Compute batch-level projection effects and turn IDs newly created in ``events``."""
    effects = ProjectionEffects.NONE
    created_turns: set[UUID] = set()
    for event in events:
        payload = event.payload
        match payload:
            case (
                SessionStartedPayload()
                | SessionResumedPayload()
                | SessionRotatedPayload()
                | HarnessSwitchedPayload()
            ):
                effects |= ProjectionEffects.SYNC_BINDING
            case TurnQueuedPayload():
                effects |= (
                    ProjectionEffects.REBUILD_SEARCH_BODY
                    | ProjectionEffects.RECOMPUTE_DERIVED_TITLE
                )
                created_turns.add(payload.turn_id)
            case TurnStartedPayload():
                created_turns.add(payload.turn_id)
            case (
                TurnWaitingPayload() | InteractionRequestedPayload() | InteractionResolvedPayload()
            ):
                effects |= ProjectionEffects.SYNC_TURN_STATE
            case (
                TurnCompletedPayload()
                | TurnInterruptedPayload()
                | TurnFailedPayload()
                | TurnOutcomeUnknownPayload()
                | TurnCancelledPayload()
            ):
                effects |= ProjectionEffects.REBUILD_SEARCH_BODY
            case ConversationTitleUpdatedPayload() | ConversationRenamedPayload():
                effects |= ProjectionEffects.REFRESH_SEARCH_TITLE
            case TranscriptImportedPayload():
                effects |= (
                    ProjectionEffects.SYNC_BINDING
                    | ProjectionEffects.REBUILD_SEARCH_BODY
                    | ProjectionEffects.RECOMPUTE_DERIVED_TITLE
                )
            case (
                SessionReapedPayload()
                | SessionClosedPayload()
                | SessionFailedPayload()
                | WorkspaceSetupStartedPayload()
                | WorkspaceSetupCompletedPayload()
                | ProcessStderrTruncatedPayload()
                | ProcessHealthPayload()
                | ProcessExitedPayload()
                | ProcessForcedTerminationPayload()
                | HarnessSwitchFailedPayload()
                | TurnSteeringPayload()
                | AssistantMessageStartedPayload()
                | AssistantMessageDeltaPayload()
                | AssistantMessageCompletedPayload()
                | ReasoningStartedPayload()
                | ReasoningDeltaPayload()
                | ReasoningCompletedPayload()
                | PlanCreatedPayload()
                | PlanUpdatedPayload()
                | ToolRequestedPayload()
                | ToolStartedPayload()
                | ToolOutputDeltaPayload()
                | ToolCompletedPayload()
                | ToolFailedPayload()
                | CommandRequestedPayload()
                | CommandOutputPayload()
                | CommandExitedPayload()
                | FileChangeProposedPayload()
                | FileChangeAppliedPayload()
                | ConversationMetadataChangedPayload()
                | RetentionExemptionChangedPayload()
                | InteractionDraftUpdatedPayload()
                | ActivityStartedPayload()
                | ActivityCompletedPayload()
                | UsageUpdatedPayload()
                | CostUpdatedPayload()
                | ProviderWarningPayload()
                | ProviderIncompatiblePayload()
                | ProtocolErrorPayload()
            ):
                pass
            case _ as unreachable:
                assert_never(unreachable)
    return effects, created_turns


def _apply_turn_queued(ctx: EventContext, payload: TurnQueuedPayload) -> None:
    conversation_id = ctx.conversation_id
    ts = ctx.event.timestamp
    existing = (
        TurnRecord.objects.filter(turn_id=payload.turn_id)
        .values_list("turn_id", "user_message_id")
        .first()
    )
    if existing is None:
        msg_id = uuid4() if payload.prompt else None
        TurnRecord.objects.create(
            turn_id=payload.turn_id,
            conversation_id=conversation_id,
            status=TurnStatus.QUEUED.value,
            user_message_id=msg_id,
            command_id=payload.command_id,
            created_at=ts,
            order_index=next_turn_order_index(conversation_id),
        )
        ctx.known_turns.add(payload.turn_id)
        if payload.prompt and msg_id is not None:
            MessageRecord.objects.create(
                message_id=msg_id,
                conversation_id=conversation_id,
                turn_id=payload.turn_id,
                role=MessageRole.USER.value,
                text=payload.prompt,
                sequence=0,
                created_at=ts,
                order_index=ctx.order_allocator.next(ctx.event.sequence),
            )
        return

    # Existing turn (e.g., edit_queued_prompt): update turn and user message.
    _, existing_msg_id = existing
    ctx.known_turns.add(payload.turn_id)
    turn_updates: dict[str, Any] = {
        "conversation_id": conversation_id,
        "status": TurnStatus.QUEUED.value,
        "command_id": payload.command_id,
    }
    if payload.prompt:
        msg_id = existing_msg_id or uuid4()
        turn_updates["user_message_id"] = msg_id
        TurnRecord.objects.filter(turn_id=payload.turn_id).update(**turn_updates)
        _upsert_ordered_item(
            MessageRecord,
            msg_id,
            ctx.event.sequence,
            {
                "conversation_id": conversation_id,
                "turn_id": payload.turn_id,
                "role": MessageRole.USER.value,
                "text": payload.prompt,
                "sequence": 0,
                "created_at": ts,
            },
            ctx.order_allocator,
            prefer_insert=existing_msg_id is None,
        )
    else:
        TurnRecord.objects.filter(turn_id=payload.turn_id).update(**turn_updates)


def _update_terminal_turn(
    turn_id: UUID,
    status: TurnStatus,
    completed_at: datetime,
    terminal_reason: str | None,
) -> None:
    TurnRecord.objects.filter(turn_id=turn_id).update(
        status=status.value,
        completed_at=completed_at,
        terminal_reason=terminal_reason,
    )


def apply_event(ctx: EventContext) -> None:
    """Apply one non-delta committed event to relational projection rows."""
    payload = ctx.event.payload
    match payload:
        case TurnQueuedPayload():
            _apply_turn_queued(ctx, payload)
        case TurnStartedPayload():
            _ensure_turn(
                ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp
            )
            TurnRecord.objects.filter(turn_id=payload.turn_id).update(
                status=TurnStatus.RUNNING.value,
                started_at=ctx.event.timestamp,
                command_id=payload.command_id,
            )
        case TurnCompletedPayload():
            _update_terminal_turn(
                payload.turn_id,
                TurnStatus.COMPLETED,
                ctx.event.timestamp,
                payload.terminal_reason,
            )
        case TurnInterruptedPayload():
            _update_terminal_turn(
                payload.turn_id,
                TurnStatus.INTERRUPTED,
                ctx.event.timestamp,
                payload.reason,
            )
        case TurnFailedPayload():
            _update_terminal_turn(
                payload.turn_id,
                TurnStatus.FAILED,
                ctx.event.timestamp,
                payload.message,
            )
        case TurnOutcomeUnknownPayload():
            _update_terminal_turn(
                payload.turn_id,
                TurnStatus.OUTCOME_UNKNOWN,
                ctx.event.timestamp,
                payload.message,
            )
        case TurnCancelledPayload():
            _update_terminal_turn(
                payload.turn_id,
                TurnStatus.INTERRUPTED,
                ctx.event.timestamp,
                "cancelled",
            )
        case AssistantMessageStartedPayload():
            _ensure_turn(
                ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp
            )
            _upsert_ordered_item(
                MessageRecord,
                payload.message_id,
                ctx.event.sequence,
                {
                    "conversation_id": ctx.conversation_id,
                    "turn_id": payload.turn_id,
                    "role": MessageRole.ASSISTANT.value,
                    "text": "",
                    "sequence": 0,
                    "completed": False,
                    "created_at": ctx.event.timestamp,
                },
                ctx.order_allocator,
                prefer_insert=True,
            )
        case AssistantMessageCompletedPayload():
            MessageRecord.objects.filter(message_id=payload.message_id).update(
                text=payload.text,
                completed=True,
            )
        case ReasoningStartedPayload():
            _ensure_turn(
                ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp
            )
            upsert_row(
                ReasoningRecord,
                "reasoning_id",
                payload.reasoning_id,
                {
                    "conversation_id": ctx.conversation_id,
                    "turn_id": payload.turn_id,
                    "text": "",
                    "completed": False,
                },
            )
        case ReasoningCompletedPayload():
            ReasoningRecord.objects.filter(reasoning_id=payload.reasoning_id).update(
                text=payload.text,
                completed=True,
            )
        case PlanCreatedPayload() | PlanUpdatedPayload():
            _ensure_turn(
                ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp
            )
            items = [item.model_dump(mode="json") for item in payload.items]
            _upsert_ordered_item(
                PlanRecord,
                payload.plan_id,
                ctx.event.sequence,
                {
                    "conversation_id": ctx.conversation_id,
                    "turn_id": payload.turn_id,
                    "items": items,
                },
                ctx.order_allocator,
                prefer_insert=isinstance(payload, PlanCreatedPayload),
            )
        case ToolRequestedPayload():
            _ensure_turn(
                ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp
            )
            _upsert_ordered_item(
                ToolRecord,
                payload.tool_id,
                ctx.event.sequence,
                {
                    "conversation_id": ctx.conversation_id,
                    "turn_id": payload.turn_id,
                    "tool_name": payload.tool_name,
                    "arguments": dict(payload.arguments),
                    "outcome": ToolOutcome.UNKNOWN.value,
                },
                ctx.order_allocator,
                prefer_insert=True,
            )
        case ToolStartedPayload():
            ToolRecord.objects.filter(tool_id=payload.tool_id).update(tool_name=payload.tool_name)
        case ToolCompletedPayload():
            ToolRecord.objects.filter(tool_id=payload.tool_id).update(
                tool_name=payload.tool_name,
                outcome=payload.outcome.value,
                exit_status=payload.exit_status,
                output_tail=payload.output_tail,
            )
        case ToolFailedPayload():
            ToolRecord.objects.filter(tool_id=payload.tool_id).update(
                tool_name=payload.tool_name,
                outcome=ToolOutcome.FAILURE.value,
                output_tail=payload.message,
            )
        case InteractionRequestedPayload():
            defaults: dict[str, Any] = {
                "conversation_id": ctx.conversation_id,
                "turn_id": payload.turn_id,
                "kind": payload.kind.value,
                "status": InteractionStatus.PENDING.value,
                "request": payload.request.model_dump(mode="json"),
                "draft": None,
                "created_at": ctx.event.timestamp,
            }
            if ctx.pending_meta is not None:
                defaults.update(ctx.pending_meta.take_request(payload.interaction_id))
            upsert_row(
                InteractionRecord,
                "interaction_id",
                payload.interaction_id,
                defaults,
            )
        case InteractionDraftUpdatedPayload():
            InteractionRecord.objects.filter(interaction_id=payload.interaction_id).update(
                status=InteractionStatus.DRAFT.value,
                draft=payload.draft,
            )
        case InteractionResolvedPayload():
            status = (
                InteractionStatus.CANCELLED
                if payload.decision is ApprovalDecision.CANCEL
                else InteractionStatus.RESOLVED
            )
            updates: dict[str, Any] = {"status": status.value}
            if ctx.pending_meta is not None:
                updates.update(ctx.pending_meta.take_policy(payload.interaction_id))
            InteractionRecord.objects.filter(interaction_id=payload.interaction_id).update(
                **updates
            )
        case ActivityStartedPayload():
            upsert_row(
                ActivityRecord,
                "activity_id",
                payload.activity_id,
                {
                    "conversation_id": ctx.conversation_id,
                    "parent_turn_id": payload.parent_turn_id,
                    "parent_activity_id": payload.parent_activity_id,
                    "status": ActivityStatus.RUNNING.value,
                    "title": payload.title,
                    "summary": None,
                    "created_at": ctx.event.timestamp,
                    "completed_at": None,
                },
            )
        case ActivityCompletedPayload():
            ActivityRecord.objects.filter(activity_id=payload.activity_id).update(
                status=payload.status.value,
                summary=payload.summary,
                completed_at=ctx.event.timestamp,
            )
        case UsageUpdatedPayload():
            if payload.turn_id is None:
                return
            _ensure_turn(
                ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp
            )
            upsert_row(
                UsageRecordRow,
                "turn_id",
                payload.turn_id,
                {
                    "conversation_id": ctx.conversation_id,
                    "input_tokens": payload.input_tokens,
                    "output_tokens": payload.output_tokens,
                    "total_tokens": payload.total_tokens,
                    "cached_input_tokens": payload.cached_input_tokens,
                },
            )
        case CostUpdatedPayload():
            if payload.turn_id is None:
                return
            upsert_row(
                UsageRecordRow,
                "turn_id",
                payload.turn_id,
                {
                    "conversation_id": ctx.conversation_id,
                    "cost": payload.cost,
                    "currency": payload.currency,
                },
            )
        case (
            SessionStartedPayload()
            | SessionResumedPayload()
            | SessionRotatedPayload()
            | HarnessSwitchedPayload()
            | SessionReapedPayload()
            | SessionClosedPayload()
            | SessionFailedPayload()
            | WorkspaceSetupStartedPayload()
            | WorkspaceSetupCompletedPayload()
            | ProcessStderrTruncatedPayload()
            | ProcessHealthPayload()
            | ProcessExitedPayload()
            | ProcessForcedTerminationPayload()
            | HarnessSwitchFailedPayload()
            | TurnSteeringPayload()
            | TurnWaitingPayload()
            | AssistantMessageDeltaPayload()
            | ReasoningDeltaPayload()
            | ToolOutputDeltaPayload()
            | CommandRequestedPayload()
            | CommandOutputPayload()
            | CommandExitedPayload()
            | FileChangeProposedPayload()
            | FileChangeAppliedPayload()
            | ConversationTitleUpdatedPayload()
            | ConversationRenamedPayload()
            | ConversationMetadataChangedPayload()
            | RetentionExemptionChangedPayload()
            | TranscriptImportedPayload()
            | ProviderWarningPayload()
            | ProviderIncompatiblePayload()
            | ProtocolErrorPayload()
        ):
            pass
        case _ as unreachable:
            assert_never(unreachable)
