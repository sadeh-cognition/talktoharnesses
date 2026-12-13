"""Project ConversationState + committed events into durable projection rows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from django.db import models
from django.db.models.functions import Coalesce, Concat

from talktoharnesses.django._materialize_handlers import (
    EventContext,
    InteractionProjectionMeta,
    ItemOrderAllocator,
    PendingInteractionMeta,
    ProjectionEffects,
    apply_event,
    classify_events,
    next_turn_order_index,
)
from talktoharnesses.django._orm import upsert_row
from talktoharnesses.django.models import (
    ActivityRecord,
    ConversationBindingRecord,
    InteractionRecord,
    MessageRecord,
    ReasoningRecord,
    ToolRecord,
    TurnRecord,
)
from talktoharnesses.django.search_materialize import (
    recompute_derived_title,
    refresh_search_document,
    refresh_search_document_title_only,
    write_empty_search_document,
)
from talktoharnesses.domain.events import (
    AssistantMessageDeltaPayload,
    ConversationEvent,
    ReasoningDeltaPayload,
    ToolOutputDeltaPayload,
)
from talktoharnesses.domain.models import Turn, limit_tool_output_tail
from talktoharnesses.domain.transitions import ConversationState

__all__ = [
    "InteractionProjectionMeta",
    "materialize_projections",
    "sync_active_binding",
    "sync_snapshot_projections",
]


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
        write_empty_search_document(state)
    else:
        refresh_search_document(recompute_derived_title(state))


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
        PendingInteractionMeta(interaction_meta) if interaction_meta is not None else None
    )
    if not events and not history_removed:
        if pending_meta is not None:
            pending_meta.flush()
        return
    cid = state.conversation.id

    effects, created_turns = classify_events(events)

    # Only sync TurnRecord from state when an event transitions active/queued
    # turn status outside its row handler (e.g., entering/leaving WAITING).
    # Pure delta and item batches skip the redundant TurnRecord UPDATE; turns
    # already present in state are known to exist.
    if ProjectionEffects.SYNC_TURN_STATE in effects:
        known_turns = _upsert_state_turns(cid, state)
    else:
        known_turns = {
            turn.id for turn in (state.active_turn, state.queued_turn) if turn is not None
        } - created_turns

    order_allocator = ItemOrderAllocator(cid)

    if events:
        deltas = _DeltaAppends()
        for event in events:
            if deltas.add(event.payload):
                continue
            # Deltas only commute with each other: anything else touching the
            # same row sees every delta queued before it.
            deltas.write()
            apply_event(
                EventContext(
                    conversation_id=cid,
                    event=event,
                    known_turns=known_turns,
                    order_allocator=order_allocator,
                    pending_meta=pending_meta,
                )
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
        order_index=next_turn_order_index(conversation_id),
        **values,
    )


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
