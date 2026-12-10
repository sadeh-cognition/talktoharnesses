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
from talktoharnesses.application.persistence import DryRunCounts, PruneResult
from talktoharnesses.application.retention import (
    DEFAULT_RETENTION_MONTHS,
    classify_history_eligibility,
    months_before,
)
from talktoharnesses.domain.enums import (
    TERMINAL_TURN_STATUSES,
    ActivityStatus,
    ConversationStatus,
    TurnStatus,
)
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


_BLOCKED_HISTORY_STATUSES = (
    ConversationStatus.RUNNING.value,
    ConversationStatus.BACKGROUND_ACTIVE.value,
)
_IDLE_HISTORY_STATUSES = (
    ConversationStatus.IDLE.value,
    ConversationStatus.ARCHIVED.value,
)


def _has_running_activity() -> models.Exists:
    return models.Exists(
        ActivityRecord.objects.filter(
            conversation_id=models.OuterRef("conversation_id"),
            status=ActivityStatus.RUNNING.value,
        )
    )


def _has_expired_terminal_turn(cutoff: datetime | models.OuterRef) -> models.Exists:
    return models.Exists(
        TurnRecord.objects.filter(
            conversation_id=models.OuterRef("conversation_id"),
            status__in=[status.value for status in TERMINAL_TURN_STATUSES],
            completed_at__lte=cutoff,
        )
    )


def _has_expired_waiting_turn(cutoff: datetime | models.OuterRef) -> models.Exists:
    return models.Exists(
        TurnRecord.objects.filter(
            conversation_id=models.OuterRef("conversation_id"),
            status=TurnStatus.WAITING.value,
        )
        .annotate(began=Coalesce("started_at", "created_at"))
        .filter(began__lte=cutoff)
    )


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


