"""Reading an ended turn's model calls from its adapter, and keeping them (in memory)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from tests.runtime.memory_persistence import MemoryPersistence
from tth_types.adapter import NOT_READ_REASON, HarnessSession
from tth_types.model_calls import (
    ModelCall,
    PromptSection,
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
    TurnModelCallsStatus,
    section_digest,
)

from talktoharnesses.application.model_calls import (
    NOT_CAPTURED_REASON,
    RUNNING_REASON,
    read_turn_model_calls,
)
from talktoharnesses.domain import ErrorCode, HarnessKind, TurnStatus, new_conversation_state
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.models import Turn
from talktoharnesses.runtime.manager import ManagedRuntime, RuntimeManager

_NOW = datetime(2026, 11, 19, 9, 0, tzinfo=UTC)
_SESSION = HarnessSession(conversation_id=uuid4(), binding_id=uuid4(), kind=HarnessKind.CODEX)


def _section(text: str, role: str | None = "user") -> PromptSection:
    kind = PromptSectionKind.MESSAGE
    return PromptSection(
        digest=section_digest(kind, role, text), kind=kind, role=role, title="User", text=text
    )


def _recorded(turn_id: UUID, *calls: tuple[PromptSection, ...]) -> TurnModelCallsReport:
    sections = {section.digest: section for call in calls for section in call}
    return TurnModelCallsReport(
        status=TurnModelCallsStatus.RECORDED,
        capture=TurnModelCallsCapture(
            turn_id=turn_id,
            calls=tuple(
                ModelCall(index=index, input=tuple(s.digest for s in call))
                for index, call in enumerate(calls)
            ),
            sections=tuple(sections.values()),
        ),
    )


class _Reader:
    def __init__(self, answer: TurnModelCallsReport | BaseException, delay: float = 0) -> None:
        self.answer = answer
        self.delay = delay

    async def turn_model_calls(self, session: HarnessSession, turn_id: UUID) -> Any:
        await asyncio.sleep(self.delay)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


async def test_an_adapter_without_a_reader_is_not_recorded() -> None:
    report = await read_turn_model_calls(object(), _SESSION, uuid4())
    assert report == TurnModelCallsReport(
        status=TurnModelCallsStatus.NOT_RECORDED, reason=NOT_READ_REASON
    )


async def test_a_reader_answer_for_the_turn_is_passed_on() -> None:
    turn_id = uuid4()
    answer = _recorded(turn_id, (_section("hi"),))
    assert await read_turn_model_calls(_Reader(answer), _SESSION, turn_id) == answer


@pytest.mark.parametrize(
    ("answer", "delay"),
    [
        (DomainError(ErrorCode.NOT_FOUND, "session gone"), 0),
        (RuntimeError("split unreachable"), 0),
        (TurnModelCallsReport(status=TurnModelCallsStatus.NOT_RECORDED), 1),  # too slow
    ],
)
async def test_a_failing_or_slow_reader_is_unavailable(
    answer: TurnModelCallsReport | BaseException, delay: float
) -> None:
    report = await read_turn_model_calls(_Reader(answer, delay), _SESSION, uuid4(), timeout=0.05)
    assert report.status is TurnModelCallsStatus.UNAVAILABLE
    assert report.reason


async def test_an_answer_for_another_turn_is_unavailable() -> None:
    other = await read_turn_model_calls(
        _Reader(_recorded(uuid4(), (_section("hi"),))), _SESSION, uuid4()
    )
    assert other.status is TurnModelCallsStatus.UNAVAILABLE


def test_a_capture_comes_only_with_a_recorded_status() -> None:
    turn_id = uuid4()
    capture = _recorded(turn_id, (_section("hi"),)).capture
    with pytest.raises(ValueError):
        TurnModelCallsReport(status=TurnModelCallsStatus.RECORDED)
    with pytest.raises(ValueError):
        TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, capture=capture)
    with pytest.raises(ValueError):
        TurnModelCallsCapture(
            turn_id=turn_id, calls=(ModelCall(index=0, input=("unlisted",)),), sections=()
        )


def _memory_turns(*statuses: TurnStatus) -> tuple[MemoryPersistence, UUID, list[UUID]]:
    persistence = MemoryPersistence()
    state = new_conversation_state(owner_id="owner", now=_NOW)
    persistence.seed(state)
    conversation_id = state.conversation.id
    turn_ids: list[UUID] = []
    for status in statuses:
        turn = Turn(
            id=uuid4(),
            conversation_id=conversation_id,
            status=status,
            created_at=_NOW,
        )
        persistence.turns[conversation_id][turn.id] = turn
        persistence.turn_order[conversation_id].append(turn.id)
        turn_ids.append(turn.id)
    return persistence, conversation_id, turn_ids


async def test_memory_store_keeps_each_section_with_the_first_turn_that_sent_it() -> None:
    persistence, conversation_id, (first, second, running, uncaptured) = _memory_turns(
        TurnStatus.COMPLETED, TurnStatus.FAILED, TurnStatus.RUNNING, TurnStatus.COMPLETED
    )
    base, ask_1, ask_2 = _section("base", "developer"), _section("one"), _section("two")
    # Stored out of order: the first turn's capture still wins the shared section.
    await persistence.record_turn_model_calls(
        conversation_id, second, _recorded(second, (base, ask_1, ask_2)), now=_NOW
    )
    await persistence.record_turn_model_calls(
        conversation_id, first, _recorded(first, (base,), (base, ask_1)), now=_NOW
    )

    served = await persistence.get_turn_model_calls(conversation_id, "owner", second)
    assert served.capture is not None
    assert [
        (s.digest, s.characters, s.first_turn_id, s.first_call_index)
        for s in served.capture.sections
    ] == [
        (base.digest, 4, first, 0),
        (ask_1.digest, 3, first, 1),
        (ask_2.digest, 3, second, 0),
    ]
    texts = await persistence.get_model_call_sections(conversation_id, "owner", second, 0)
    assert texts.sections == (base, ask_1, ask_2)
    with pytest.raises(DomainError):
        await persistence.get_model_call_sections(conversation_id, "owner", second, 1)

    # Pruning the first turn hands its sections on to the second.
    del persistence.turns[conversation_id][first]
    persistence.turn_order[conversation_id].remove(first)
    del persistence.turn_model_calls[first]
    served = await persistence.get_turn_model_calls(conversation_id, "owner", second)
    assert served.capture is not None
    assert {s.first_turn_id for s in served.capture.sections} == {second}
    persistence.turns[conversation_id][first] = Turn(
        id=first, conversation_id=conversation_id, status=TurnStatus.COMPLETED, created_at=_NOW
    )
    persistence.turn_order[conversation_id].insert(0, first)
    running_calls = await persistence.get_turn_model_calls(conversation_id, "owner", running)
    assert running_calls.reason == RUNNING_REASON
    uncaptured_calls = await persistence.get_turn_model_calls(conversation_id, "owner", uncaptured)
    assert uncaptured_calls.reason == NOT_CAPTURED_REASON
    with pytest.raises(DomainError):
        await persistence.get_turn_model_calls(conversation_id, "owner", uuid4())
    with pytest.raises(DomainError):
        await persistence.get_turn_model_calls(conversation_id, "intruder", first)


async def test_closing_a_runtime_waits_briefly_for_reads_of_its_ended_turns() -> None:
    order: list[str] = []

    async def read() -> None:
        await asyncio.sleep(0.05)
        order.append("read")

    class _Adapter:
        async def close(self, session: HarnessSession) -> None:
            order.append("close")

    read_task = asyncio.create_task(read())
    managed = cast(
        ManagedRuntime,
        SimpleNamespace(
            adapter=_Adapter(), session=_SESSION, process=None, model_call_reads={read_task}
        ),
    )
    manager = RuntimeManager(MemoryPersistence(), cast(Any, None))

    await manager._close_live_resources(managed)

    assert order == ["read", "close"]
