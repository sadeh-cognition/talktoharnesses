"""Project ConversationState + committed events into durable projection rows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from django.db import models
from django.db.models.functions import Coalesce, Concat

from talktoharnesses.application.titles import derive_title_from_user_message
from talktoharnesses.django._orm import upsert_row
from talktoharnesses.django.models import (
    ActivityRecord,
    ConversationAggregate,
    ConversationBindingRecord,
    InteractionRecord,
    MessageRecord,
    PlanRecord,
    ReasoningRecord,
    SearchDocument,
    ToolRecord,
    TurnRecord,
    UsageRecordRow,
)
from talktoharnesses.domain.enums import InteractionStatus, MessageRole, ToolOutcome, TurnStatus
from talktoharnesses.domain.events import (
    ActivityCompletedPayload,
    ActivityStartedPayload,
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    ConversationEvent,
    ConversationTitleUpdatedPayload,
    CostUpdatedPayload,
    HarnessSwitchedPayload,
    InteractionDraftUpdatedPayload,
    InteractionRequestedPayload,
    InteractionResolvedPayload,
    PlanCreatedPayload,
    PlanUpdatedPayload,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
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
    TurnWaitingPayload,
    UsageUpdatedPayload,
)
from talktoharnesses.domain.models import Turn, limit_tool_output_tail
from talktoharnesses.domain.transitions import ConversationState

# Payloads after which the search document is rebuilt. The rebuild reads every
# message and tool of the conversation, so a running turn's messages and tools
# are indexed once, when it ends, rather than on each completion: search does
# not see a turn's text until then. A queued prompt is indexed (and titles the
# conversation) at once, as are title changes and imported transcripts.
# Snapshot saves call ``sync_snapshot_projections`` directly; pruned history
# passes ``history_removed=True``.
# Payloads that can add, edit, or import a user message (the only source of
# ``title_derived``). Turn completions and native title updates never change
# the earliest user message, so they skip the MessageRecord/TurnRecord join.
_DERIVED_TITLE_PAYLOADS: tuple[type[object], ...] = (
    TurnQueuedPayload,
    TranscriptImportedPayload,
)


# Payloads that change a turn's projection state through ``state.active_turn``
# or ``state.queued_turn`` without dedicated turn-status handling in
# ``_apply_event`` (e.g., entering/leaving WAITING on interactions). Pure
# streaming delta and item batches never touch turn state and skip the
# redundant TurnRecord UPDATE.
_TURN_STATE_SYNC_PAYLOADS: tuple[type[object], ...] = (
    TurnWaitingPayload,
    InteractionRequestedPayload,
    InteractionResolvedPayload,
)

# Payloads that only change the conversation title (no message/tool text added).
_BODY_SEARCH_TEXT_PAYLOADS: tuple[type[object], ...] = (
    TurnQueuedPayload,
    TurnCompletedPayload,
    TurnInterruptedPayload,
    TurnFailedPayload,
    TurnOutcomeUnknownPayload,
    TurnCancelledPayload,
    TranscriptImportedPayload,
)


def _touches_turn_state_sync(events: Sequence[ConversationEvent]) -> bool:
    return any(isinstance(event.payload, _TURN_STATE_SYNC_PAYLOADS) for event in events)


def _touches_body_search_text(events: Sequence[ConversationEvent]) -> bool:
    return any(isinstance(event.payload, _BODY_SEARCH_TEXT_PAYLOADS) for event in events)


def _touches_title_only_search(events: Sequence[ConversationEvent]) -> bool:
    return any(isinstance(event.payload, ConversationTitleUpdatedPayload) for event in events)


def _touches_derived_title(events: Sequence[ConversationEvent]) -> bool:
    return any(isinstance(event.payload, _DERIVED_TITLE_PAYLOADS) for event in events)


# Payloads that introduce or change the active binding row (session
# start/resume/rotate, harness switch, and transcript import/fork). All other
# event batches leave binding history untouched; snapshot saves call
# ``sync_snapshot_projections`` explicitly.
_BINDING_PAYLOADS: tuple[type[object], ...] = (
    SessionStartedPayload,
    SessionResumedPayload,
    SessionRotatedPayload,
    HarnessSwitchedPayload,
    TranscriptImportedPayload,
)


def _touches_binding(events: Sequence[ConversationEvent]) -> bool:
    return any(isinstance(event.payload, _BINDING_PAYLOADS) for event in events)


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
        _write_empty_search_document(state)
    else:
        _refresh_search_document(_recompute_derived_title(state))


def materialize_projections(
    state: ConversationState,
    events: Sequence[ConversationEvent],
    *,
    history_removed: bool = False,
    interaction_request_meta: Mapping[UUID, tuple[dict[str, str], int]] | None = None,
    interaction_policy_evaluated: Mapping[UUID, datetime] | None = None,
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
    if not events and not history_removed:
        return
    cid = state.conversation.id

    # Only sync TurnRecord from state when an event transitions active/queued
    # turn status outside _apply_event (e.g., entering/leaving WAITING).
    # Pure delta and item batches skip the redundant TurnRecord UPDATE; turns
    # already present in state are known to exist.
    if _touches_turn_state_sync(events):
        known_turns = _upsert_state_turns(cid, state)
    else:
        known_turns = {
            turn.id for turn in (state.active_turn, state.queued_turn) if turn is not None
        }
        # A TurnQueuedPayload or TurnStartedPayload in this batch may be
        # creating the turn row for the first time; let _apply_event handle it.
        for event in events:
            if isinstance(event.payload, TurnQueuedPayload):
                known_turns.discard(event.payload.turn_id)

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
                interaction_request_meta=interaction_request_meta,
                interaction_policy_evaluated=interaction_policy_evaluated,
            )
        deltas.write()

    if _touches_binding(events):
        sync_active_binding(state)
    if history_removed or _touches_body_search_text(events):
        if history_removed or _touches_derived_title(events):
            state = _recompute_derived_title(state)
        _refresh_search_document(state)
    elif _touches_title_only_search(events):
        _refresh_search_document_title_only(state)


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
        row = model(
            **{
                pk_name: item_id,
                "order_index": order_allocator.next(event_sequence),
                **values,
            }
        )
        manager: Any = model._default_manager
        manager.bulk_create(
            [row],
            update_conflicts=True,
            unique_fields=(pk_name,),
            update_fields=tuple(values),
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


def _apply_event(
    conversation_id: UUID,
    event: ConversationEvent,
    known_turns: set[UUID],
    order_allocator: _ItemOrderAllocator,
    *,
    interaction_request_meta: Mapping[UUID, tuple[dict[str, str], int]] | None = None,
    interaction_policy_evaluated: Mapping[UUID, datetime] | None = None,
) -> None:
    payload = event.payload
    ts = event.timestamp

    if isinstance(payload, TurnQueuedPayload):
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
            known_turns.add(payload.turn_id)
            if payload.prompt and msg_id is not None:
                MessageRecord.objects.create(
                    message_id=msg_id,
                    conversation_id=conversation_id,
                    turn_id=payload.turn_id,
                    role=MessageRole.USER.value,
                    text=payload.prompt,
                    sequence=0,
                    created_at=ts,
                    order_index=order_allocator.next(event.sequence),
                )
            return

        # Existing turn (e.g., edit_queued_prompt): update turn and user message.
        _, existing_msg_id = existing
        known_turns.add(payload.turn_id)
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
                event.sequence,
                {
                    "conversation_id": conversation_id,
                    "turn_id": payload.turn_id,
                    "role": MessageRole.USER.value,
                    "text": payload.prompt,
                    "sequence": 0,
                    "created_at": ts,
                },
                order_allocator,
                prefer_insert=existing_msg_id is None,
            )
        else:
            TurnRecord.objects.filter(turn_id=payload.turn_id).update(**turn_updates)
        return

    if isinstance(payload, TurnStartedPayload):
        _ensure_turn(conversation_id, payload.turn_id, known_turns, at=ts)
        TurnRecord.objects.filter(turn_id=payload.turn_id).update(
            status=TurnStatus.RUNNING.value,
            started_at=ts,
            command_id=payload.command_id,
        )
        return

    if isinstance(payload, TurnCompletedPayload):
        TurnRecord.objects.filter(turn_id=payload.turn_id).update(
            status=TurnStatus.COMPLETED.value,
            completed_at=ts,
            terminal_reason=payload.terminal_reason,
        )
        return

    if isinstance(payload, TurnInterruptedPayload):
        TurnRecord.objects.filter(turn_id=payload.turn_id).update(
            status=TurnStatus.INTERRUPTED.value,
            completed_at=ts,
            terminal_reason=payload.reason,
        )
        return

    if isinstance(payload, TurnFailedPayload):
        TurnRecord.objects.filter(turn_id=payload.turn_id).update(
            status=TurnStatus.FAILED.value,
            completed_at=ts,
            terminal_reason=payload.message,
        )
        return

    if isinstance(payload, TurnOutcomeUnknownPayload):
        TurnRecord.objects.filter(turn_id=payload.turn_id).update(
            status=TurnStatus.OUTCOME_UNKNOWN.value,
            completed_at=ts,
            terminal_reason=payload.message,
        )
        return

    if isinstance(payload, TurnCancelledPayload):
        TurnRecord.objects.filter(turn_id=payload.turn_id).update(
            status=TurnStatus.INTERRUPTED.value,
            completed_at=ts,
            terminal_reason="cancelled",
        )
        return

    if isinstance(payload, AssistantMessageStartedPayload):
        _ensure_turn(conversation_id, payload.turn_id, known_turns, at=ts)
        _upsert_ordered_item(
            MessageRecord,
            payload.message_id,
            event.sequence,
            {
                "conversation_id": conversation_id,
                "turn_id": payload.turn_id,
                "role": MessageRole.ASSISTANT.value,
                "text": "",
                "sequence": 0,
                "completed": False,
                "created_at": ts,
            },
            order_allocator,
            prefer_insert=True,
        )
        return

    if isinstance(payload, AssistantMessageCompletedPayload):
        MessageRecord.objects.filter(message_id=payload.message_id).update(
            text=payload.text,
            completed=True,
        )
        return

    if isinstance(payload, ReasoningStartedPayload):
        _ensure_turn(conversation_id, payload.turn_id, known_turns, at=ts)
        upsert_row(
            ReasoningRecord,
            "reasoning_id",
            payload.reasoning_id,
            {
                "conversation_id": conversation_id,
                "turn_id": payload.turn_id,
                "text": "",
                "completed": False,
            },
        )
        return

    if isinstance(payload, ReasoningCompletedPayload):
        ReasoningRecord.objects.filter(reasoning_id=payload.reasoning_id).update(
            text=payload.text,
            completed=True,
        )
        return

    if isinstance(payload, (PlanCreatedPayload, PlanUpdatedPayload)):
        _ensure_turn(conversation_id, payload.turn_id, known_turns, at=ts)
        items = [item.model_dump(mode="json") for item in payload.items]
        _upsert_ordered_item(
            PlanRecord,
            payload.plan_id,
            event.sequence,
            {"conversation_id": conversation_id, "turn_id": payload.turn_id, "items": items},
            order_allocator,
            prefer_insert=isinstance(payload, PlanCreatedPayload),
        )
        return

    if isinstance(payload, ToolRequestedPayload):
        _ensure_turn(conversation_id, payload.turn_id, known_turns, at=ts)
        _upsert_ordered_item(
            ToolRecord,
            payload.tool_id,
            event.sequence,
            {
                "conversation_id": conversation_id,
                "turn_id": payload.turn_id,
                "tool_name": payload.tool_name,
                "arguments": dict(payload.arguments),
                "outcome": ToolOutcome.UNKNOWN.value,
            },
            order_allocator,
            prefer_insert=True,
        )
        return

    if isinstance(payload, ToolStartedPayload):
        ToolRecord.objects.filter(tool_id=payload.tool_id).update(tool_name=payload.tool_name)
        return

    if isinstance(payload, ToolCompletedPayload):
        ToolRecord.objects.filter(tool_id=payload.tool_id).update(
            tool_name=payload.tool_name,
            outcome=payload.outcome.value,
            exit_status=payload.exit_status,
            output_tail=payload.output_tail,
        )
        return

    if isinstance(payload, ToolFailedPayload):
        ToolRecord.objects.filter(tool_id=payload.tool_id).update(
            tool_name=payload.tool_name,
            outcome=ToolOutcome.FAILURE.value,
            output_tail=payload.message,
        )
        return

    if isinstance(payload, InteractionRequestedPayload):
        defaults: dict[str, Any] = {
            "conversation_id": conversation_id,
            "turn_id": payload.turn_id,
            "kind": payload.kind.value,
            "status": InteractionStatus.PENDING.value,
            "request": payload.request.model_dump(mode="json"),
            "draft": None,
            "created_at": ts,
        }
        if interaction_request_meta and payload.interaction_id in interaction_request_meta:
            correlation, request_seq = interaction_request_meta[payload.interaction_id]
            defaults["provider_correlation"] = correlation
            defaults["request_event_sequence"] = request_seq
        upsert_row(
            InteractionRecord,
            "interaction_id",
            payload.interaction_id,
            defaults,
        )
        return

    if isinstance(payload, InteractionDraftUpdatedPayload):
        InteractionRecord.objects.filter(interaction_id=payload.interaction_id).update(
            status=InteractionStatus.DRAFT.value,
            draft=payload.draft,
        )
        return

    if isinstance(payload, InteractionResolvedPayload):
        from talktoharnesses.domain.enums import ApprovalDecision

        status = (
            InteractionStatus.CANCELLED
            if payload.decision is ApprovalDecision.CANCEL
            else InteractionStatus.RESOLVED
        )
        updates: dict[str, Any] = {"status": status.value}
        if interaction_policy_evaluated and payload.interaction_id in interaction_policy_evaluated:
            updates["policy_evaluated_at"] = interaction_policy_evaluated[payload.interaction_id]
        InteractionRecord.objects.filter(interaction_id=payload.interaction_id).update(**updates)
        return

    if isinstance(payload, ActivityStartedPayload):
        upsert_row(
            ActivityRecord,
            "activity_id",
            payload.activity_id,
            {
                "conversation_id": conversation_id,
                "parent_turn_id": payload.parent_turn_id,
                "parent_activity_id": payload.parent_activity_id,
                "status": "running",
                "title": payload.title,
                "summary": None,
                "created_at": ts,
                "completed_at": None,
            },
        )
        return

    if isinstance(payload, ActivityCompletedPayload):
        ActivityRecord.objects.filter(activity_id=payload.activity_id).update(
            status=payload.status.value,
            summary=payload.summary,
            completed_at=ts,
        )
        return

    if isinstance(payload, UsageUpdatedPayload) and payload.turn_id is not None:
        _ensure_turn(conversation_id, payload.turn_id, known_turns, at=ts)
        upsert_row(
            UsageRecordRow,
            "turn_id",
            payload.turn_id,
            {
                "conversation_id": conversation_id,
                "input_tokens": payload.input_tokens,
                "output_tokens": payload.output_tokens,
                "total_tokens": payload.total_tokens,
                "cached_input_tokens": payload.cached_input_tokens,
            },
        )
        return

    if isinstance(payload, CostUpdatedPayload) and payload.turn_id is not None:
        upsert_row(
            UsageRecordRow,
            "turn_id",
            payload.turn_id,
            {
                "conversation_id": conversation_id,
                "cost": payload.cost,
                "currency": payload.currency,
            },
        )
        return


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


def _recompute_derived_title(state: ConversationState) -> ConversationState:
    """Refresh ``title_derived`` from the earliest retained user message.

    A conversation that began with copied turns (an import's or a fork's,
    ``TurnRecord.copied``) is titled by the first prompt it received itself,
    and by its earliest copied one until then: a fork starts under its
    source's title and takes its own with its first turn.

    Writes the derived value back into aggregate JSON and copies
    ``display_title`` to the shell column so list, detail, search, and SSE
    observe one title. Native and manual titles are never rewritten.
    """
    cid = state.conversation.id
    earliest = (
        MessageRecord.objects.filter(conversation_id=cid, role=MessageRole.USER.value)
        .order_by("turn__copied", "turn__order_index", "order_index", "message_id")
        .values_list("text", flat=True)
        .first()
    )
    derived = derive_title_from_user_message(earliest) if earliest is not None else None
    if derived == state.conversation.title_derived:
        return state
    conversation = state.conversation.model_copy(update={"title_derived": derived})
    updated = state.model_copy(update={"conversation": conversation})
    ConversationAggregate.objects.filter(conversation_id=cid).update(
        title=conversation.display_title,
        state=updated.model_dump(mode="json"),
    )
    return updated


def _write_empty_search_document(state: ConversationState) -> None:
    """Create the initial SearchDocument for a brand-new conversation without
    scanning empty MessageRecord/ToolRecord tables."""
    from talktoharnesses.application.search_documents import build_search_document_from_parts

    fields = build_search_document_from_parts(title=state.conversation.display_title)
    upsert_row(
        SearchDocument,
        "conversation_id",
        state.conversation.id,
        {
            "owner_id": state.conversation.owner_id,
            "normalized_text": fields.normalized_text,
            "search_title": fields.search_title,
            "search_body": fields.search_body,
            "snippet_text": fields.snippet_text,
            "updated_at": state.conversation.updated_at,
        },
    )


def _refresh_search_document_title_only(state: ConversationState) -> None:
    """Update only the title portion of SearchDocument without re-reading all
    messages and tools of the conversation."""
    from talktoharnesses.application.search_documents import build_search_document_from_parts

    cid = state.conversation.id
    title_fields = build_search_document_from_parts(title=state.conversation.display_title)
    new_title = title_fields.search_title
    if new_title:
        normalized_expr: Any = models.Case(
            models.When(
                search_body="",
                then=models.Value(new_title),
            ),
            default=Concat(
                models.Value(f"{new_title} "),
                models.F("search_body"),
                output_field=models.TextField(),
            ),
            output_field=models.TextField(),
        )
    else:
        normalized_expr = models.F("search_body")
    updated = SearchDocument.objects.filter(conversation_id=cid).update(
        owner_id=state.conversation.owner_id,
        search_title=new_title,
        normalized_text=normalized_expr,
        updated_at=state.conversation.updated_at,
    )
    if not updated:
        _refresh_search_document(state)


def _refresh_search_document(state: ConversationState) -> None:
    """Rebuild portable search fields from retained projection rows + title."""
    from talktoharnesses.application.search_documents import build_search_document_from_parts

    cid = state.conversation.id
    message_texts = list(
        MessageRecord.objects.filter(conversation_id=cid).values_list("text", flat=True)
    )
    # Only the searchable columns: ``full_output`` is unbounded and unused here.
    tools = list(
        ToolRecord.objects.filter(conversation_id=cid).values_list(
            "tool_name", "arguments", "paths", "output_tail"
        )
    )
    fields = build_search_document_from_parts(
        title=state.conversation.display_title,
        message_texts=message_texts,
        tool_names=[name for name, _, _, _ in tools],
        tool_arguments=[dict(arguments) for _, arguments, _, _ in tools],
        tool_paths=[str(p) for _, _, paths, _ in tools for p in (paths or [])],
        tool_output_tails=[tail for _, _, _, tail in tools if tail],
    )
    upsert_row(
        SearchDocument,
        "conversation_id",
        cid,
        {
            "owner_id": state.conversation.owner_id,
            "normalized_text": fields.normalized_text,
            "search_title": fields.search_title,
            "search_body": fields.search_body,
            "snippet_text": fields.snippet_text,
            "updated_at": state.conversation.updated_at,
        },
    )


# Silence unused Any if type checkers require the import for dynamic updates.
_ = Any
