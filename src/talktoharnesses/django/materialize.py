"""Project ConversationState + committed events into durable projection rows."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Flag, auto
from typing import Any, get_args
from uuid import UUID, uuid4

from django.db import models
from django.db.models.functions import Coalesce, Concat

from talktoharnesses.django._orm import upsert_row
from talktoharnesses.django.models import (
    ActivityRecord,
    ConversationAggregate,
    ConversationBindingRecord,
    InteractionRecord,
    MessageRecord,
    PlanRecord,
    ReasoningRecord,
    ToolRecord,
    TurnRecord,
    UsageRecordRow,
)
from talktoharnesses.django.search_materialize import (
    recompute_derived_title,
    refresh_search_document,
    refresh_search_document_title_only,
    write_empty_search_document,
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
    ConversationTitleUpdatedPayload,
    CostUpdatedPayload,
    EventPayload,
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
from talktoharnesses.domain.models import Turn, limit_tool_output_tail
from talktoharnesses.domain.transitions import ConversationState


class ProjectionEffects(Flag):
    """Side effects a committed event payload triggers during materialization."""

    NONE = 0
    # Event transitions active/queued turn state outside its row handler
    # (e.g., entering/leaving WAITING on interactions).
    SYNC_TURN_STATE = auto()
    # Event may create the turn row for the first time in this batch.
    CREATES_TURN = auto()
    # Event introduces or changes the active binding row.
    SYNC_BINDING = auto()
    # Event requires rebuilding the full search body from messages and tools.
    REBUILD_SEARCH_BODY = auto()
    # Event can add, edit, or import the earliest user message (title_derived).
    RECOMPUTE_DERIVED_TITLE = auto()
    # Event changes only the title in the search document.
    REFRESH_SEARCH_TITLE = auto()
    # Event is a commutable streaming delta coalesced by _DeltaAppends.
    DELTA = auto()


@dataclass(frozen=True, slots=True)
class _EventContext:
    conversation_id: UUID
    event: ConversationEvent
    known_turns: set[UUID]
    order_allocator: _ItemOrderAllocator
    pending_meta: _PendingInteractionMeta | None


_EventHandler = Callable[[_EventContext, Any], None]


@dataclass(frozen=True, slots=True)
class EventProjectionSpec:
    effects: ProjectionEffects = ProjectionEffects.NONE
    apply: _EventHandler | None = None


def _upsert_state_turns(conversation_id: UUID, state: ConversationState) -> set[UUID]:
    """Upsert active/queued turns from ``state`` and return their IDs."""
    known_turns: set[UUID] = set()
    if state.active_turn is not None:
        _upsert_turn(conversation_id, state.active_turn)
        known_turns.add(state.active_turn.id)
    if state.queued_turn is not None:
        _upsert_turn(conversation_id, state.queued_turn)
        known_turns.add(state.queued_turn.id)
    return known_turns


@dataclass(frozen=True, slots=True)
class InteractionProjectionMeta:
    """Broker-owned ``InteractionRecord`` fields folded into projection writes."""

    interaction_id: UUID
    provider_correlation: dict[str, str] | None = None
    request_event_sequence: int | None = None
    policy_evaluated_at: datetime | None = None


def sync_snapshot_projections(state: ConversationState, *, is_new: bool = False) -> None:
    """Sync every projection table from an eventless ``ConversationState`` snapshot.

    Used by ``save_snapshot`` and raw-row fixtures, where no events describe
    what changed. Transactional commits call ``materialize_projections`` so
    eventless command commits do not rewrite bindings or rebuild search.
    When ``is_new=True`` (a brand-new conversation with no turns yet), skip
    scanning empty message/tool tables for derived title and search indexing.
    """
    _upsert_state_turns(state.conversation.id, state)
    _sync_interactions_and_activities(state)
    sync_active_binding(state)
    if is_new and state.active_turn is None and state.queued_turn is None:
        write_empty_search_document(state)
    else:
        refresh_search_document(recompute_derived_title(state))


class _PendingInteractionMeta:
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


def materialize_projections(
    state: ConversationState,
    events: Sequence[ConversationEvent],
    *,
    history_removed: bool = False,
    interaction_meta: InteractionProjectionMeta | None = None,
) -> None:
    """Apply one commit's events incrementally to relational projection rows.

    Shell columns on ``ConversationAggregate`` are written by the caller's
    aggregate store, so only projection rows are touched here. An eventless
    commit with ``history_removed=False`` (e.g. command settlement) leaves
    projections untouched; full snapshot saves call
    ``sync_snapshot_projections`` explicitly. ``history_removed`` marks a
    commit that deleted turns without an event saying so (retention), so
    search and the derived title drop their text.
    """
    pending_meta = (
        _PendingInteractionMeta(interaction_meta) if interaction_meta is not None else None
    )
    if not events and not history_removed:
        if pending_meta is not None:
            pending_meta.flush()
        return
    cid = state.conversation.id

    effects = ProjectionEffects.NONE
    for event in events:
        effects |= EVENT_PROJECTION_REGISTRY[type(event.payload)].effects

    # Only sync TurnRecord from state when an event transitions active/queued
    # turn status outside its row handler (e.g., entering/leaving WAITING).
    # Pure delta and item batches skip the redundant TurnRecord UPDATE; turns
    # already present in state are known to exist.
    if ProjectionEffects.SYNC_TURN_STATE in effects:
        known_turns = _upsert_state_turns(cid, state)
    else:
        known_turns = {
            turn.id for turn in (state.active_turn, state.queued_turn) if turn is not None
        }
        if ProjectionEffects.CREATES_TURN in effects:
            for event in events:
                if (
                    ProjectionEffects.CREATES_TURN
                    in EVENT_PROJECTION_REGISTRY[type(event.payload)].effects
                ):
                    known_turns.discard(event.payload.turn_id)  # type: ignore[union-attr]

    order_allocator = _ItemOrderAllocator(cid)

    if events:
        deltas = _DeltaAppends()
        for event in events:
            if deltas.add(event.payload):
                continue
            # Deltas only commute with each other: anything else touching the
            # same row sees every delta queued before it.
            deltas.write()
            _apply_event(
                cid,
                event,
                known_turns,
                order_allocator,
                pending_meta=pending_meta,
            )
        deltas.write()

    if pending_meta is not None:
        pending_meta.flush()

    if ProjectionEffects.SYNC_BINDING in effects:
        sync_active_binding(state)
    if history_removed or ProjectionEffects.REBUILD_SEARCH_BODY in effects:
        if history_removed or ProjectionEffects.RECOMPUTE_DERIVED_TITLE in effects:
            state = recompute_derived_title(state)
        refresh_search_document(state)
    elif ProjectionEffects.REFRESH_SEARCH_TITLE in effects:
        refresh_search_document_title_only(state)


def _sync_interactions_and_activities(state: ConversationState) -> None:
    """Upsert every interaction and activity row: one statement per table.

    Columns the state does not carry (the broker's correlation, request
    sequence and policy mark) keep their stored values.
    """
    cid = state.conversation.id
    if state.interactions:
        InteractionRecord.objects.bulk_create(
            [
                InteractionRecord(
                    interaction_id=interaction.id,
                    conversation_id=cid,
                    turn_id=interaction.turn_id,
                    kind=interaction.kind.value,
                    status=interaction.status.value,
                    request=interaction.request.model_dump(mode="json"),
                    draft=interaction.draft,
                    created_at=interaction.created_at,
                )
                for interaction in state.interactions.values()
            ],
            update_conflicts=True,
            unique_fields=("interaction_id",),
            update_fields=(
                "conversation",
                "turn_id",
                "kind",
                "status",
                "request",
                "draft",
                "created_at",
            ),
        )

    if state.activities:
        ActivityRecord.objects.bulk_create(
            [
                ActivityRecord(
                    activity_id=activity.id,
                    conversation_id=cid,
                    parent_turn_id=activity.parent_turn_id,
                    parent_activity_id=activity.parent_activity_id,
                    status=activity.status.value,
                    title=activity.title,
                    summary=activity.summary,
                    created_at=activity.created_at,
                    completed_at=activity.completed_at,
                )
                for activity in state.activities.values()
            ],
            update_conflicts=True,
            unique_fields=("activity_id",),
            update_fields=(
                "conversation",
                "parent_turn_id",
                "parent_activity_id",
                "status",
                "title",
                "summary",
                "created_at",
                "completed_at",
            ),
        )


def _next_order_index(conversation_id: UUID) -> int:
    last = (
        TurnRecord.objects.filter(conversation_id=conversation_id)
        .order_by("-order_index")
        .values_list("order_index", flat=True)
        .first()
    )
    return int(last or 0) + 1


def _upsert_turn(conversation_id: UUID, turn: Turn) -> None:
    """Write a turn row, keeping its ``order_index`` and a user message id the
    turn itself no longer carries. One UPDATE when the row exists."""
    values: dict[str, Any] = {
        "conversation_id": conversation_id,
        "status": turn.status.value,
        "command_id": turn.command_id,
        "terminal_reason": turn.terminal_reason,
        "created_at": turn.created_at,
        "started_at": turn.started_at,
        "completed_at": turn.completed_at,
    }
    if turn.user_message_id is not None:
        values["user_message_id"] = turn.user_message_id
    if TurnRecord.objects.filter(turn_id=turn.id).update(**values):
        return
    TurnRecord.objects.create(
        turn_id=turn.id,
        order_index=_next_order_index(conversation_id),
        **values,
    )


_ORDERED_ITEM_MODELS: tuple[type[MessageRecord | ToolRecord | PlanRecord], ...] = (
    MessageRecord,
    ToolRecord,
    PlanRecord,
)


class _ItemOrderAllocator:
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
    order_allocator: _ItemOrderAllocator,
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
            order_index=_next_order_index(conversation_id),
        )
    known_turns.add(turn_id)


class _DeltaAppends:
    """Text deltas of one commit, merged per row and appended in SQL.

    A row's deltas become one UPDATE that appends their joined text to the
    stored text, instead of a read and a full rewrite per delta.
    """

    def __init__(self) -> None:
        self._messages: dict[UUID, tuple[str, int]] = {}
        self._reasoning: dict[UUID, str] = {}
        self._tool_output: dict[UUID, str] = {}

    def add(self, payload: object) -> bool:
        if isinstance(payload, AssistantMessageDeltaPayload):
            text, _ = self._messages.get(payload.message_id, ("", 0))
            self._messages[payload.message_id] = (text + payload.text, payload.sequence)
            return True
        if isinstance(payload, ReasoningDeltaPayload):
            self._reasoning[payload.reasoning_id] = (
                self._reasoning.get(payload.reasoning_id, "") + payload.text
            )
            return True
        if isinstance(payload, ToolOutputDeltaPayload):
            self._tool_output[payload.tool_id] = (
                self._tool_output.get(payload.tool_id, "") + payload.text
            )
            return True
        return False

    def write(self) -> None:
        for message_id, (text, sequence) in self._messages.items():
            MessageRecord.objects.filter(message_id=message_id).update(
                text=Concat(models.F("text"), models.Value(text), output_field=models.TextField()),
                sequence=sequence,
            )
        for reasoning_id, text in self._reasoning.items():
            ReasoningRecord.objects.filter(reasoning_id=reasoning_id).update(
                text=Concat(models.F("text"), models.Value(text), output_field=models.TextField())
            )
        if self._tool_output:
            _append_tool_outputs(self._tool_output)
        self._messages.clear()
        self._reasoning.clear()
        self._tool_output.clear()


def _append_tool_outputs(deltas: Mapping[UUID, str]) -> None:
    """Append streamed output for one or more tools without reading ``full_output``.

    Reads ``output_tail`` and ``full_output IS NULL`` for every tool in ``deltas``
    in one query, then appends in SQL.
    """
    existing = {
        tool_id: (previous_tail, no_output)
        for tool_id, previous_tail, no_output in ToolRecord.objects.filter(tool_id__in=list(deltas))
        .annotate(
            no_output=models.ExpressionWrapper(
                models.Q(full_output__isnull=True), output_field=models.BooleanField()
            )
        )
        .values_list("tool_id", "output_tail", "no_output")
    }
    for tool_id, text in deltas.items():
        row = existing.get(tool_id)
        if row is None:
            continue
        previous_tail, no_output = row
        ToolRecord.objects.filter(tool_id=tool_id).update(
            full_output=Concat(
                Coalesce(
                    models.F("full_output"), models.Value(""), output_field=models.TextField()
                ),
                models.Value(text),
                output_field=models.TextField(),
            ),
            output_tail=limit_tool_output_tail(("" if no_output else previous_tail) + text),
        )


def _apply_turn_queued(ctx: _EventContext, payload: TurnQueuedPayload) -> None:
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
            order_index=_next_order_index(conversation_id),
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


def _apply_turn_started(ctx: _EventContext, payload: TurnStartedPayload) -> None:
    _ensure_turn(ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp)
    TurnRecord.objects.filter(turn_id=payload.turn_id).update(
        status=TurnStatus.RUNNING.value,
        started_at=ctx.event.timestamp,
        command_id=payload.command_id,
    )


def _terminal_turn_handler(
    status: TurnStatus,
    reason_fn: Callable[[Any], str | None],
) -> _EventHandler:
    def _apply(ctx: _EventContext, payload: Any) -> None:
        TurnRecord.objects.filter(turn_id=payload.turn_id).update(
            status=status.value,
            completed_at=ctx.event.timestamp,
            terminal_reason=reason_fn(payload),
        )

    return _apply


def _apply_assistant_message_started(
    ctx: _EventContext, payload: AssistantMessageStartedPayload
) -> None:
    _ensure_turn(ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp)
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


def _apply_assistant_message_completed(
    ctx: _EventContext, payload: AssistantMessageCompletedPayload
) -> None:
    del ctx
    MessageRecord.objects.filter(message_id=payload.message_id).update(
        text=payload.text,
        completed=True,
    )


def _apply_reasoning_started(ctx: _EventContext, payload: ReasoningStartedPayload) -> None:
    _ensure_turn(ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp)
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


def _apply_reasoning_completed(ctx: _EventContext, payload: ReasoningCompletedPayload) -> None:
    del ctx
    ReasoningRecord.objects.filter(reasoning_id=payload.reasoning_id).update(
        text=payload.text,
        completed=True,
    )


def _apply_plan(ctx: _EventContext, payload: PlanCreatedPayload | PlanUpdatedPayload) -> None:
    _ensure_turn(ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp)
    items = [item.model_dump(mode="json") for item in payload.items]
    _upsert_ordered_item(
        PlanRecord,
        payload.plan_id,
        ctx.event.sequence,
        {"conversation_id": ctx.conversation_id, "turn_id": payload.turn_id, "items": items},
        ctx.order_allocator,
        prefer_insert=isinstance(payload, PlanCreatedPayload),
    )


def _apply_tool_requested(ctx: _EventContext, payload: ToolRequestedPayload) -> None:
    _ensure_turn(ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp)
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


def _apply_tool_started(ctx: _EventContext, payload: ToolStartedPayload) -> None:
    del ctx
    ToolRecord.objects.filter(tool_id=payload.tool_id).update(tool_name=payload.tool_name)


def _apply_tool_completed(ctx: _EventContext, payload: ToolCompletedPayload) -> None:
    del ctx
    ToolRecord.objects.filter(tool_id=payload.tool_id).update(
        tool_name=payload.tool_name,
        outcome=payload.outcome.value,
        exit_status=payload.exit_status,
        output_tail=payload.output_tail,
    )


def _apply_tool_failed(ctx: _EventContext, payload: ToolFailedPayload) -> None:
    del ctx
    ToolRecord.objects.filter(tool_id=payload.tool_id).update(
        tool_name=payload.tool_name,
        outcome=ToolOutcome.FAILURE.value,
        output_tail=payload.message,
    )


def _apply_interaction_requested(ctx: _EventContext, payload: InteractionRequestedPayload) -> None:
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


def _apply_interaction_draft_updated(
    ctx: _EventContext, payload: InteractionDraftUpdatedPayload
) -> None:
    del ctx
    InteractionRecord.objects.filter(interaction_id=payload.interaction_id).update(
        status=InteractionStatus.DRAFT.value,
        draft=payload.draft,
    )


def _apply_interaction_resolved(ctx: _EventContext, payload: InteractionResolvedPayload) -> None:
    status = (
        InteractionStatus.CANCELLED
        if payload.decision is ApprovalDecision.CANCEL
        else InteractionStatus.RESOLVED
    )
    updates: dict[str, Any] = {"status": status.value}
    if ctx.pending_meta is not None:
        updates.update(ctx.pending_meta.take_policy(payload.interaction_id))
    InteractionRecord.objects.filter(interaction_id=payload.interaction_id).update(**updates)


def _apply_activity_started(ctx: _EventContext, payload: ActivityStartedPayload) -> None:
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


def _apply_activity_completed(ctx: _EventContext, payload: ActivityCompletedPayload) -> None:
    ActivityRecord.objects.filter(activity_id=payload.activity_id).update(
        status=payload.status.value,
        summary=payload.summary,
        completed_at=ctx.event.timestamp,
    )


def _apply_usage_updated(ctx: _EventContext, payload: UsageUpdatedPayload) -> None:
    if payload.turn_id is None:
        return
    _ensure_turn(ctx.conversation_id, payload.turn_id, ctx.known_turns, at=ctx.event.timestamp)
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


def _apply_cost_updated(ctx: _EventContext, payload: CostUpdatedPayload) -> None:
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


_NO_OP = EventProjectionSpec()
_BINDING_ONLY = EventProjectionSpec(effects=ProjectionEffects.SYNC_BINDING)
_DELTA_ONLY = EventProjectionSpec(effects=ProjectionEffects.DELTA)

# Exhaustive single source of truth for event projection effects and row handlers.
EVENT_PROJECTION_REGISTRY: dict[type[Any], EventProjectionSpec] = {
    SessionStartedPayload: _BINDING_ONLY,
    SessionResumedPayload: _BINDING_ONLY,
    SessionRotatedPayload: _BINDING_ONLY,
    HarnessSwitchedPayload: _BINDING_ONLY,
    SessionReapedPayload: _NO_OP,
    SessionClosedPayload: _NO_OP,
    SessionFailedPayload: _NO_OP,
    WorkspaceSetupStartedPayload: _NO_OP,
    WorkspaceSetupCompletedPayload: _NO_OP,
    ProcessStderrTruncatedPayload: _NO_OP,
    ProcessHealthPayload: _NO_OP,
    ProcessExitedPayload: _NO_OP,
    ProcessForcedTerminationPayload: _NO_OP,
    HarnessSwitchFailedPayload: _NO_OP,
    TurnQueuedPayload: EventProjectionSpec(
        effects=(
            ProjectionEffects.CREATES_TURN
            | ProjectionEffects.REBUILD_SEARCH_BODY
            | ProjectionEffects.RECOMPUTE_DERIVED_TITLE
        ),
        apply=_apply_turn_queued,
    ),
    TurnStartedPayload: EventProjectionSpec(
        effects=ProjectionEffects.CREATES_TURN,
        apply=_apply_turn_started,
    ),
    TurnSteeringPayload: _NO_OP,
    TurnWaitingPayload: EventProjectionSpec(effects=ProjectionEffects.SYNC_TURN_STATE),
    TurnCompletedPayload: EventProjectionSpec(
        effects=ProjectionEffects.REBUILD_SEARCH_BODY,
        apply=_terminal_turn_handler(TurnStatus.COMPLETED, lambda p: p.terminal_reason),
    ),
    TurnInterruptedPayload: EventProjectionSpec(
        effects=ProjectionEffects.REBUILD_SEARCH_BODY,
        apply=_terminal_turn_handler(TurnStatus.INTERRUPTED, lambda p: p.reason),
    ),
    TurnFailedPayload: EventProjectionSpec(
        effects=ProjectionEffects.REBUILD_SEARCH_BODY,
        apply=_terminal_turn_handler(TurnStatus.FAILED, lambda p: p.message),
    ),
    TurnOutcomeUnknownPayload: EventProjectionSpec(
        effects=ProjectionEffects.REBUILD_SEARCH_BODY,
        apply=_terminal_turn_handler(TurnStatus.OUTCOME_UNKNOWN, lambda p: p.message),
    ),
    TurnCancelledPayload: EventProjectionSpec(
        effects=ProjectionEffects.REBUILD_SEARCH_BODY,
        apply=_terminal_turn_handler(TurnStatus.INTERRUPTED, lambda _p: "cancelled"),
    ),
    AssistantMessageStartedPayload: EventProjectionSpec(apply=_apply_assistant_message_started),
    AssistantMessageDeltaPayload: _DELTA_ONLY,
    AssistantMessageCompletedPayload: EventProjectionSpec(apply=_apply_assistant_message_completed),
    ReasoningStartedPayload: EventProjectionSpec(apply=_apply_reasoning_started),
    ReasoningDeltaPayload: _DELTA_ONLY,
    ReasoningCompletedPayload: EventProjectionSpec(apply=_apply_reasoning_completed),
    PlanCreatedPayload: EventProjectionSpec(apply=_apply_plan),
    PlanUpdatedPayload: EventProjectionSpec(apply=_apply_plan),
    ToolRequestedPayload: EventProjectionSpec(apply=_apply_tool_requested),
    ToolStartedPayload: EventProjectionSpec(apply=_apply_tool_started),
    ToolOutputDeltaPayload: _DELTA_ONLY,
    ToolCompletedPayload: EventProjectionSpec(apply=_apply_tool_completed),
    ToolFailedPayload: EventProjectionSpec(apply=_apply_tool_failed),
    CommandRequestedPayload: _NO_OP,
    CommandOutputPayload: _NO_OP,
    CommandExitedPayload: _NO_OP,
    FileChangeProposedPayload: _NO_OP,
    FileChangeAppliedPayload: _NO_OP,
    ConversationTitleUpdatedPayload: EventProjectionSpec(
        effects=ProjectionEffects.REFRESH_SEARCH_TITLE
    ),
    ConversationMetadataChangedPayload: _NO_OP,
    RetentionExemptionChangedPayload: _NO_OP,
    TranscriptImportedPayload: EventProjectionSpec(
        effects=(
            ProjectionEffects.SYNC_BINDING
            | ProjectionEffects.REBUILD_SEARCH_BODY
            | ProjectionEffects.RECOMPUTE_DERIVED_TITLE
        )
    ),
    InteractionRequestedPayload: EventProjectionSpec(
        effects=ProjectionEffects.SYNC_TURN_STATE,
        apply=_apply_interaction_requested,
    ),
    InteractionDraftUpdatedPayload: EventProjectionSpec(apply=_apply_interaction_draft_updated),
    InteractionResolvedPayload: EventProjectionSpec(
        effects=ProjectionEffects.SYNC_TURN_STATE,
        apply=_apply_interaction_resolved,
    ),
    ActivityStartedPayload: EventProjectionSpec(apply=_apply_activity_started),
    ActivityCompletedPayload: EventProjectionSpec(apply=_apply_activity_completed),
    UsageUpdatedPayload: EventProjectionSpec(apply=_apply_usage_updated),
    CostUpdatedPayload: EventProjectionSpec(apply=_apply_cost_updated),
    ProviderWarningPayload: _NO_OP,
    ProviderIncompatiblePayload: _NO_OP,
    ProtocolErrorPayload: _NO_OP,
}
_EXPECTED_EVENT_PAYLOAD_TYPES = set(get_args(get_args(EventPayload)[0]))
assert set(EVENT_PROJECTION_REGISTRY) == _EXPECTED_EVENT_PAYLOAD_TYPES, (
    f"EVENT_PROJECTION_REGISTRY mismatch: "
    f"missing={_EXPECTED_EVENT_PAYLOAD_TYPES - set(EVENT_PROJECTION_REGISTRY)}, "
    f"extra={set(EVENT_PROJECTION_REGISTRY) - _EXPECTED_EVENT_PAYLOAD_TYPES}"
)


def _apply_event(
    conversation_id: UUID,
    event: ConversationEvent,
    known_turns: set[UUID],
    order_allocator: _ItemOrderAllocator,
    *,
    pending_meta: _PendingInteractionMeta | None = None,
) -> None:
    spec = EVENT_PROJECTION_REGISTRY[type(event.payload)]
    if spec.apply is None:
        return
    ctx = _EventContext(
        conversation_id=conversation_id,
        event=event,
        known_turns=known_turns,
        order_allocator=order_allocator,
        pending_meta=pending_meta,
    )
    spec.apply(ctx, event.payload)


def sync_active_binding(state: ConversationState) -> None:
    """Mirror the aggregate's active binding into relational binding history.

    The previous active row is closed before the new one is written so the
    one-active-binding constraint never sees two active rows.
    """
    binding = state.binding
    if binding is None:
        return
    cid = state.conversation.id
    ConversationBindingRecord.objects.filter(conversation_id=cid, is_active=True).exclude(
        binding_id=binding.id
    ).update(is_active=False, closed_at=state.conversation.updated_at)
    upsert_row(
        ConversationBindingRecord,
        "binding_id",
        binding.id,
        {
            "conversation_id": cid,
            "kind": binding.kind.value,
            "configuration": binding.configuration.model_dump(mode="json"),
            "harness_instance_id": binding.harness_instance_id,
            "native_session_id": binding.native_session_id,
            "session_model": binding.session_model,
            "launch_snapshot": (
                binding.launch_snapshot.model_dump(mode="json")
                if binding.launch_snapshot is not None
                else None
            ),
            "requires_session_recreation": binding.requires_session_recreation,
            "is_active": binding.is_active,
            "created_at": binding.created_at,
            "closed_at": binding.closed_at,
        },
    )


# Silence unused Any if type checkers require the import for dynamic updates.
_ = Any
