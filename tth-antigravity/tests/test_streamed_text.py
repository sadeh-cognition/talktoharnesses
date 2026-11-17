"""The shared streamed text and items (``shared/streamed_text.py``), vendored into every split."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    HarnessEvent,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
)

from tth_antigravity.shared.redaction import REDACTED
from tth_antigravity.shared.streamed_text import StreamedMessage, StreamedReasoning, StreamedText

TURN, MESSAGE, REASONING = uuid4(), uuid4(), uuid4()


def _fed(text: StreamedText, *chunks: str) -> str:
    return "".join(text.feed(chunk) for chunk in chunks)


def test_chunks_publish_as_they_come_and_the_completion_is_their_text() -> None:
    text = StreamedText()
    assert _fed(text, "Hel", "lo") == "Hello"
    assert text.complete("Hello") == ""
    assert (text.text, text.completed) == ("Hello", True)


def test_a_secret_split_across_chunks_is_held_back_until_it_is_replaced_whole() -> None:
    text = StreamedText(["SECRET"])
    published = _fed(text, "the SEC", "RET is")
    assert "SEC" not in published
    published += text.complete()
    assert published == text.text == f"the {REDACTED} is"


def test_a_whole_text_that_goes_on_from_the_stream_publishes_the_rest() -> None:
    text = StreamedText(["SECRET"])
    published = _fed(text, "a SEC") + text.complete("a SECRET here")
    assert published == text.text == f"a {REDACTED} here"


def test_a_whole_text_that_says_something_else_wins_without_a_delta() -> None:
    text = StreamedText()
    assert _fed(text, "Helo") == "Helo"
    assert text.complete("Hello") == ""
    assert text.text == "Hello"


def test_a_whole_text_with_nothing_published_before_it_is_its_own_delta() -> None:
    assert StreamedText().complete("Hello") == "Hello"
    held = StreamedText(["SECRET"])
    assert held.feed("SEC") == ""
    assert held.complete("other SECRET") == f"other {REDACTED}"


def test_a_flush_publishes_what_is_held_back_and_the_text_goes_on() -> None:
    text = StreamedText(["SECRET"])
    published = _fed(text, "one SE") + text.flush() + _fed(text, " two") + text.complete()
    assert published == text.text == "one SE two"


def test_an_abandoned_text_completes_as_nothing() -> None:
    text = StreamedText()
    _fed(text, "lost")
    text.abandon()
    assert (text.text, text.completed) == ("", True)


def _message(**options: Any) -> StreamedMessage:
    """A message redacting ``KEY``: its last two characters are held back as they stream."""
    return StreamedMessage(TURN, MESSAGE, ["KEY"], **options)


def _sequenced(events: list[HarnessEvent]) -> list[tuple[int, str]]:
    return [(e.sequence, e.text) for e in events if isinstance(e, AssistantMessageDeltaPayload)]


def test_a_message_starts_streams_and_completes_with_what_was_held_back() -> None:
    message = _message(model="m1")
    events = message.feed("one K") + message.feed("EY")
    assert events[0] == AssistantMessageStartedPayload(turn_id=TURN, message_id=MESSAGE)
    events += message.complete()
    assert _sequenced(events) == [(1, "one"), (2, " [REDACTE"), (3, "D]")]
    assert events[-1] == AssistantMessageCompletedPayload(
        turn_id=TURN, message_id=MESSAGE, text=f"one {REDACTED}", model="m1"
    )
    assert message.complete() == []


def test_a_message_that_counts_chunks_gives_a_held_back_chunk_its_place() -> None:
    message = _message(counts_chunks=True)
    events = message.feed("K") + message.feed("ey!") + message.complete()
    assert _sequenced(events) == [(2, "Ke"), (3, "y!")]


def test_a_message_given_the_harness_s_count_publishes_the_last_delta_after_it() -> None:
    message = _message()
    events = message.feed("abc", sequence=4) + message.feed(" d", sequence=5) + message.complete()
    assert _sequenced(events) == [(4, "a"), (5, "bc"), (6, " d")]


def test_an_item_that_starts_with_text_is_left_out_until_it_says_something() -> None:
    reasoning = StreamedReasoning(TURN, REASONING, ["KEY"], starts_with_text=True)
    assert reasoning.feed("K") == []
    assert reasoning.complete("") == []
    said = StreamedReasoning(TURN, REASONING, starts_with_text=True)
    events = said.feed("hm") + said.complete("hmm")
    assert events == [
        ReasoningStartedPayload(turn_id=TURN, reasoning_id=REASONING),
        ReasoningDeltaPayload(turn_id=TURN, reasoning_id=REASONING, text="hm"),
        ReasoningDeltaPayload(turn_id=TURN, reasoning_id=REASONING, text="m"),
        ReasoningCompletedPayload(turn_id=TURN, reasoning_id=REASONING, text="hmm"),
    ]


def test_an_item_s_parts_complete_on_their_own_and_as_one_text_in_order() -> None:
    message = StreamedMessage(TURN, MESSAGE, starts_with_text=True)
    first, second = message.part(), message.part()
    events = message.feed_part(first, "Hel") + message.feed_part(second, "there")
    events += message.complete_part(first, "Hello ")
    assert not message.completed
    events += message.complete()
    assert _sequenced(events) == [(1, "Hel"), (2, "there"), (3, "lo ")]
    assert message.text == "Hello there"
