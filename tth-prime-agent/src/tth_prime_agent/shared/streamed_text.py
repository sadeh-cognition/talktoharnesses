"""Streamed messages and reasoning, as an adapter publishes them.

A harness streams an item's text in chunks and often sends the whole text
again when the item ends. :class:`StreamedText` keeps what an adapter needs
for that between the two: the redactor that holds back a secret split across
chunks, the raw text received, and the text published.
:class:`StreamedMessage` and :class:`StreamedReasoning` own an item's whole
stream on top of it and return the events to publish: the started event, the
deltas (a message's with their sequence) and the completion, with what was
held back published before it. The rule they keep is the streaming contract
(``tth_types.stream_contract``): deltas show the text as it arrives, and the
completion's text replaces it when the item ends.
"""

from __future__ import annotations

from collections.abc import Sequence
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

from tth_prime_agent.shared.redaction import StreamingTextRedactor, redact


class StreamedText:
    """One item's streamed text: what to publish now, and what it completes as."""

    def __init__(self, patterns: Sequence[str] = ()) -> None:
        self._patterns = tuple(patterns)
        self._redactor = StreamingTextRedactor(self._patterns)
        self.raw = ""
        """What the harness streamed, unredacted."""
        self.text = ""
        """What was published, redacted; once completed, the completion's text."""
        self.completed = False

    def feed(self, chunk: str) -> str:
        """The delta to publish for ``chunk``: "" while a possible secret is held back."""
        self.raw += chunk
        return self._published(self._redactor.feed(chunk))

    def flush(self) -> str:
        """The delta for what is held back, at a pause in the stream (a block's end)."""
        return self._published(self._redactor.flush())

    def complete(self, whole: str | None = None) -> str:
        """End the item; returns the last delta to publish ("" for none).

        ``whole`` is the complete text the harness sent, if it sent one. When
        it goes on from what streamed, the rest is published; when it says
        something else, it wins: the completion carries it, and it is the
        delta only when nothing was published for it to replace. Without it,
        what was held back is published. ``text`` is then the completion's
        text.
        """
        self.completed = True
        if whole is None or whole.startswith(self.raw):
            rest = "" if whole is None else whole[len(self.raw) :]
            self.raw += rest
            return self._published(self._redactor.feed(rest) + self._redactor.flush())
        self._redactor.flush()
        self.raw = whole
        replaced = redact(whole, self._patterns)
        if not self.text:
            return self._published(replaced)
        self.text = replaced
        return ""

    def abandon(self) -> None:
        """End the item as never said: its completion's text is empty."""
        self.completed = True
        self._redactor.flush()
        self.text = ""

    def _published(self, delta: str) -> str:
        self.text += delta
        return delta


class _StreamedItem:
    """A message or reasoning of a turn: its started event, deltas and completion.

    Its text is one part (a :class:`StreamedText`), or several an adapter
    adds with :meth:`part` when the harness streams the item in blocks that
    each complete on their own; the completion's text is the parts' texts in
    the order they were added. ``feed`` and ``flush`` work on the last part,
    ``feed_part`` and ``complete_part`` on a given one.

    The item starts (publishes its started event) on its first ``feed``, or,
    with ``starts_with_text``, with the first text it publishes; such an
    item completes as nothing when it never published any. :meth:`start`
    starts it at once.
    """

    def __init__(
        self,
        turn_id: UUID,
        item_id: UUID,
        patterns: Sequence[str] = (),
        *,
        starts_with_text: bool = False,
    ) -> None:
        self.turn_id = turn_id
        self.item_id = item_id
        self._patterns = tuple(patterns)
        self._starts_with_text = starts_with_text
        self._parts: list[StreamedText] = []
        self.started = False
        self.completed = False

    @property
    def text(self) -> str:
        """What was published of the item; once completed, the completion's text."""
        return "".join(part.text for part in self._parts)

    def part(self) -> StreamedText:
        """A new part of the item's text, redacted as a text of its own."""
        part = StreamedText(self._patterns)
        self._parts.append(part)
        return part

    def start(self) -> list[HarnessEvent]:
        """The item's started event, unless it started already."""
        if self.started:
            return []
        self.started = True
        return [self._started_event()]

    def feed(self, chunk: str) -> list[HarnessEvent]:
        """The events for the next chunk of the item's text."""
        return self.feed_part(self._last_part(), chunk)

    def feed_part(self, part: StreamedText, chunk: str) -> list[HarnessEvent]:
        """The events for the next chunk of ``part``."""
        events = [] if self._starts_with_text else self.start()
        counted = self._count_chunk()
        return events + self._published(part.feed(chunk), counted=counted)

    def flush(self) -> list[HarnessEvent]:
        """The delta for what the last part holds back, at a pause in the stream."""
        return self._published(self._last_part().flush())

    def complete_part(self, part: StreamedText, whole: str | None = None) -> list[HarnessEvent]:
        """End ``part`` on ``whole`` (:meth:`StreamedText.complete`); the item goes on."""
        return self._published(part.complete(whole))

    def complete(self, whole: str | None = None) -> list[HarnessEvent]:
        """End the item: what its parts held back, then its completion.

        The last part completes on ``whole``, the complete text the harness
        sent, if it sent one (:meth:`StreamedText.complete`); other parts
        still open complete as far as they streamed. Completing twice
        publishes nothing.
        """
        if self.completed:
            return []
        self.completed = True
        events = [] if self._starts_with_text else self.start()
        parts = self._parts or [self.part()]
        for part in parts:
            if not part.completed:
                events += self._published(part.complete(whole if part is parts[-1] else None))
        if self.started:
            events.append(self._completed_event())
        return events

    def _last_part(self) -> StreamedText:
        return self._parts[-1] if self._parts else self.part()

    def _count_chunk(self) -> bool:
        """Count a chunk in the sequence before it is published; whether it was."""
        return False

    def _published(self, delta: str, *, counted: bool = False) -> list[HarnessEvent]:
        """The delta event for text a part published; none for none."""
        if not delta:
            return []
        events = self.start()
        events.append(self._delta_event(delta, counted=counted))
        return events

    def _started_event(self) -> HarnessEvent:
        raise NotImplementedError

    def _delta_event(self, text: str, *, counted: bool) -> HarnessEvent:
        raise NotImplementedError

    def _completed_event(self) -> HarnessEvent:
        raise NotImplementedError


