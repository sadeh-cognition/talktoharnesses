"""Probe a harness, and say so when it does not answer in time."""

from __future__ import annotations

import asyncio

from tth_types.adapter import HarnessAdapter
from tth_types.enums import ErrorCode, TimeoutReason
from tth_types.errors import DomainError
from tth_types.harness import HarnessCapabilities, HarnessConfiguration


async def probe_in_time(
    adapter: HarnessAdapter, configuration: HarnessConfiguration, *, timeout: float
) -> HarnessCapabilities:
    """``adapter``'s probe of ``configuration``, or ``runtime_timeout`` after ``timeout`` seconds.

    A bare ``TimeoutError`` would reach the client as an internal error of the split.
    """
    try:
        return await asyncio.wait_for(adapter.probe(configuration), timeout=timeout)
    except TimeoutError as exc:
        kind = configuration.kind.value
        raise DomainError(
            ErrorCode.RUNTIME_TIMEOUT,
            f"{kind} did not answer its probe in time",
            details={"kind": kind, "reason": TimeoutReason.PROBE},
        ) from exc
