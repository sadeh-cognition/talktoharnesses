"""An ACP session's open agent message and thought, as their chunks stream.

ACP agents stream a reply as ``agent_message_chunk`` and their thinking as
``agent_thought_chunk`` updates; nothing but the next message, or the end of
the prompt, says either is complete.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from uuid import UUID, uuid4

from tth_types.events import HarnessEvent

from tth_antigravity.shared.streamed_text import StreamedMessage, StreamedReasoning


class AcpTextStreams:
    """The turn's open message and reasoning, redacted as they stream.

    A secret split across chunks is held back until it can be replaced
    whole, and a chunk held back still takes its place in the message's
    sequence. A message chunk naming another message (``messageId``) than
    the open one completes it and starts the next.
    """

    def __init__(self) -> None:
        self._message: StreamedMessage | None = None
        # The agent's own id of the open message, when its first chunk named one.
        self._message_key: str | None = None
        self._reasoning: StreamedReasoning | None = None

    def clear(self) -> None:
        """Forget the open message and reasoning without completing them."""
        self._message = None
        self._message_key = None
        self._reasoning = None

    def message_chunk(
        self,
        turn_id: UUID,
        text: str,
        message_key: str | None,
        message_id: Callable[[str | None], UUID],
        patterns: Sequence[str],
    ) -> list[HarnessEvent]:
        """The events of a message chunk; ``message_id`` names a message it starts."""
        events: list[HarnessEvent] = []
        if message_key is not None and self._message_key not in {None, message_key}:
            events.extend(self._complete_message())
        if self._message is None:
            self._message = StreamedMessage(
                turn_id, message_id(message_key), patterns, counts_chunks=True
            )
            self._message_key = message_key
        events.extend(self._message.feed(text))
        return events

    def thought_chunk(
        self, turn_id: UUID, text: str, patterns: Sequence[str]
    ) -> list[HarnessEvent]:
        """The events of a thought chunk, starting the turn's reasoning if none is open."""
        if self._reasoning is None:
            self._reasoning = StreamedReasoning(turn_id, uuid4(), patterns)
        return self._reasoning.feed(text)

    def complete(self) -> list[HarnessEvent]:
        """Complete the open reasoning, then the open message, publishing what was held back."""
        reasoning = self._reasoning
        self._reasoning = None
        events = [] if reasoning is None else reasoning.complete()
        return events + self._complete_message()

    def _complete_message(self) -> list[HarnessEvent]:
        message = self._message
        self._message = None
        self._message_key = None
        return [] if message is None else message.complete()
