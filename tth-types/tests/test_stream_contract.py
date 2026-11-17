"""The streaming contract's checks fail for each way an adapter can break it."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    HarnessEvent,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    TurnCompletedPayload,
)
from tth_types.stream_contract import assert_secret_unpublished, assert_streamed, streamed_items

TURN = uuid4()
PIECES = ("Hel", "lo")


def _message(
    deltas: tuple[str, ...], completed: str | None, *, message_id: UUID | None = None
) -> list[HarnessEvent]:
    message_id = message_id or uuid4()
    events: list[HarnessEvent] = [
        AssistantMessageStartedPayload(turn_id=TURN, message_id=message_id)
    ]
    events += [
        AssistantMessageDeltaPayload(turn_id=TURN, message_id=message_id, sequence=n, text=text)
        for n, text in enumerate(deltas, start=1)
    ]
    if completed is not None:
        events.append(
            AssistantMessageCompletedPayload(turn_id=TURN, message_id=message_id, text=completed)
        )
    return events


def _reasoning(deltas: tuple[str, ...], completed: str) -> list[HarnessEvent]:
    reasoning_id = uuid4()
    return [
        ReasoningStartedPayload(turn_id=TURN, reasoning_id=reasoning_id),
        *(
            ReasoningDeltaPayload(turn_id=TURN, reasoning_id=reasoning_id, text=text)
            for text in deltas
        ),
        ReasoningCompletedPayload(turn_id=TURN, reasoning_id=reasoning_id, text=completed),
    ]


def test_a_stream_that_keeps_the_contract_passes() -> None:
    events = [
        *_reasoning(("think", "ing"), "thinking"),
        *_message(PIECES, "Hello"),
        TurnCompletedPayload(turn_id=TURN),
    ]
    assert assert_streamed(events, "message", PIECES).deltas == ["Hel", "lo"]
    assert assert_streamed(events, "reasoning", ("think", "ing")).completed == "thinking"
    assert_secret_unpublished(events, "SECRET")


@pytest.mark.parametrize(
    ("events", "fault"),
    [
        (_message(("Hello",), "Hello"), "as 1 delta"),
        (_message((), "Hello"), "as 0 delta"),
        (_message(PIECES, None), "never completed"),
        (_message(PIECES, "Hello, again"), "append to 'Hello'"),
        (_message(("Hel", "lo", "Hello"), "Hello"), "append to 'HelloHello'"),
        (_message(("Hel", "p!"), "Help!"), "completed as 'Help!'"),
        (_message(PIECES, "Hello") + _message(PIECES, "Hello"), "the events carry 2"),
        ([], "the events carry 0"),
    ],
)
def test_text_that_is_not_streamed_once_fails(events: list[HarnessEvent], fault: str) -> None:
    with pytest.raises(AssertionError, match=fault):
        assert_streamed(events, "message", PIECES)


def test_a_single_native_piece_cannot_show_streaming() -> None:
    with pytest.raises(AssertionError, match="more than one native piece"):
        assert_streamed(_message(("Hello",), "Hello"), "message", ("Hello",))


def test_an_item_s_events_must_keep_its_life_in_order() -> None:
    message_id = uuid4()
    whole = _message(PIECES, "Hello", message_id=message_id)
    started, first, second, completed = whole
    with pytest.raises(AssertionError, match="started twice"):
        streamed_items([started, started], "message")
    with pytest.raises(AssertionError, match="delta before it started"):
        streamed_items([first], "message")
    with pytest.raises(AssertionError, match="delta after it completed"):
        streamed_items([started, first, completed, second], "message")
    with pytest.raises(AssertionError, match="completed after it completed"):
        streamed_items([*whole, completed], "message")
    with pytest.raises(AssertionError, match="delta sequence 1 after 2"):
        streamed_items([started, second, first], "message")
    empty = AssistantMessageDeltaPayload(turn_id=TURN, message_id=message_id, sequence=3, text="")
    with pytest.raises(AssertionError, match="an empty delta"):
        streamed_items([started, empty], "message")


@pytest.mark.parametrize(
    "events",
    [
        _message(("key SEC", "RET set"), "key *** set"),
        _message(("key SECRET", " set"), "key SECRET set"),
        _message(("key ***", " set"), "key SECRET set"),
        _reasoning(("it is SEC", "RET"), "it is ***"),
        # Redacted, but the deltas no longer append to the completion.
        _message(("key *", " set"), "key *** set"),
    ],
)
def test_a_published_secret_fails_however_it_was_split(events: list[HarnessEvent]) -> None:
    with pytest.raises(AssertionError):
        assert_secret_unpublished(events, "SECRET")
