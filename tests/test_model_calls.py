"""What a turn's harness sent its model on each call, as TTH stores and serves it (Django)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from tth_types.model_calls import (
    ModelCall,
    ModelCallUsage,
    PromptSection,
    PromptSectionKind,
    RecordedModelCalls,
    TurnModelCallsCapture,
    TurnModelCallsReport,
    TurnModelCallsStatus,
    section_digest,
)

from talktoharnesses.application.model_calls import NOT_CAPTURED_REASON, RUNNING_REASON
from talktoharnesses.django.models import (
    ConversationAggregate,
    ModelCallRecord,
    PromptSectionRecord,
    TurnModelCallsRecord,
    TurnRecord,
)
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain import (
    DomainError,
    ErrorCode,
    HarnessConfiguration,
    HarnessKind,
    TurnStatus,
    new_conversation_state,
)
from talktoharnesses.domain.models import ConversationHarnessBinding

_T0 = datetime(2026, 11, 19, 9, 0, 0, tzinfo=UTC)
_order = iter(range(1, 1_000_000))


def _conversation(persistence: DjangoPersistence, owner: str = "owner") -> UUID:
    conversation_id = uuid4()
    binding = ConversationHarnessBinding(
        conversation_id=conversation_id,
        kind=HarnessKind.CODEX,
        configuration=HarnessConfiguration(kind=HarnessKind.CODEX, working_directory="/tmp"),
        created_at=_T0,
    )
    state = new_conversation_state(
        owner_id=owner, now=_T0, binding=binding, conversation_id=conversation_id
    )
    persistence._save_snapshot(state)
    return conversation_id


def _turn(conversation_id: UUID, status: TurnStatus = TurnStatus.COMPLETED) -> UUID:
    turn_id = uuid4()
    TurnRecord.objects.create(
        turn_id=turn_id,
        conversation_id=conversation_id,
        status=status.value,
        created_at=_T0,
        order_index=next(_order),
    )
    return turn_id


def _section(kind: PromptSectionKind, text: str, role: str | None = None) -> PromptSection:
    return PromptSection(
        digest=section_digest(kind, role, text),
        kind=kind,
        role=role,
        title=kind.value.title(),
        text=text,
    )


BASE = _section(PromptSectionKind.INSTRUCTIONS, "You are a coding agent.", "developer")
TOOLS = _section(PromptSectionKind.TOOLS, '[{"name": "shell"}]', "developer")
ASK_1 = _section(PromptSectionKind.MESSAGE, "What is AGE-145 about?", "user")
CALL_1 = _section(PromptSectionKind.TOOL_CALL, '{"name": "shell", "input": "cat"}')
OUTPUT_1 = _section(PromptSectionKind.TOOL_OUTPUT, "a token count column", "tool")
ANSWER_1 = _section(PromptSectionKind.MESSAGE, "A token count column.", "assistant")
ASK_2 = _section(PromptSectionKind.MESSAGE, "And AGE-146?", "user")


def _capture(
    turn_id: UUID, *calls: tuple[PromptSection, ...], unrecorded: tuple[PromptSectionKind, ...] = ()
) -> TurnModelCallsReport:
    sections: dict[str, PromptSection] = {}
    for call in calls:
        for section in call:
            sections.setdefault(section.digest, section)
    return TurnModelCallsReport(
        status=TurnModelCallsStatus.RECORDED,
        capture=TurnModelCallsCapture(
            turn_id=turn_id,
            calls=tuple(
                ModelCall(
                    index=index,
                    response_id=f"resp_{index}",
                    model="gpt-6.2",
                    sent_at=_T0 + timedelta(seconds=index),
                    completed_at=_T0 + timedelta(seconds=index, milliseconds=500),
                    input=tuple(section.digest for section in call),
                    usage=ModelCallUsage(
                        input_tokens=1000 * (index + 1),
                        cached_input_tokens=900 * index,
                        output_tokens=50,
                        reasoning_output_tokens=0,
                        total_tokens=1000 * (index + 1) + 50,
                    ),
                )
                for index, call in enumerate(calls)
            ),
            sections=tuple(sections.values()),
            unrecorded=unrecorded,
        ),
    )


def _record(
    persistence: DjangoPersistence,
    conversation_id: UUID,
    turn_id: UUID,
    report: TurnModelCallsReport,
) -> None:
    persistence._record_turn_model_calls(conversation_id, turn_id, report, now=_T0)


def _recorded(
    persistence: DjangoPersistence, conversation_id: UUID, turn_id: UUID
) -> RecordedModelCalls:
    served = persistence._get_turn_model_calls(conversation_id, "owner", turn_id)
    assert served.status is TurnModelCallsStatus.RECORDED
    assert served.capture is not None
    return served.capture


@pytest.mark.django_db(transaction=True)
def test_recorded_calls_serve_each_section_once_with_the_call_that_sent_it_first() -> None:
    persistence = DjangoPersistence()
    conversation_id = _conversation(persistence)
    first, second = _turn(conversation_id), _turn(conversation_id)
    _record(
        persistence,
        conversation_id,
        first,
        _capture(
            first,
            (BASE, TOOLS, ASK_1),
            (BASE, TOOLS, ASK_1, CALL_1, OUTPUT_1),
            unrecorded=(PromptSectionKind.OTHER,),
        ),
    )
    _record(
        persistence,
        conversation_id,
        second,
        _capture(second, (BASE, TOOLS, ASK_1, CALL_1, OUTPUT_1, ANSWER_1, ASK_2)),
    )

    turn_1 = _recorded(persistence, conversation_id, first)
    assert turn_1.unrecorded == (PromptSectionKind.OTHER,)
    assert [call.index for call in turn_1.calls] == [0, 1]
    assert turn_1.calls[1].input == tuple(s.digest for s in (BASE, TOOLS, ASK_1, CALL_1, OUTPUT_1))
    assert turn_1.calls[1].usage == ModelCallUsage(
        input_tokens=2000,
        cached_input_tokens=900,
        output_tokens=50,
        reasoning_output_tokens=0,
        total_tokens=2050,
    )
    assert turn_1.calls[0].response_id == "resp_0"
    assert turn_1.calls[0].sent_at == _T0
    assert [(s.digest, s.first_turn_id, s.first_call_index) for s in turn_1.sections] == [
        (BASE.digest, first, 0),
        (TOOLS.digest, first, 0),
        (ASK_1.digest, first, 0),
        (CALL_1.digest, first, 1),
        (OUTPUT_1.digest, first, 1),
    ]
    assert turn_1.sections[0].characters == len(BASE.text)
    # The texts are read one call at a time, once each in the order sent.
    texts = persistence._get_model_call_sections(conversation_id, "owner", first, 1)
    assert texts.sections == (BASE, TOOLS, ASK_1, CALL_1, OUTPUT_1)
    with pytest.raises(DomainError) as raised:
        persistence._get_model_call_sections(conversation_id, "owner", first, 2)
    assert raised.value.code is ErrorCode.NOT_FOUND

    # The second turn repeats the first turn's sections: they keep its call.
    turn_2 = _recorded(persistence, conversation_id, second)
    firsts = {s.digest: (s.first_turn_id, s.first_call_index) for s in turn_2.sections}
    assert [s.digest for s in turn_2.sections] == list(turn_2.calls[0].input)
    assert firsts[BASE.digest] == (first, 0)
    assert firsts[OUTPUT_1.digest] == (first, 1)
    assert firsts[ANSWER_1.digest] == (second, 0)
    assert firsts[ASK_2.digest] == (second, 0)
    # Each section's text is stored once for the conversation.
    assert PromptSectionRecord.objects.filter(conversation_id=conversation_id).count() == 7


@pytest.mark.django_db(transaction=True)
def test_a_capture_stored_out_of_order_moves_shared_sections_to_the_earlier_turn() -> None:
    persistence = DjangoPersistence()
    conversation_id = _conversation(persistence)
    first, second = _turn(conversation_id), _turn(conversation_id)
    _record(persistence, conversation_id, second, _capture(second, (BASE, ASK_1, ASK_2)))
    _record(persistence, conversation_id, first, _capture(first, (BASE, ASK_1)))

    turn_2 = _recorded(persistence, conversation_id, second)
    firsts = {s.digest: s.first_turn_id for s in turn_2.sections}
    assert firsts == {BASE.digest: first, ASK_1.digest: first, ASK_2.digest: second}


@pytest.mark.django_db(transaction=True)
def test_recording_a_turn_again_replaces_its_calls() -> None:
    persistence = DjangoPersistence()
    conversation_id = _conversation(persistence)
    turn_id = _turn(conversation_id)
    _record(persistence, conversation_id, turn_id, _capture(turn_id, (BASE,), (BASE, ASK_1)))
    _record(persistence, conversation_id, turn_id, _capture(turn_id, (BASE, ASK_2)))

    served = _recorded(persistence, conversation_id, turn_id)
    assert [call.input for call in served.calls] == [(BASE.digest, ASK_2.digest)]
    assert ModelCallRecord.objects.filter(turn_id=turn_id).count() == 1


@pytest.mark.django_db(transaction=True)
def test_not_recorded_unavailable_running_and_uncaptured_turns() -> None:
    persistence = DjangoPersistence()
    conversation_id = _conversation(persistence)
    not_read, failed, uncaptured = (_turn(conversation_id) for _ in range(3))
    running = _turn(conversation_id, TurnStatus.RUNNING)
    _record(
        persistence,
        conversation_id,
        not_read,
        TurnModelCallsReport(status=TurnModelCallsStatus.NOT_RECORDED, reason="not read"),
    )
    _record(
        persistence,
        conversation_id,
        failed,
        TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason="gone"),
    )

    def served(turn_id: UUID) -> tuple[TurnModelCallsStatus, str | None]:
        calls = persistence._get_turn_model_calls(conversation_id, "owner", turn_id)
        assert calls.turn_id == turn_id
        assert calls.capture is None
        return calls.status, calls.reason

    assert served(not_read) == (TurnModelCallsStatus.NOT_RECORDED, "not read")
    assert served(failed) == (TurnModelCallsStatus.UNAVAILABLE, "gone")
    assert served(uncaptured) == (TurnModelCallsStatus.UNAVAILABLE, NOT_CAPTURED_REASON)
    assert served(running) == (TurnModelCallsStatus.UNAVAILABLE, RUNNING_REASON)


@pytest.mark.django_db(transaction=True)
def test_unknown_conversation_turn_or_owner_is_not_found() -> None:
    persistence = DjangoPersistence()
    conversation_id = _conversation(persistence)
    other = _conversation(persistence)
    turn_id = _turn(conversation_id)
    for cid, owner, tid in (
        (uuid4(), "owner", turn_id),
        (conversation_id, "intruder", turn_id),
        (conversation_id, "owner", uuid4()),
        (other, "owner", turn_id),
    ):
        with pytest.raises(DomainError) as raised:
            persistence._get_turn_model_calls(cid, owner, tid)
        assert raised.value.code is ErrorCode.NOT_FOUND
        with pytest.raises(DomainError) as raised:
            persistence._get_model_call_sections(cid, owner, tid, 0)
        assert raised.value.code is ErrorCode.NOT_FOUND


@pytest.mark.django_db(transaction=True)
def test_recording_a_turn_no_longer_stored_is_ignored() -> None:
    persistence = DjangoPersistence()
    conversation_id = _conversation(persistence)
    gone = uuid4()
    _record(persistence, conversation_id, gone, _capture(gone, (BASE,)))
    assert not TurnModelCallsRecord.objects.exists()
    assert not PromptSectionRecord.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_pruned_turns_take_their_calls_and_hand_their_sections_on() -> None:
    persistence = DjangoPersistence()
    conversation_id = _conversation(persistence)
    first, second = _turn(conversation_id), _turn(conversation_id)
    _record(persistence, conversation_id, first, _capture(first, (BASE, ASK_1), (BASE, CALL_1)))
    _record(persistence, conversation_id, second, _capture(second, (BASE, CALL_1, ASK_2)))
    state = persistence._get_worker_snapshot(conversation_id)

    from talktoharnesses.django import retention_store

    retention_store.delete_turn_history(conversation_id, state, {first})

    assert not ModelCallRecord.objects.filter(turn_id=first).exists()
    assert not TurnModelCallsRecord.objects.filter(turn_id=first).exists()
    # ASK_1 was sent by the pruned turn alone; BASE and CALL_1 move on.
    assert set(
        PromptSectionRecord.objects.filter(conversation_id=conversation_id).values_list(
            "digest", flat=True
        )
    ) == {BASE.digest, CALL_1.digest, ASK_2.digest}
    served = _recorded(persistence, conversation_id, second)
    assert {(s.first_turn_id, s.first_call_index) for s in served.sections} == {(second, 0)}


@pytest.mark.django_db(transaction=True)
def test_deleting_the_conversation_removes_its_model_calls() -> None:
    persistence = DjangoPersistence()
    conversation_id = _conversation(persistence)
    turn_id = _turn(conversation_id)
    _record(persistence, conversation_id, turn_id, _capture(turn_id, (BASE, ASK_1)))

    ConversationAggregate.objects.filter(conversation_id=conversation_id).delete()

    assert not TurnModelCallsRecord.objects.exists()
    assert not ModelCallRecord.objects.exists()
    assert not PromptSectionRecord.objects.exists()
