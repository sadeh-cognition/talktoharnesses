"""Delta batch timing and persistence failure regressions."""

from __future__ import annotations

import asyncio
import contextlib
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


class _FakeTimer:
    """Deterministic monotonic clock and sleeper for window timing tests."""

    def __init__(self) -> None:
        self.now = 1.0
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []
        self._waiter_added = asyncio.Event()

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        if delay <= 0:
            await asyncio.sleep(0)
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (self.now + delay, future)
        self._waiters.append(entry)
        self._waiter_added.set()
        try:
            await future
        finally:
            if entry in self._waiters:
                self._waiters.remove(entry)
            if not self._waiters:
                self._waiter_added.clear()

    async def wait_until_idle(self, task: asyncio.Task[None] | None) -> None:
        """Wait until ``task`` finishes or parks inside :meth:`sleep`."""
        if task is None or task.done() or any(not future.done() for _, future in self._waiters):
            return
        waiter_task = asyncio.create_task(self._waiter_added.wait())
        try:
            done, _ = await asyncio.wait(
                {task, waiter_task},
                timeout=2.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            assert done, "batcher task neither completed nor parked in sleep"
        finally:
            waiter_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiter_task

    async def advance(self, seconds: float, task: asyncio.Task[None] | None) -> None:
        self.now += seconds
        woke = False
        for wake_at, future in list(self._waiters):
            if wake_at <= self.now and not future.done():
                future.set_result(None)
                woke = True
        if woke:
            self._waiter_added.clear()
        await self.wait_until_idle(task)


class _Stream:
    """A batcher over a recording flush, fed one warning event per ``add``."""

    def __init__(self, *, interval_ms: float, failures: int = 0) -> None:
        self._now = datetime(2026, 8, 8, tzinfo=UTC)
        self._state = new_conversation_state(owner_id="owner", now=self._now)
        self._failures = failures
        self.timer = _FakeTimer()
        self.flushed: list[list[str]] = []
        self.batcher = DeltaBatcher(
            conversation_id=uuid4(),
            flush=self._flush,
            interval_ms=interval_ms,
            monotonic=self.timer.monotonic,
            sleep=self.timer.sleep,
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

    async def settle(self) -> None:
        await self.timer.wait_until_idle(self.batcher._task)

    async def advance(self, seconds: float) -> None:
        await self.timer.advance(seconds, self.batcher._task)


_WINDOW_MS = 50.0
_INSIDE_WINDOW = 0.01
_WINDOW_S = _WINDOW_MS / 1000


@pytest.mark.asyncio
async def test_first_event_after_a_quiet_spell_is_flushed_at_once() -> None:
    """Before 2026-11-17 every batch, a reply's first delta included, waited
    out the whole window before it was committed."""
    stream = _Stream(interval_ms=_WINDOW_MS)
    await stream.add("first")
    await stream.settle()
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
        await stream.settle()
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
    await stream.settle()
    await stream.add("second")
    await stream.add("third")
    await stream.advance(_INSIDE_WINDOW)
    # Still inside the window the first flush opened: one transaction per window.
    assert stream.flushed == [["first"]]
    await stream.advance(_WINDOW_S)
    assert stream.flushed == [["first"], ["second", "third"]]

    # That flush opened a window of its own.
    await stream.add("fourth")
    await stream.advance(_INSIDE_WINDOW)
    assert stream.flushed == [["first"], ["second", "third"]]
    await stream.advance(_WINDOW_S)
    assert stream.flushed == [["first"], ["second", "third"], ["fourth"]]

    # Quiet for a window: the next event goes out at once again.
    await stream.advance(_WINDOW_S + _INSIDE_WINDOW)
    await stream.add("fifth")
    await stream.settle()
    assert stream.flushed[3:] == [["fifth"]]
    await stream.batcher.close()


@pytest.mark.asyncio
async def test_events_added_together_after_a_quiet_spell_share_the_first_flush() -> None:
    stream = _Stream(interval_ms=_WINDOW_MS)
    await stream.add("started")
    await stream.add("first delta")
    await stream.settle()
    assert stream.flushed == [["started", "first delta"]]
    await stream.batcher.close()


@pytest.mark.asyncio
async def test_a_forced_flush_opens_a_window_for_what_follows() -> None:
    stream = _Stream(interval_ms=_WINDOW_MS)
    await stream.add("terminal", force=True)
    assert stream.flushed == [["terminal"]]
    await stream.add("after")
    await stream.advance(_INSIDE_WINDOW)
    assert stream.flushed == [["terminal"]]
    await stream.advance(_WINDOW_S)
    assert stream.flushed == [["terminal"], ["after"]]
    await stream.batcher.close()


@pytest.mark.asyncio
async def test_a_failed_flush_is_retried_with_the_next_window_not_the_next_event() -> None:
    stream = _Stream(interval_ms=_WINDOW_MS, failures=1)
    with pytest.raises(RuntimeError, match="transient"):
        await stream.add("first", force=True)
    await stream.add("second")
    await stream.advance(_INSIDE_WINDOW)
    assert stream.flushed == []
    await stream.advance(_WINDOW_S)
    assert stream.flushed == [["first", "second"]]
    await stream.batcher.close()
