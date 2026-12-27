"""Give a harness only so long, and say so when it does not answer in time."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

from tth_types.enums import ErrorCode, HarnessKind, TimeoutReason
from tth_types.errors import DomainError

T = TypeVar("T")


async def in_time(
    operation: Awaitable[T], kind: HarnessKind, reason: TimeoutReason, *, timeout: float
) -> T:
    """What ``operation`` returns, or ``runtime_timeout`` for ``reason`` after ``timeout`` seconds.

    A bare ``TimeoutError`` would reach the client as an internal error of the split.
    """
    try:
        return await asyncio.wait_for(operation, timeout=timeout)
    except TimeoutError as exc:
        raise DomainError(
            ErrorCode.RUNTIME_TIMEOUT,
            f"{kind.value} did not answer in time: {reason.value}",
            details={"kind": kind.value, "reason": reason},
        ) from exc
