"""The streaming contract every harness adapter keeps.

A consumer renders a turn while it runs: it appends each delta to the message
or reasoning the delta names, and replaces that text with the completion's
when the item completes. An adapter that keeps the contract shows text as its
harness delivers it and never shows any of it twice.

Every split checks its normalizer against these in
``tests/test_streaming_contract.py``, on a turn worded in its harness's native
frames (``tests/native_stream.py``). This is a test-time definition, the one
module here that is not a wire schema: tests import it, no service does.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    HarnessEvent,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
)

StreamedKind = Literal["message", "reasoning"]
_Phase = Literal["started", "delta", "completed"]


@dataclass
class StreamedItem:
    """One message or reasoning as a consumer that appends deltas saw it."""

    item_id: UUID
    deltas: list[str] = field(default_factory=list[str])
    # The completion's text; None while the item is open.
    completed: str | None = None

    @property
    def appended(self) -> str:
        return "".join(self.deltas)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _step(event: HarnessEvent, kind: StreamedKind) -> tuple[UUID, _Phase, str, int | None] | None:
    """The item an event of ``kind`` belongs to, its phase, text and sequence."""
    if kind == "message":
        if isinstance(event, AssistantMessageStartedPayload):
            return event.message_id, "started", "", None
        if isinstance(event, AssistantMessageDeltaPayload):
            return event.message_id, "delta", event.text, event.sequence
        if isinstance(event, AssistantMessageCompletedPayload):
            return event.message_id, "completed", event.text, None
        return None
    if isinstance(event, ReasoningStartedPayload):
        return event.reasoning_id, "started", "", None
    if isinstance(event, ReasoningDeltaPayload):
        return event.reasoning_id, "delta", event.text, None
    if isinstance(event, ReasoningCompletedPayload):
        return event.reasoning_id, "completed", event.text, None
    return None


def streamed_items(events: Sequence[HarnessEvent], kind: StreamedKind) -> list[StreamedItem]:
    """The items of ``kind`` in the order they started.

    Raises ``AssertionError`` unless each item starts once, takes non-empty
    deltas only while it is open (a message's sequence counting up), and
    completes at most once.
    """
    items: dict[UUID, StreamedItem] = {}
    sequences: dict[UUID, int] = {}
    for event in events:
        step = _step(event, kind)
        if step is None:
            continue
        item_id, phase, text, sequence = step
        item = items.get(item_id)
        if phase == "started":
            _require(item is None, f"{kind} {item_id} started twice")
            items[item_id] = StreamedItem(item_id)
            continue
        if item is None:
            raise AssertionError(f"{kind} {item_id}: {phase} before it started")
        _require(item.completed is None, f"{kind} {item_id}: {phase} after it completed")
        if phase == "completed":
            item.completed = text
            continue
        _require(bool(text), f"{kind} {item_id}: an empty delta")
        if sequence is not None:
            last = sequences.get(item_id)
            _require(
                last is None or sequence > last,
                f"{kind} {item_id}: delta sequence {sequence} after {last}",
            )
            sequences[item_id] = sequence
        item.deltas.append(text)
    return list(items.values())


def assert_streamed(
    events: Sequence[HarnessEvent], kind: StreamedKind, pieces: Sequence[str]
) -> StreamedItem:
    """``pieces``, which the harness delivered one by one, reached the consumer so.

    They are one item of ``kind``: it took more than one delta, its deltas
    appended give exactly its completed text, and that text is the pieces
    joined. Text published under a second item, or in a delta and again in a
    later one, fails.
    """
    _require(len(pieces) > 1, "a streamed text needs more than one native piece")
    items = streamed_items(events, kind)
    _require(len(items) == 1, f"expected one {kind}, the events carry {len(items)}")
    item = items[0]
    if item.completed is None:
        raise AssertionError(f"the {kind} never completed")
    _require(
        len(item.deltas) > 1,
        f"the {kind} reached the consumer as {len(item.deltas)} delta(s) "
        f"though the harness delivered {len(pieces)} pieces",
    )
    _require(
        item.appended == item.completed,
        f"the {kind}'s deltas append to {item.appended!r}, its completion is {item.completed!r}",
    )
    _require(
        item.completed == "".join(pieces),
        f"the {kind} completed as {item.completed!r}, the harness delivered {''.join(pieces)!r}",
    )
    return item


def assert_secret_unpublished(events: Sequence[HarnessEvent], secret: str) -> None:
    """No message or reasoning carries ``secret``, however the harness split it.

    Not in a delta, not across the deltas appended, not in a completion; and
    the deltas still append to the completed text.
    """
    for kind in ("message", "reasoning"):
        for item in streamed_items(events, kind):
            _require(secret not in item.appended, f"the {kind}'s deltas carry the secret")
            if item.completed is None:
                continue
            _require(secret not in item.completed, f"the {kind}'s completion carries the secret")
            _require(
                item.appended == item.completed,
                f"the {kind}'s deltas append to {item.appended!r}, "
                f"its completion is {item.completed!r}",
            )
