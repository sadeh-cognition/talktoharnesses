"""The streaming contract (``tth_types.stream_contract``) on this harness's native frames.

Vendored identically into every split, and required of every split (see
scripts/check_split_drift.py). ``tests/native_stream.py`` is the split's own:
it words the turn the way its harness streams one, and names in ``EXEMPTIONS``
what the contract does not hold for the harness, and why.
"""

from __future__ import annotations

import pytest
from tth_types.stream_contract import assert_secret_unpublished, assert_streamed, streamed_items

from tests import native_stream

REASONING = ("Two numbers; ", "add them ", "and check.")
TEXT = ("The ans", "wer is ", "42", ".")
SECRET = "sk-live-0123456789"
# The secret arrives split across three native chunks.
SECRET_TEXT = ("the key is sk-li", "ve-01234", "56789, keep it safe")
# ``reasoning``: the harness streams no reasoning. ``redaction``: the adapter
# does not redact what the model writes.
KNOWN_EXEMPTIONS = frozenset({"reasoning", "redaction"})


def test_only_known_exemptions_are_claimed_and_each_says_why() -> None:
    assert set(native_stream.EXEMPTIONS) <= KNOWN_EXEMPTIONS
    assert all(reason.strip() for reason in native_stream.EXEMPTIONS.values())


def test_text_reaches_the_consumer_as_the_harness_delivers_it() -> None:
    events = native_stream.normalize(reasoning=REASONING, text=TEXT)
    assert_streamed(events, "message", TEXT)


def test_reasoning_reaches_the_consumer_as_the_harness_delivers_it() -> None:
    events = native_stream.normalize(reasoning=REASONING, text=TEXT)
    if "reasoning" in native_stream.EXEMPTIONS:
        # An exemption stands only while it is true: remove it once this fails.
        with pytest.raises(AssertionError):
            assert_streamed(events, "reasoning", REASONING)
        return
    assert_streamed(events, "reasoning", REASONING)


def test_a_secret_split_across_native_chunks_is_never_published() -> None:
    events = native_stream.normalize(reasoning=SECRET_TEXT, text=SECRET_TEXT, redaction=(SECRET,))
    if "redaction" in native_stream.EXEMPTIONS:
        # An exemption stands only while it is true: remove it once this fails.
        with pytest.raises(AssertionError):
            assert_secret_unpublished(events, SECRET)
        return
    assert_secret_unpublished(events, SECRET)
    # Only the secret went: the text around it arrived, once.
    (message,) = streamed_items(events, "message")
    assert message.completed is not None
    assert message.completed.startswith("the key is ")
    assert message.completed.endswith(", keep it safe")
    assert len(message.completed) < len("".join(SECRET_TEXT))
