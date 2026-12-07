"""Reads that used to take two queries take one, with the same results and errors."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.test.utils import CaptureQueriesContext
from tests.phase8_fixtures import NOW, idle_state

from talktoharnesses.django.models import (
    ConversationAggregate,
    ConversationEventRecord,
    InteractionAnswerRecord,
    TurnRecord,
)
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain import DomainError
from talktoharnesses.domain.enums import ApprovalDecision, ErrorCode, TurnStatus
from talktoharnesses.domain.events import ConversationEvent, InteractionResolvedPayload


@pytest.mark.django_db(transaction=True)
def test_high_water_reads_one_column_and_hides_deleted() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    cid = state.conversation.id
    ConversationAggregate.objects.filter(conversation_id=cid).update(next_event_sequence=8)

    with CaptureQueriesContext(connection) as queries:
        assert async_to_sync(persistence.get_high_water_sequence)(cid, "owner") == 7
    [query] = queries.captured_queries
    assert '."state"' not in query["sql"]

    ConversationAggregate.objects.filter(conversation_id=cid).update(deleted_at=NOW)
    with pytest.raises(DomainError):
        async_to_sync(persistence.get_high_water_sequence)(cid, "owner")
    assert (
        async_to_sync(persistence.get_high_water_sequence)(cid, "owner", include_deleted=True) == 7
    )
    with pytest.raises(DomainError):
        async_to_sync(persistence.get_high_water_sequence)(cid, "intruder", include_deleted=True)


@pytest.mark.django_db(transaction=True)
def test_resolution_event_is_found_through_its_answer_in_one_query() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    cid = state.conversation.id
    interaction_id, unanswered = uuid4(), uuid4()
    event = ConversationEvent(
        conversation_id=cid,
        sequence=5,
        timestamp=datetime(2026, 8, 8, tzinfo=UTC),
        type="interaction_resolved",
        payload=InteractionResolvedPayload(
            interaction_id=interaction_id,
            turn_id=uuid4(),
            decision=ApprovalDecision.DENY,
            answers=None,
            automatic=False,
        ),
    )
    ConversationEventRecord.objects.create(
        event_id=event.event_id,
        conversation_id=cid,
        sequence=5,
        timestamp=event.timestamp,
        type=event.type,
        payload=event.model_dump(mode="json"),
    )
    InteractionAnswerRecord.objects.create(
        interaction_id=interaction_id,
        conversation_id=cid,
        data={"interaction_id": str(interaction_id)},
        resolution_event_sequence=5,
    )
    InteractionAnswerRecord.objects.create(
        interaction_id=unanswered,
        conversation_id=cid,
        data={"interaction_id": str(unanswered)},
        resolution_event_sequence=None,
    )

    with CaptureQueriesContext(connection) as queries:
        found = async_to_sync(persistence.get_interaction_resolution_event)(cid, interaction_id)
    assert found == event
    assert len(queries) == 1

    for missing in (unanswered, uuid4()):
        with pytest.raises(DomainError) as raised:
            async_to_sync(persistence.get_interaction_resolution_event)(cid, missing)
        assert raised.value.message == "interaction resolution event missing"


@pytest.mark.django_db(transaction=True)
def test_turn_status_checks_ownership_in_the_same_query() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    cid = state.conversation.id
    turn_id = uuid4()
    TurnRecord.objects.create(
        turn_id=turn_id,
        conversation_id=cid,
        status=TurnStatus.COMPLETED.value,
        created_at=NOW,
        order_index=1,
    )

    with CaptureQueriesContext(connection) as queries:
        assert persistence._owned_turn_status(cid, "owner", turn_id) is TurnStatus.COMPLETED
    assert len(queries) == 1

    for owner, turn, missing in (
        ("intruder", turn_id, "conversation"),
        ("owner", uuid4(), "turn"),
    ):
        with pytest.raises(DomainError) as raised:
            persistence._owned_turn_status(cid, owner, turn)
        assert raised.value.code is ErrorCode.NOT_FOUND
        assert missing in raised.value.message


@pytest.mark.django_db(transaction=True)
def test_facade_mutation_checks_missing_and_deleted_in_one_select() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    cid = state.conversation.id
    ConversationAggregate.objects.filter(conversation_id=cid).update(deleted_at=NOW)

    for owner, target_id, next_state in (
        ("intruder", cid, state),
        ("owner", uuid4(), state),
        ("owner", cid, state),
    ):
        with CaptureQueriesContext(connection) as queries, pytest.raises(DomainError) as raised:
            async_to_sync(persistence.commit_facade_mutation)(
                target_id, owner, state.conversation.version, next_state, ()
            )
        assert raised.value.code is ErrorCode.NOT_FOUND
        selects = [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].lstrip().upper().startswith("SELECT")
        ]
        assert len(selects) == 1

    # Keeping deleted_at set on an already-deleted row succeeds in one locked SELECT.
    kept_deleted = state.model_copy(
        update={
            "conversation": state.conversation.model_copy(
                update={"version": state.conversation.version + 1, "deleted_at": NOW}
            )
        }
    )
    with CaptureQueriesContext(connection) as queries:
        async_to_sync(persistence.commit_facade_mutation)(
            cid, "owner", state.conversation.version, kept_deleted, ()
        )
    aggregate_selects = [
        query["sql"]
        for query in queries.captured_queries
        if query["sql"].lstrip().upper().startswith("SELECT")
        and '"talktoharnesses_conversation"' in query["sql"]
    ]
    assert len(aggregate_selects) == 1
