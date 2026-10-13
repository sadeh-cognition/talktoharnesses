"""Bounded retry of a read-transition-commit after an optimistic-concurrency conflict.

A worker commit (process or session events, a streamed batch) can land between
a snapshot read and the commit built on it. A conflicted commit persisted
nothing, so the operation reruns from a fresh snapshot after a short backoff.
The operation must re-read its snapshot on every attempt and publish only
after its own commit succeeded, so a rerun never repeats a side effect.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError

CONFLICT_ATTEMPTS = 3
CONFLICT_BACKOFF_SECONDS = 0.05

_T = TypeVar("_T")


def conflict_backoff(retry: int) -> float:
    """Seconds to wait before the ``retry``-th rerun (1-based): 50ms, then 100ms."""
    return CONFLICT_BACKOFF_SECONDS * retry


async def retry_on_conflict(operation: Callable[[], Awaitable[_T]]) -> _T:
    """Run ``operation``, rerunning it after each ``OPTIMISTIC_CONFLICT`` up to the budget."""
    for attempt in range(1, CONFLICT_ATTEMPTS + 1):
        try:
            return await operation()
        except DomainError as exc:
            if exc.code is not ErrorCode.OPTIMISTIC_CONFLICT or attempt == CONFLICT_ATTEMPTS:
                raise
        await asyncio.sleep(conflict_backoff(attempt))
    raise AssertionError("unreachable")
