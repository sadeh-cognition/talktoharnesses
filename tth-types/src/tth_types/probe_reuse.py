"""Reuse of the probe a session start has just made.

A session start probes one configuration twice within moments: the proxy asks
the split for a probe (``POST /v1/probe``) and records the launch it returns,
then creates the session (``POST /v1/sessions``), whose adapter must be probed
before it starts. Every probe launches the harness. ``RecentProbes`` wraps a
split's probe function and remembers each result briefly; a probe made inside
``reusing_recent_probe()``, which is the session create, takes the remembered
result for the same configuration instead of launching the harness again.

Every other probe runs, and replaces what is remembered: capability and model
discovery through the probe endpoint is never served from memory, and a
session create reuses nothing older than the latest probe of its
configuration.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Generic, TypeVar

from tth_types.harness import HarnessConfiguration

# How long a probe result may stand in for a new probe. It has to span what
# the proxy does between its probe and the session create (recording the
# launch, the workspace's setup script); past it the create probes again.
RECENT_PROBE_SECONDS = 60.0

_Result = TypeVar("_Result")

_reusing: ContextVar[bool] = ContextVar("tth_reusing_recent_probe", default=False)


@contextmanager
def reusing_recent_probe() -> Iterator[None]:
    """Let the probes made inside take a recent result for their configuration."""
    token = _reusing.set(True)
    try:
        yield
    finally:
        _reusing.reset(token)


class RecentProbes(Generic[_Result]):
    """A probe function that remembers its results for ``max_age`` seconds.

    Results are kept per whole configuration, so a probe that differs in any
    field (working directory, model, mode, MCP servers) is never reused for
    another. A failed probe is not remembered.
    """

    def __init__(
        self,
        probe: Callable[[HarnessConfiguration], Awaitable[_Result]],
        *,
        max_age: float = RECENT_PROBE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._probe = probe
        self._max_age = max_age
        self._clock = clock
        self._results: dict[str, tuple[float, _Result]] = {}

    async def __call__(self, config: HarnessConfiguration) -> _Result:
        key = config.model_dump_json()
        if _reusing.get():
            recent = self._results.get(key)
            if recent is not None and self._clock() - recent[0] < self._max_age:
                return recent[1]
        result = await self._probe(config)
        now = self._clock()
        # Dropping what has expired keeps a long-lived split from collecting
        # one entry per configuration it ever probed.
        self._results = {
            other: kept
            for other, kept in self._results.items()
            if now - kept[0] < self._max_age and other != key
        }
        self._results[key] = (now, result)
        return result

    def forget(self) -> None:
        """Drop every remembered result."""
        self._results.clear()
