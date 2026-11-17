"""The shared streamed text (``shared/streamed_text.py``), vendored into every split."""

from __future__ import annotations

from tth_prime_agent.shared.redaction import REDACTED
from tth_prime_agent.shared.streamed_text import StreamedText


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
