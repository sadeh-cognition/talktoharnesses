"""The text of one streamed message or reasoning, as an adapter publishes it.

A harness streams an item's text in chunks and often sends the whole text
again when the item ends. :class:`StreamedText` keeps everything an adapter
needs for that between the two: the redactor that holds back a secret split
across chunks, the raw text received, and the text published. Its results are
the deltas to publish and the completion's text, which the normalizer only
puts into its payloads. The rule it keeps is the streaming contract
(``tth_types.stream_contract``): deltas show the text as it arrives, and the
completion's text replaces it when the item ends.
"""

from __future__ import annotations

from collections.abc import Sequence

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
