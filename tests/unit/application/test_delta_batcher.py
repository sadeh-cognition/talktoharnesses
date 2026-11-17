"""Delta batch timing and persistence failure regressions."""

from __future__ import annotations

import asyncio
import gc
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from talktoharnesses.application.delta_batcher import DeltaBatcher
from talktoharnesses.domain import append_events, new_conversation_state
from talktoharnesses.domain.events import ConversationEvent, ProviderWarningPayload
from talktoharnesses.domain.models import Command
from talktoharnesses.domain.transitions import ConversationState


@pytest.mark.asyncio
async def test_failed_flush_retains_the_pending_batch() -> None:
    now = datetime(2026, 8, 8, tzinfo=UTC)
    state = new_conversation_state(owner_id="owner", now=now)
    pending_state, events = append_events(
        state,
        now,
        [ProviderWarningPayload(message="keep me")],
    )
    calls: list[
        tuple[int, ConversationState, tuple[ConversationEvent, ...], tuple[Command, ...]]
    ] = []

    async def flush(
        base_version: int,
        flushed_state: ConversationState,
        flushed_events: Sequence[ConversationEvent],
        commands: Sequence[Command],
    ) -> Sequence[ConversationEvent]:
        calls.append((base_version, flushed_state, tuple(flushed_events), tuple(commands)))
        if len(calls) == 1:
            raise RuntimeError("transient")
        return flushed_events

    batcher = DeltaBatcher(conversation_id=uuid4(), flush=flush, interval_ms=0)
    with pytest.raises(RuntimeError, match="transient"):
        await batcher.add(base_version=0, state=pending_state, events=events)

    committed = await batcher.flush()

    assert tuple(committed) == events
    assert calls[0] == calls[1]
    assert batcher.state is None


class _Stream:
    """A batcher over a recording flush, fed one warning event per ``add``."""

    def __init__(self, *, interval_ms: float, failures: int = 0) -> None:
        self._now = datetime(2026, 8, 8, tzinfo=UTC)
        self._state = new_conversation_state(owner_id="owner", now=self._now)
        self._failures = failures
        self.flushed: list[list[str]] = []
        self.batcher = DeltaBatcher(
            conversation_id=uuid4(), flush=self._flush, interval_ms=interval_ms
        )

    async def _flush(
        self,
        base_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command],
    ) -> Sequence[ConversationEvent]:
        if self._failures:
            self._failures -= 1
            raise RuntimeError("transient")
        self.flushed.append(
            [e.payload.message for e in events if isinstance(e.payload, ProviderWarningPayload)]
        )
        return events

    async def add(self, message: str, *, force: bool = False) -> None:
        base_version = self._state.conversation.version
        self._state, events = append_events(
            self._state, self._now, [ProviderWarningPayload(message=message)]
        )
        await self.batcher.add(
            base_version=base_version, state=self._state, events=events, force=force
        )


# The window is long against the waits below, so a loaded machine cannot turn
# "flushed at once" into "flushed when the window ended".
_WINDOW_MS = 600.0
_AT_ONCE = 0.1
_WINDOW_OVER = _WINDOW_MS / 1000 + 0.3


async def _flushes(stream: _Stream, count: int) -> None:
    """Wait for the ``count``th flush, which a window's end brings."""

    async def reached() -> None:
        while len(stream.flushed) < count:
            await asyncio.sleep(0.005)

    await asyncio.wait_for(reached(), timeout=_WINDOW_OVER + 2)


@pytest.mark.asyncio
async def test_first_event_after_a_quiet_spell_is_flushed_at_once() -> None:
    """Before 2026-11-17 every batch, a reply's first delta included, waited
    out the whole window before it was committed."""
    stream = _Stream(interval_ms=_WINDOW_MS)
    await stream.add("first")
    await asyncio.sleep(_AT_ONCE)
    assert stream.flushed == [["first"]]
    await stream.batcher.close()


@pytest.mark.asyncio
async def test_a_flush_that_fails_at_once_keeps_its_batch_and_is_reported_here(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The first event's flush runs in a task nobody awaits: its failure is
    logged by the batcher, not left for the event loop to report as a task
    exception never retrieved, and the batch is committed by the next flush."""
    stream = _Stream(interval_ms=_WINDOW_MS, failures=1)
    with caplog.at_level(logging.WARNING):
        await stream.add("first")
        await asyncio.sleep(_AT_ONCE)
        gc.collect()
        await asyncio.sleep(0)
    assert stream.flushed == []
    assert [(record.name, record.levelname) for record in caplog.records] == [
        ("talktoharnesses.application.delta_batcher", "WARNING")
    ]
    assert caplog.records[0].exc_info is not None

    await stream.batcher.flush()
    assert stream.flushed == [["first"]]
    await stream.batcher.close()


@pytest.mark.asyncio
async def test_events_inside_the_window_are_flushed_together_when_it_ends() -> None:
    stream = _Stream(interval_ms=_WINDOW_MS)
    await stream.add("first")
    await asyncio.sleep(_AT_ONCE)
    await stream.add("second")
    await stream.add("third")
    await asyncio.sleep(_AT_ONCE)
    # Still inside the window the first flush opened: one transaction per window.
    assert stream.flushed == [["first"]]
    await _flushes(stream, 2)
    assert stream.flushed == [["first"], ["second", "third"]]

    # That flush opened a window of its own.
    await stream.add("fourth")
    await asyncio.sleep(_AT_ONCE)
    assert stream.flushed == [["first"], ["second", "third"]]
    await _flushes(stream, 3)
    assert stream.flushed == [["first"], ["second", "third"], ["fourth"]]

    # Quiet for a window: the next event goes out at once again.
    await asyncio.sleep(_WINDOW_OVER)
    await stream.add("fifth")
    await asyncio.sleep(_AT_ONCE)
    assert stream.flushed[3:] == [["fifth"]]
    await stream.batcher.close()


@pytest.mark.asyncio
async def test_events_added_together_after_a_quiet_spell_share_the_first_flush() -> None:
    stream = _Stream(interval_ms=_WINDOW_MS)
    await stream.add("started")
    await stream.add("first delta")
    await asyncio.sleep(_AT_ONCE)
    assert stream.flushed == [["started", "first delta"]]
    await stream.batcher.close()


@pytest.mark.asyncio
async def test_a_forced_flush_opens_a_window_for_what_follows() -> None:
    stream = _Stream(interval_ms=_WINDOW_MS)
    await stream.add("terminal", force=True)
    assert stream.flushed == [["terminal"]]
    await stream.add("after")
    await asyncio.sleep(_AT_ONCE)
    assert stream.flushed == [["terminal"]]
    await asyncio.sleep(_WINDOW_OVER)
    assert stream.flushed == [["terminal"], ["after"]]
    await stream.batcher.close()


@pytest.mark.asyncio
async def test_a_failed_flush_is_retried_with_the_next_window_not_the_next_event() -> None:
    stream = _Stream(interval_ms=_WINDOW_MS, failures=1)
    with pytest.raises(RuntimeError, match="transient"):
        await stream.add("first", force=True)
    await stream.add("second")
    await asyncio.sleep(_AT_ONCE)
    assert stream.flushed == []
    await asyncio.sleep(_WINDOW_OVER)
    assert stream.flushed == [["first", "second"]]
    await stream.batcher.close()
