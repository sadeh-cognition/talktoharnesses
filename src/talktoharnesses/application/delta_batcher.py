"""50 ms delta accumulator for harness event projection commits.

The first event after a quiet spell is committed at once; the events that
follow within 50 ms of a commit wait for the end of that window and are
committed together. So a reply's first delta is not held back, no event waits
longer than the window, and a steady stream still costs one transaction per
window.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from uuid import UUID

from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import Command
from talktoharnesses.domain.transitions import ConversationState

logger = logging.getLogger(__name__)

FlushFn = Callable[
    [int, ConversationState, Sequence[ConversationEvent], Sequence[Command]],
    Awaitable[Sequence[ConversationEvent]],
]


@dataclass
class _Pending:
    base_version: int | None = None
    state: ConversationState | None = None
    events: list[ConversationEvent] = field(default_factory=list[ConversationEvent])
    commands: list[Command] = field(default_factory=list[Command])


class DeltaBatcher:
    """Accumulate events and flush atomically: at once after a quiet spell or
    on force, otherwise when the window the last flush opened ends."""

    def __init__(
        self,
        *,
        conversation_id: UUID,
        flush: FlushFn,
        interval_ms: float = 50.0,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._conversation_id = conversation_id
        self._flush = flush
        self._interval = interval_ms / 1000.0
        self._monotonic = monotonic
        self._sleep = sleep
        self._pending = _Pending()
        self._last_committed_state: ConversationState | None = None
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        # Monotonic time before which a queued batch waits: every flush opens
        # a window of one interval, and only a forced flush cuts it short.
        self._window_ends_at = 0.0

    @property
    def state(self) -> ConversationState | None:
        return self._pending.state

    @property
    def last_committed_state(self) -> ConversationState | None:
        """Most recent state committed by a flush (updated on OCC rebase too)."""
        return self._last_committed_state

    def note_committed_state(self, state: ConversationState) -> None:
        """Record the final state committed inside a ``flush`` callback."""
        self._last_committed_state = state

    async def add(
        self,
        *,
        base_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command] = (),
        force: bool = False,
    ) -> Sequence[ConversationEvent]:
        """Queue a transition result; force=True flushes before returning.

        Without force the batch is flushed by a task: as soon as that task
        runs when no flush happened within the last interval, else when the
        interval since the last flush is over.

        ``base_version`` is the aggregate version *before* the first event in
        this pending batch (the optimistic concurrency token for commit).
        """
        async with self._lock:
            if self._closed:
                return ()
            if self._pending.base_version is None:
                self._pending.base_version = base_version
            self._pending.state = state
            self._pending.events.extend(events)
            self._pending.commands.extend(commands)
            if force or self._interval <= 0:
                return await self._do_flush()
            if self._task is None or self._task.done():
                self._task = asyncio.create_task(self._flush_when_due(), name="delta-batcher")
            return ()

    async def flush(self) -> Sequence[ConversationEvent]:
        async with self._lock:
            return await self._do_flush()

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            if self._task is not None and not self._task.done():
                self._task.cancel()
            await self._do_flush()

    def abandon(self) -> None:
        """Drop the pending batch at once, without committing or waiting.

        For a conversation whose ownership was lost: nothing may be written
        any more, and the caller may be inside this batcher's own flush, whose
        lock ``close`` and ``discard`` would wait for.
        """
        self._closed = True
        self._pending = _Pending()
        task = self._task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def discard(self) -> None:
        """Close without committing a batch produced by an invalidated runtime."""
        async with self._lock:
            self._closed = True
            if self._task is not None and not self._task.done():
                self._task.cancel()
            self._pending = _Pending()

    async def _flush_when_due(self) -> None:
        try:
            while True:
                delay = self._window_ends_at - self._monotonic()
                if delay > 0:
                    await self._sleep(delay)
                    continue
                async with self._lock:
                    # A forced flush while this task waited for the lock
                    # opened a new window: what was queued since waits for it.
                    if self._window_ends_at > self._monotonic():
                        continue
                    await self._do_flush()
                    return
        except asyncio.CancelledError:
            return
        except Exception:
            # Nobody awaits this task, so the failure is said here and not
            # left for the event loop to report as never retrieved. A batch
            # the flush kept is committed, or its failure raised to the
            # caller, by the next flush: at the latest the forced one that
            # ends the turn. A flush that lost the conversation's ownership
            # has abandoned its batch already (``abandon``), as it should.
            logger.log(
                logging.DEBUG if self._closed else logging.WARNING,
                "conversation %s: a delta flush failed; what it kept waits for the next flush",
                self._conversation_id,
                exc_info=True,
            )

    async def _do_flush(self) -> Sequence[ConversationEvent]:
        if self._pending.state is None or self._pending.base_version is None:
            return ()
        if not self._pending.events and not self._pending.commands:
            return ()
        state = self._pending.state
        events = tuple(self._pending.events)
        commands = tuple(self._pending.commands)
        base_version = self._pending.base_version
        self._last_committed_state = None
        try:
            committed = await self._flush(base_version, state, events, commands)
        finally:
            # A failed flush opens a window too: the retained batch is retried
            # with the next one, not once per event.
            self._window_ends_at = self._monotonic() + self._interval
        if self._last_committed_state is None and committed:
            self._last_committed_state = state
        self._pending = _Pending()
        return committed
