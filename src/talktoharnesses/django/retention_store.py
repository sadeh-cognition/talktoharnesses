"""Django-backed retention policy, preview, pruning, and soft-delete purge storage.

Synchronous; ``DjangoPersistence`` runs these on its DB thread.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID

from django.db import models, transaction
from django.db.models.functions import Coalesce

from talktoharnesses.application.handoff import HandoffDocument
from talktoharnesses.application.persistence import PruneResult
from talktoharnesses.application.retention import (
    DEFAULT_RETENTION_MONTHS,
    classify_history_eligibility,
    months_before,
)
from talktoharnesses.domain.enums import TERMINAL_TURN_STATUSES, TurnStatus
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import RetentionPolicyProjection, RetentionPreviewProjection
from talktoharnesses.domain.transitions import (
    ConversationState,
    interrupt_turn,
    rotate_session,
)

from . import model_call_store
from ._orm import upsert_row
from .materialize import materialize_projections
from .models import (
    ActivityRecord,
    CommandRecord,
    ConversationAggregate,
    ConversationEventRecord,
    InteractionAnswerRecord,
    InteractionRecord,
    RetentionPolicyRecord,
    TurnRecord,
)


def _load_state(value: object) -> ConversationState:
    return ConversationState.model_validate(value, strict=False)


def _holds_expired_history(cutoff: datetime) -> models.Exists:
    """Whether a conversation row holds a turn retention would prune at ``cutoff``.

    An ended turn completed at or before it (``is_terminal_turn_expired``),
    or a waiting turn begun at or before it (``is_waiting_turn_expired``):
    the active turn's row carries its status. Callers still classify the
    state, which may block the prune.
    """
    return models.Exists(
        TurnRecord.objects.filter(conversation_id=models.OuterRef("conversation_id"))
        .annotate(began=Coalesce("started_at", "created_at"))
        .filter(
            models.Q(
                status__in=[status.value for status in TERMINAL_TURN_STATUSES],
                completed_at__lte=cutoff,
            )
            | models.Q(status=TurnStatus.WAITING.value, began__lte=cutoff)
        )
    )


def get_retention_policy(owner_id: str) -> RetentionPolicyProjection:
    """``Persistence.get_retention_policy``."""
    row = RetentionPolicyRecord.objects.filter(owner_id=owner_id).first()
    if row is None:
        return RetentionPolicyProjection(months=DEFAULT_RETENTION_MONTHS, updated_at=None)
    return RetentionPolicyProjection(months=row.months, updated_at=row.updated_at)


def replace_retention_policy(
    owner_id: str,
    months: int,
    *,
    now: datetime,
) -> RetentionPolicyProjection:
    """``Persistence.replace_retention_policy``."""
    policy = RetentionPolicyProjection(months=months, updated_at=now)
    upsert_row(
        RetentionPolicyRecord,
        "owner_id",
        owner_id,
        {"months": policy.months, "updated_at": policy.updated_at},
    )
    return policy


def preview_retention(owner_id: str, *, now: datetime) -> RetentionPreviewProjection:
    """``Persistence.preview_retention``."""
    policy = get_retention_policy(owner_id)
    cutoff = months_before(now, policy.months)
    history_conversations = 0
    terminal_turns = 0
    waiting_turns = 0
    # ``soft_delete_purge_eligible``, on the column the aggregate keeps.
    soft_deleted = ConversationAggregate.objects.filter(
        owner_id=owner_id, deleted_at__lte=cutoff
    ).count()
    # ``is_terminal_turn_expired`` per matched candidate, evaluated only
    # for conversations holding an expired turn in the same snapshot.
    expired_terminal_count = Coalesce(
        models.Subquery(
            TurnRecord.objects.filter(
                conversation_id=models.OuterRef("conversation_id"),
                status__in=[status.value for status in TERMINAL_TURN_STATUSES],
                completed_at__lte=cutoff,
            )
            .values("conversation_id")
            .annotate(expired=models.Count("turn_id"))
            .values("expired")[:1]
        ),
        models.Value(0),
    )
    # Only conversations holding an expired turn can count, so only their
    # state is read and classified.
    for state_json, terminal in (
        ConversationAggregate.objects.filter(
            _holds_expired_history(cutoff),
            owner_id=owner_id,
            deleted_at__isnull=True,
            retention_exempt=False,
        )
        .annotate(expired_turns=expired_terminal_count)
        .values_list("state", "expired_turns")
        .iterator()
    ):
        state = _load_state(state_json)
        eligibility = classify_history_eligibility(state, cutoff)
        if eligibility.blocked:
            continue
        waiting = 1 if eligibility.waiting_expired else 0
        if terminal == 0 and waiting == 0:
            continue
        history_conversations += 1
        terminal_turns += terminal
        waiting_turns += waiting
    return RetentionPreviewProjection(
        cutoff=cutoff,
        soft_deleted_conversations=soft_deleted,
        history_conversations=history_conversations,
        terminal_turns=terminal_turns,
        waiting_turns=waiting_turns,
    )


def list_retention_owner_ids() -> Sequence[str]:
    """``Persistence.list_retention_owner_ids``."""
    return list(
        ConversationAggregate.objects.order_by("owner_id")
        .values_list("owner_id", flat=True)
        .distinct()
    )


def list_prune_candidates(now: datetime) -> Sequence[tuple[UUID, datetime]]:
    """``Persistence.list_prune_candidates``."""
    # Constant two queries in one snapshot: read the distinct non-default
    # retention lengths, then find every candidate in one aggregate scan.
    # Owners without a policy row and owners saved at the default share it.
    custom_months = list(
        RetentionPolicyRecord.objects.exclude(months=DEFAULT_RETENTION_MONTHS)
        .values_list("months", flat=True)
        .order_by("months")
        .distinct()
    )
    default_cutoff = months_before(now, DEFAULT_RETENTION_MONTHS)
    if not custom_months:
        return [
            (conversation_id, default_cutoff)
            for conversation_id in ConversationAggregate.objects.filter(
                _holds_expired_history(default_cutoff),
                deleted_at__isnull=True,
                retention_exempt=False,
            )
            .order_by("conversation_id")
            .values_list("conversation_id", flat=True)
        ]
    policies = RetentionPolicyRecord.objects.filter(owner_id=models.OuterRef("owner_id"))
    cutoffs = {DEFAULT_RETENTION_MONTHS: default_cutoff}
    predicate = ~models.Q(
        models.Exists(policies.exclude(months=DEFAULT_RETENTION_MONTHS))
    ) & _holds_expired_history(default_cutoff)
    for months in custom_months:
        cutoff = months_before(now, months)
        cutoffs[months] = cutoff
        predicate |= models.Q(
            models.Exists(policies.filter(months=months))
        ) & _holds_expired_history(cutoff)
    owner_months = Coalesce(
        models.Subquery(policies.values("months")[:1]),
        models.Value(DEFAULT_RETENTION_MONTHS),
    )
    return [
        (conversation_id, cutoffs.get(months, default_cutoff))
        for conversation_id, months in ConversationAggregate.objects.filter(
            predicate,
            deleted_at__isnull=True,
            retention_exempt=False,
        )
        .annotate(owner_months=owner_months)
        .order_by("conversation_id")
        .values_list("conversation_id", "owner_months")
    ]


@transaction.atomic
def prune_expired_history(
    conversation_id: UUID,
    cutoff: datetime,
    *,
    store_aggregate: Callable[[ConversationAggregate, ConversationState], None],
    insert_events: Callable[[UUID, Sequence[ConversationEvent], ConversationState], None],
    read_retained_handoff: Callable[[UUID, str | None], HandoffDocument],
) -> PruneResult | None:
    """``Persistence.prune_expired_history``."""
    row = (
        ConversationAggregate.objects.select_for_update()
        .filter(conversation_id=conversation_id)
        .first()
    )
    if row is None:
        return None
    state = _load_state(row.state)
    eligibility = classify_history_eligibility(state, cutoff)
    if eligibility.blocked:
        return None
    waiting_expired = eligibility.waiting_expired
    active = state.active_turn

    expired = set(
        TurnRecord.objects.filter(
            conversation_id=conversation_id,
            status__in=TERMINAL_TURN_STATUSES,
            completed_at__lte=cutoff,
        ).values_list("turn_id", flat=True)
    )
    if active is not None and waiting_expired:
        expired.add(active.id)
    if not expired:
        return None

    now = datetime.now(UTC)
    events: tuple[ConversationEvent, ...] = ()
    if waiting_expired:
        # Cancels the turn's open interactions and settles its command
        # before the answer could reach a session about to be invalidated.
        interrupted = interrupt_turn(state, now=now, reason="retention")
        state = interrupted.state
        events += interrupted.events

    state = delete_turn_history(conversation_id, state, expired)

    binding = state.binding
    assert binding is not None
    previous_native_session_id = binding.native_session_id
    rotated = rotate_session(state, now=now)
    state = rotated.state
    events += rotated.events

    store_aggregate(row, state)
    insert_events(conversation_id, events, state)
    # Events of deleted turns leave valid sequence gaps; new events never
    # reuse them.
    ConversationEventRecord.objects.filter(
        conversation_id=conversation_id, turn_id__in=expired
    ).delete()
    materialize_projections(state, events, history_removed=True)
    return PruneResult(
        conversation_id=conversation_id,
        owner_id=state.conversation.owner_id,
        binding_id=binding.id,
        previous_native_session_id=previous_native_session_id,
        configuration=binding.configuration,
        handoff=read_retained_handoff(conversation_id, None),
        version=state.conversation.version,
        session_rotated_events=events,
        pruned_turn_count=len(expired),
        cancelled_waiting_count=1 if waiting_expired else 0,
    )


def delete_turn_history(
    conversation_id: UUID,
    state: ConversationState,
    expired: set[UUID],
) -> ConversationState:
    """Delete every turn-owned row and drop the same turns from aggregate JSON.

    Messages, reasoning, plans, tools, and usage carry real ``TurnRecord``
    foreign keys and are removed by the cascade; rows linked by turn UUID
    are deleted explicitly.
    """
    removed_interactions = set(
        InteractionRecord.objects.filter(
            conversation_id=conversation_id, turn_id__in=expired
        ).values_list("interaction_id", flat=True)
    ) | {i.id for i in state.interactions.values() if i.turn_id in expired}
    InteractionAnswerRecord.objects.filter(interaction_id__in=removed_interactions).delete()
    InteractionRecord.objects.filter(interaction_id__in=removed_interactions).delete()
    ActivityRecord.objects.filter(
        conversation_id=conversation_id, parent_turn_id__in=expired
    ).delete()
    # Rows with dependants are read before they are deleted, to cascade:
    # ``only("pk")`` leaves their non-PK / JSON columns in the database.
    CommandRecord.objects.filter(conversation_id=conversation_id, target_turn_id__in=expired).only(
        "pk"
    ).delete()
    TurnRecord.objects.filter(conversation_id=conversation_id, turn_id__in=expired).only(
        "pk"
    ).delete()
    # Their model calls went with them; the sections they sent first move on.
    model_call_store.rehome_prompt_sections(conversation_id, expired)
    return state.model_copy(
        update={
            "commands": {
                command_id: command
                for command_id, command in state.commands.items()
                if command.target_turn_id not in expired
            },
            "interactions": {
                interaction_id: interaction
                for interaction_id, interaction in state.interactions.items()
                if interaction_id not in removed_interactions
            },
            "answers": {
                interaction_id: answer
                for interaction_id, answer in state.answers.items()
                if interaction_id not in removed_interactions
            },
            "activities": {
                activity_id: activity
                for activity_id, activity in state.activities.items()
                if activity.parent_turn_id not in expired
            },
        }
    )


def purge_soft_deleted(now: datetime) -> int:
    """``Persistence.purge_soft_deleted``."""
    # Per-owner cutoffs; ``<=`` keeps boundary rows idempotent on rerun.
    # Exemption never blocks soft-delete purge.
    owners = list(
        ConversationAggregate.objects.filter(deleted_at__isnull=False)
        .values_list("owner_id", flat=True)
        .distinct()
    )
    if not owners:
        return 0
    months = dict(
        RetentionPolicyRecord.objects.filter(owner_id__in=owners).values_list("owner_id", "months")
    )
    # Owners with the same retention share a cutoff, and one delete.
    owners_by_months: dict[int, list[str]] = {}
    for owner_id in owners:
        owners_by_months.setdefault(months.get(owner_id, DEFAULT_RETENTION_MONTHS), []).append(
            owner_id
        )
    total = 0
    for owner_months, owner_ids in owners_by_months.items():
        # The cascade reads the purged rows first; not their state blobs.
        _, deleted = (
            ConversationAggregate.objects.filter(
                owner_id__in=owner_ids,
                deleted_at__lte=months_before(now, owner_months),
            )
            .only("pk")
            .delete()
        )
        total += deleted.get(ConversationAggregate._meta.label, 0)
    return total
