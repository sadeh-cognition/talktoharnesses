"""Direct materialize_projections coverage for event projection branches."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.test.utils import CaptureQueriesContext
from tests.phase8_fixtures import NOW, idle_state

from talktoharnesses.application.handoff import HandoffDocument
from talktoharnesses.django.materialize import materialize_projections
from talktoharnesses.django.models import (
    ConversationBindingRecord,
    MessageRecord,
    PlanRecord,
    ReasoningRecord,
    SearchDocument,
    ToolRecord,
    TurnRecord,
    UsageRecordRow,
)
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain import append_events, start_turn, submit_turn
from talktoharnesses.domain.enums import ToolOutcome, TurnStatus
from talktoharnesses.domain.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    ConversationEvent,
    CostUpdatedPayload,
    EventPayload,
    PlanCreatedPayload,
    PlanUpdatedPayload,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolOutputDeltaPayload,
    ToolRequestedPayload,
    TranscriptImportedPayload,
    TurnCancelledPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
    TurnOutcomeUnknownPayload,
    UsageUpdatedPayload,
)
from talktoharnesses.domain.models import PlanItem, limit_tool_output_tail
from talktoharnesses.domain.transitions import ConversationState


@pytest.mark.django_db(transaction=True)
def test_materialize_reasoning_tool_plan_and_terminal_branches() -> None:
    now = datetime(2026, 8, 8, tzinfo=UTC)
    persistence = DjangoPersistence()
    state = idle_state()
    async_to_sync(persistence.save_snapshot)(state)
    cid = state.conversation.id
    turn_id = uuid4()
    message_id = uuid4()
    reasoning_id = uuid4()
    tool_id = uuid4()
    plan_id = uuid4()

    seq = 1

    def ev(type_: str, payload: object) -> ConversationEvent:
        nonlocal seq
        event = ConversationEvent(
            conversation_id=cid,
            sequence=seq,
            timestamp=now,
            type=type_,
            payload=payload,  # type: ignore[arg-type]
        )
        seq += 1
        return event

    events = (
        ev(
            "assistant_message_started",
            AssistantMessageStartedPayload(turn_id=turn_id, message_id=message_id),
        ),
        ev(
            "assistant_message_delta",
            AssistantMessageDeltaPayload(
                turn_id=turn_id, message_id=message_id, sequence=1, text="hi"
            ),
        ),
        ev(
            "assistant_message_completed",
            AssistantMessageCompletedPayload(turn_id=turn_id, message_id=message_id, text="hi"),
        ),
        ev(
            "reasoning_started",
            ReasoningStartedPayload(turn_id=turn_id, reasoning_id=reasoning_id),
        ),
        ev(
            "reasoning_delta",
            ReasoningDeltaPayload(turn_id=turn_id, reasoning_id=reasoning_id, text="think"),
        ),
        ev(
            "reasoning_completed",
            ReasoningCompletedPayload(turn_id=turn_id, reasoning_id=reasoning_id, text="think"),
        ),
        ev(
            "tool_requested",
            ToolRequestedPayload(turn_id=turn_id, tool_id=tool_id, tool_name="shell", arguments={}),
        ),
        ev(
            "tool_output_delta",
            ToolOutputDeltaPayload(turn_id=turn_id, tool_id=tool_id, sequence=1, text="out"),
        ),
        ev(
            "tool_completed",
            ToolCompletedPayload(
                turn_id=turn_id,
                tool_id=tool_id,
                tool_name="shell",
                outcome=ToolOutcome.SUCCESS,
                output_tail="out",
            ),
        ),
        ev(
            "tool_failed",
            ToolFailedPayload(turn_id=turn_id, tool_id=uuid4(), tool_name="shell", message="boom"),
        ),
        ev(
            "plan_created",
            PlanCreatedPayload(
                turn_id=turn_id,
                plan_id=plan_id,
                items=(PlanItem(id="1", title="a"),),
            ),
        ),
        ev(
            "plan_updated",
            PlanUpdatedPayload(
                turn_id=turn_id,
                plan_id=plan_id,
                items=(PlanItem(id="1", title="b"),),
            ),
        ),
        ev(
            "turn_interrupted",
            TurnInterruptedPayload(turn_id=turn_id, reason="cancelled"),
        ),
    )
    materialize_projections(state, events)
    assert MessageRecord.objects.filter(message_id=message_id).exists()
    assert ReasoningRecord.objects.filter(reasoning_id=reasoning_id).exists()
    assert ToolRecord.objects.filter(tool_id=tool_id).exists()
    assert PlanRecord.objects.filter(plan_id=plan_id).exists()

    for payload, expected in (
        (
            TurnFailedPayload(turn_id=uuid4(), error_code="x", message="fail"),
            TurnStatus.FAILED,
        ),
        (
            TurnOutcomeUnknownPayload(turn_id=uuid4(), message="unk"),
            TurnStatus.OUTCOME_UNKNOWN,
        ),
        (TurnCancelledPayload(turn_id=uuid4()), TurnStatus.INTERRUPTED),
        (
            TurnCompletedPayload(
                turn_id=uuid4(), terminal_reason="end_turn", has_assistant_message=False
            ),
            TurnStatus.COMPLETED,
        ),
    ):
        turn = payload.turn_id
        TurnRecord.objects.create(
            turn_id=turn,
            conversation_id=cid,
            status=TurnStatus.RUNNING.value,
            created_at=now,
            started_at=now,
            order_index=seq,
        )
        type_name = {
            TurnFailedPayload: "turn_failed",
            TurnOutcomeUnknownPayload: "turn_outcome_unknown",
            TurnCancelledPayload: "turn_cancelled",
            TurnCompletedPayload: "turn_completed",
        }[type(payload)]
        materialize_projections(
            state,
            (
                ConversationEvent(
                    conversation_id=cid,
                    sequence=seq,
                    timestamp=now,
                    type=type_name,
                    payload=payload,
                ),
            ),
        )
        seq += 1
        row = TurnRecord.objects.get(turn_id=turn)
        assert row.status == expected.value


@pytest.mark.django_db(transaction=True)
def test_materialize_usage_preserves_cost_currency() -> None:
    now = datetime(2026, 8, 19, tzinfo=UTC)
    persistence = DjangoPersistence()
    state = idle_state()
    async_to_sync(persistence.save_snapshot)(state)
    conversation_id = state.conversation.id
    turn_id = uuid4()
    events = (
        ConversationEvent(
            conversation_id=conversation_id,
            sequence=1,
            timestamp=now,
            type="usage_updated",
            payload=UsageUpdatedPayload(
                turn_id=turn_id,
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                cached_input_tokens=2,
            ),
        ),
        ConversationEvent(
            conversation_id=conversation_id,
            sequence=2,
            timestamp=now,
            type="cost_updated",
            payload=CostUpdatedPayload(
                turn_id=turn_id,
                cost="0.0123",
                currency="USD",
            ),
        ),
    )

    with CaptureQueriesContext(connection) as queries:
        materialize_projections(state, events)

    usage = UsageRecordRow.objects.get(turn_id=turn_id)
    assert usage.input_tokens == 10
    assert usage.cached_input_tokens == 2
    assert usage.cost == "0.0123"
    assert usage.currency == "USD"
    # Each event is one upsert: no savepoint and no locking read first.
    usage_statements = [
        query["sql"]
        for query in queries.captured_queries
        if "talktoharnesses_usage" in query["sql"]
    ]
    assert len(usage_statements) == 2
    assert all(sql.lstrip().upper().startswith("INSERT") for sql in usage_statements)
    assert not [q for q in queries.captured_queries if q["sql"].upper().startswith("SAVEPOINT")]

    # A later token update leaves the cost it does not carry as it was.
    later = events[0].model_copy(
        update={
            "sequence": 3,
            "payload": UsageUpdatedPayload(
                turn_id=turn_id,
                input_tokens=20,
                output_tokens=9,
                total_tokens=29,
                cached_input_tokens=4,
            ),
        }
    )
    materialize_projections(state, (later,))
    usage = UsageRecordRow.objects.get(turn_id=turn_id)
    assert (usage.input_tokens, usage.total_tokens) == (20, 29)
    assert (usage.cost, usage.currency) == ("0.0123", "USD")


def _running_turn(
    persistence: DjangoPersistence,
) -> tuple[ConversationState, UUID]:
    """A saved conversation whose committed turn is running."""
    state = idle_state()
    async_to_sync(persistence.save_snapshot)(state)
    queued = submit_turn(state, prompt="stream please", idempotency_key="k", now=NOW)
    assert queued.command is not None
    async_to_sync(persistence.accept_command)(queued.command)
    running = start_turn(queued.state, now=NOW)
    assert running.state.active_turn is not None
    async_to_sync(persistence.commit_event_batch)(
        state.conversation.id,
        state.conversation.version,
        running.state,
        (*queued.events, *running.events),
    )
    return running.state, running.state.active_turn.id


def _commit(
    persistence: DjangoPersistence, state: ConversationState, payloads: list[EventPayload]
) -> ConversationState:
    current, events = append_events(state, NOW, payloads)
    async_to_sync(persistence.commit_event_batch)(
        state.conversation.id, state.conversation.version, current, events
    )
    return current


@pytest.mark.django_db(transaction=True)
def test_deltas_append_in_order_across_and_within_commits() -> None:
    persistence = DjangoPersistence()
    state, turn_id = _running_turn(persistence)
    message_id, reasoning_id, tool_id = uuid4(), uuid4(), uuid4()

    state = _commit(
        persistence,
        state,
        [
            AssistantMessageStartedPayload(turn_id=turn_id, message_id=message_id),
            AssistantMessageDeltaPayload(
                turn_id=turn_id, message_id=message_id, sequence=1, text="a"
            ),
            ReasoningStartedPayload(turn_id=turn_id, reasoning_id=reasoning_id),
            ReasoningDeltaPayload(turn_id=turn_id, reasoning_id=reasoning_id, text="x"),
            AssistantMessageDeltaPayload(
                turn_id=turn_id, message_id=message_id, sequence=2, text="b"
            ),
            ToolRequestedPayload(turn_id=turn_id, tool_id=tool_id, tool_name="shell", arguments={}),
        ],
    )
    state = _commit(
        persistence,
        state,
        [
            AssistantMessageDeltaPayload(
                turn_id=turn_id, message_id=message_id, sequence=3, text="c"
            ),
            ReasoningDeltaPayload(turn_id=turn_id, reasoning_id=reasoning_id, text="y"),
        ],
    )
    message = MessageRecord.objects.get(message_id=message_id)
    assert (message.text, message.sequence) == ("abc", 3)
    assert ReasoningRecord.objects.get(reasoning_id=reasoning_id).text == "xy"

    # A completion after deltas in the same batch replaces the streamed text.
    _commit(
        persistence,
        state,
        [
            AssistantMessageDeltaPayload(
                turn_id=turn_id, message_id=message_id, sequence=4, text="d"
            ),
            AssistantMessageCompletedPayload(turn_id=turn_id, message_id=message_id, text="final"),
        ],
    )
    message = MessageRecord.objects.get(message_id=message_id)
    assert (message.text, message.completed) == ("final", True)


@pytest.mark.django_db(transaction=True)
def test_tool_output_tail_matches_tail_of_whole_output() -> None:
    persistence = DjangoPersistence()
    state, turn_id = _running_turn(persistence)
    tool_id = uuid4()
    state = _commit(
        persistence,
        state,
        [ToolRequestedPayload(turn_id=turn_id, tool_id=tool_id, tool_name="shell", arguments={})],
    )
    # Multi-byte characters put the 2 KiB cut inside a character, across commits.
    chunks = ["é" * 700, "€" * 333, "z", "😀" * 200, "q" * 5, "ü"]
    for sequence, chunk in enumerate(chunks, start=1):
        state = _commit(
            persistence,
            state,
            [
                ToolOutputDeltaPayload(
                    turn_id=turn_id, tool_id=tool_id, sequence=sequence, text=chunk[:1]
                ),
                ToolOutputDeltaPayload(
                    turn_id=turn_id, tool_id=tool_id, sequence=sequence, text=chunk[1:]
                ),
            ],
        )
        whole = "".join(chunks[:sequence])
        tool = ToolRecord.objects.get(tool_id=tool_id)
        assert tool.full_output == whole
        assert tool.output_tail == limit_tool_output_tail(whole)


@pytest.mark.django_db(transaction=True)
def test_streaming_commit_writes_each_row_once_and_leaves_binding_alone() -> None:
    persistence = DjangoPersistence()
    state, turn_id = _running_turn(persistence)
    message_id = uuid4()
    state = _commit(
        persistence,
        state,
        [AssistantMessageStartedPayload(turn_id=turn_id, message_id=message_id)],
    )
    deltas: list[EventPayload] = [
        AssistantMessageDeltaPayload(
            turn_id=turn_id, message_id=message_id, sequence=index, text=f"{index} "
        )
        for index in range(1, 21)
    ]

    with CaptureQueriesContext(connection) as queries:
        _commit(persistence, state, deltas)

    statements = [query["sql"] for query in queries.captured_queries]
    assert not [sql for sql in statements if "talktoharnesses_binding" in sql]
    message_statements = [sql for sql in statements if '"talktoharnesses_message"' in sql]
    assert len(message_statements) == 1
    assert message_statements[0].startswith("UPDATE")
    assert MessageRecord.objects.get(message_id=message_id).text == "".join(
        f"{index} " for index in range(1, 21)
    )


@pytest.mark.django_db(transaction=True)
def test_transcript_import_materializes_active_binding() -> None:
    """Imported and forked conversations commit with ``TranscriptImportedPayload``;
    their active binding row must be written so binding history and harness
    deletion guards see it."""
    persistence = DjangoPersistence()
    state, events = append_events(
        idle_state("owner"),
        NOW,
        [TranscriptImportedPayload(turn_count=0, message_count=0, tool_count=0)],
    )
    assert state.binding is not None

    async_to_sync(persistence.commit_transcript_import)(state, HandoffDocument(), events)

    binding_row = ConversationBindingRecord.objects.get(
        conversation_id=state.conversation.id,
        binding_id=state.binding.id,
    )
    assert binding_row.is_active is True
    assert binding_row.kind == state.binding.kind.value


def _search_text(conversation_id: UUID) -> str:
    return SearchDocument.objects.get(conversation_id=conversation_id).normalized_text


@pytest.mark.django_db(transaction=True)
def test_a_running_turns_text_is_indexed_when_the_turn_ends() -> None:
    persistence = DjangoPersistence()
    state, turn_id = _running_turn(persistence)
    cid = state.conversation.id
    message_id, tool_id = uuid4(), uuid4()

    with CaptureQueriesContext(connection) as queries:
        state = _commit(
            persistence,
            state,
            [
                AssistantMessageStartedPayload(turn_id=turn_id, message_id=message_id),
                AssistantMessageCompletedPayload(
                    turn_id=turn_id, message_id=message_id, text="zebracrossing"
                ),
                ToolRequestedPayload(
                    turn_id=turn_id, tool_id=tool_id, tool_name="shell", arguments={}
                ),
            ],
        )
    # Mid-turn completions leave the search document for the turn's end.
    assert not [q for q in queries.captured_queries if "search_document" in q["sql"]]
    assert "zebracrossing" not in _search_text(cid)
    assert "stream please" in _search_text(cid)

    with CaptureQueriesContext(connection) as end_queries:
        _commit(persistence, state, [TurnCompletedPayload(turn_id=turn_id)])
    assert "zebracrossing" in _search_text(cid)
    # Turn completion rebuilds search without re-deriving title from user messages.
    assert not [
        q
        for q in end_queries.captured_queries
        if "talktoharnesses_message" in q["sql"] and "JOIN" in q["sql"].upper()
    ]