class StreamedMessage(_StreamedItem):
    """An assistant message as it streams; its deltas carry a sequence.

    A published delta's sequence is one more than the last one's. With
    ``counts_chunks``, every chunk fed takes its place in the sequence, one
    held back too; ``feed(chunk, sequence=n)`` gives a chunk the harness's
    own count instead. Either way a delta published by a flush or the
    completion comes one after the last.
    """

    def __init__(
        self,
        turn_id: UUID,
        message_id: UUID,
        patterns: Sequence[str] = (),
        *,
        starts_with_text: bool = False,
        counts_chunks: bool = False,
        model: str | None = None,
    ) -> None:
        super().__init__(turn_id, message_id, patterns, starts_with_text=starts_with_text)
        self._counts_chunks = counts_chunks
        self.sequence = 0
        """The last delta's sequence, or the last counted chunk's."""
        self.model = model
        """The model the completion names as the message's writer."""

    @property
    def message_id(self) -> UUID:
        return self.item_id

    def feed(self, chunk: str, *, sequence: int | None = None) -> list[HarnessEvent]:
        """The events for the next chunk; ``sequence`` is its count, if the harness counts."""
        if sequence is None:
            return super().feed(chunk)
        self.sequence = sequence
        events = [] if self._starts_with_text else self.start()
        return events + self._published(self._last_part().feed(chunk), counted=True)

    def _count_chunk(self) -> bool:
        if self._counts_chunks:
            self.sequence += 1
        return self._counts_chunks

    def _started_event(self) -> HarnessEvent:
        return AssistantMessageStartedPayload(turn_id=self.turn_id, message_id=self.item_id)

    def _delta_event(self, text: str, *, counted: bool) -> HarnessEvent:
        if not counted:
            self.sequence += 1
        return AssistantMessageDeltaPayload(
            turn_id=self.turn_id, message_id=self.item_id, sequence=self.sequence, text=text
        )

    def _completed_event(self) -> HarnessEvent:
        return AssistantMessageCompletedPayload(
            turn_id=self.turn_id, message_id=self.item_id, text=self.text, model=self.model
        )


class StreamedReasoning(_StreamedItem):
    """A reasoning as it streams."""

    @property
    def reasoning_id(self) -> UUID:
        return self.item_id

    def _started_event(self) -> HarnessEvent:
        return ReasoningStartedPayload(turn_id=self.turn_id, reasoning_id=self.item_id)

    def _delta_event(self, text: str, *, counted: bool) -> HarnessEvent:
        return ReasoningDeltaPayload(turn_id=self.turn_id, reasoning_id=self.item_id, text=text)

    def _completed_event(self) -> HarnessEvent:
        return ReasoningCompletedPayload(
            turn_id=self.turn_id, reasoning_id=self.item_id, text=self.text
        )