def _aggregate_history_preview(
    base_qs: models.QuerySet[ConversationAggregate],
    cutoff: datetime | models.OuterRef,
) -> tuple[int, int, int]:
    """Count ``(history_conversations, terminal_turns, waiting_turns)`` in SQL
    without reading ``ConversationAggregate.state`` blobs."""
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
    eligible = (
        base_qs.filter(
            deleted_at__isnull=True,
            retention_exempt=False,
            harness_kind__isnull=False,
        )
        .exclude(_has_running_activity())
        .filter(
            (models.Q(status__in=_IDLE_HISTORY_STATUSES) & _has_expired_terminal_turn(cutoff))
            | (
                models.Q(status=ConversationStatus.WAITING.value)
                & _has_expired_waiting_turn(cutoff)
            )
        )
        .annotate(
            expired_turns=expired_terminal_count,
            waiting_count=models.Case(
                models.When(status=ConversationStatus.WAITING.value, then=models.Value(1)),
                default=models.Value(0),
                output_field=models.IntegerField(),
            ),
        )
        .aggregate(
            history_conversations=models.Count("conversation_id"),
            terminal_turns=Coalesce(models.Sum("expired_turns"), models.Value(0)),
            waiting_turns=Coalesce(models.Sum("waiting_count"), models.Value(0)),
        )
    )
    return (
        int(eligible["history_conversations"] or 0),
        int(eligible["terminal_turns"] or 0),
        int(eligible["waiting_turns"] or 0),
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
    # ``soft_delete_purge_eligible``, on the column the aggregate keeps.
    soft_deleted = ConversationAggregate.objects.filter(
        owner_id=owner_id, deleted_at__lte=cutoff
    ).count()
    history_conversations, terminal_turns, waiting_turns = _aggregate_history_preview(
        ConversationAggregate.objects.filter(owner_id=owner_id),
        cutoff,
    )
    return RetentionPreviewProjection(
        cutoff=cutoff,
        soft_deleted_conversations=soft_deleted,
        history_conversations=history_conversations,
        terminal_turns=terminal_turns,
        waiting_turns=waiting_turns,
    )


def _owner_policy_buckets(
    now: datetime,
) -> tuple[
    datetime,
    list[tuple[int, datetime]],
    models.QuerySet[RetentionPolicyRecord] | None,
]:
    """Read distinct non-default retention lengths and return ``(default_cutoff,
    custom_cutoffs, outer_policies_qs)``.

    When every owner uses the default retention length, ``custom_cutoffs`` is
    empty and ``outer_policies_qs`` is ``None`` so callers avoid policy joins.
    """
    custom_months = list(
        RetentionPolicyRecord.objects.exclude(months=DEFAULT_RETENTION_MONTHS)
        .values_list("months", flat=True)
        .order_by("months")
        .distinct()
    )
    default_cutoff = months_before(now, DEFAULT_RETENTION_MONTHS)
    if not custom_months:
        return default_cutoff, [], None
    policies = RetentionPolicyRecord.objects.filter(owner_id=models.OuterRef("owner_id"))
    return (
        default_cutoff,
        [(months, months_before(now, months)) for months in custom_months],
        policies,
    )


def preview_all_retention(*, now: datetime) -> DryRunCounts:
    """Aggregate eligible retention counts across all owners in 3 SQL queries."""
    default_cutoff, custom_cutoffs, policies = _owner_policy_buckets(now)
    if policies is None:
        soft_deleted = ConversationAggregate.objects.filter(deleted_at__lte=default_cutoff).count()
        history, terminal, waiting = _aggregate_history_preview(
            ConversationAggregate.objects.all(), default_cutoff
        )
        return DryRunCounts(
            soft_deleted_conversations=soft_deleted,
            history_conversations=history,
            terminal_turns=terminal,
            waiting_turns=waiting,
        )

    soft_deleted_predicate = ~models.Q(
        models.Exists(policies.exclude(months=DEFAULT_RETENTION_MONTHS))
    ) & models.Q(deleted_at__lte=default_cutoff)
    cutoff_whens: list[models.When] = []
    for months, cutoff in custom_cutoffs:
        owner_has_months = models.Q(models.Exists(policies.filter(months=months)))
        soft_deleted_predicate |= owner_has_months & models.Q(deleted_at__lte=cutoff)
        cutoff_whens.append(models.When(owner_has_months, then=models.Value(cutoff)))

    soft_deleted = ConversationAggregate.objects.filter(soft_deleted_predicate).count()
    history, terminal, waiting = _aggregate_history_preview(
        ConversationAggregate.objects.annotate(
            owner_cutoff=models.Case(
                *cutoff_whens,
                default=models.Value(default_cutoff),
                output_field=models.DateTimeField(),
            )
        ),
        models.OuterRef("owner_cutoff"),
    )
    return DryRunCounts(
        soft_deleted_conversations=soft_deleted,
        history_conversations=history,
        terminal_turns=terminal,
        waiting_turns=waiting,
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
    default_cutoff, custom_cutoffs, policies = _owner_policy_buckets(now)
    if policies is None:
        return [
            (conversation_id, default_cutoff)
            for conversation_id in ConversationAggregate.objects.filter(
                _holds_expired_history(default_cutoff),
                deleted_at__isnull=True,
                retention_exempt=False,
                harness_kind__isnull=False,
            )
            .exclude(status__in=_BLOCKED_HISTORY_STATUSES)
            .exclude(_has_running_activity())
            .order_by("conversation_id")
            .values_list("conversation_id", flat=True)
        ]
    cutoffs = {DEFAULT_RETENTION_MONTHS: default_cutoff}
    predicate = ~models.Q(
        models.Exists(policies.exclude(months=DEFAULT_RETENTION_MONTHS))
    ) & _holds_expired_history(default_cutoff)
    for months, cutoff in custom_cutoffs:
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
            harness_kind__isnull=False,
        )
        .exclude(status__in=_BLOCKED_HISTORY_STATUSES)
        .exclude(_has_running_activity())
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
