"""Model discoveries that the probes of a harness share.

Vendored identically into every split that discovers models over a session of its
CLI (see scripts/check_split_drift.py).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from tth_antigravity.runtime.supervisor import ProcessSupervisor

Key = TypeVar("Key")
Result = TypeVar("Result")


@dataclass(slots=True)
class _Running(Generic[Key, Result]):
    """The discoveries of one event loop, and the supervisor of their CLIs."""

    supervisor: ProcessSupervisor
    tasks: dict[Key, asyncio.Task[Result]] = field(default_factory=dict)
    shutdown: asyncio.Task[None] | None = None


class SharedDiscovery(Generic[Key, Result]):
    """One discovery for all the probes that ask for the same key.

    It outlives a probe that is cancelled, so that the next one finds its result.
    ``discover`` must therefore end by itself when the CLI hangs. The result is
    kept; a failure is not, and the next probe starts a new discovery.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._results: dict[Key, Result] = {}
        self._running: dict[asyncio.AbstractEventLoop, _Running[Key, Result]] = {}

    async def result(
        self, key: Key, discover: Callable[[ProcessSupervisor], Coroutine[Any, Any, Result]]
    ) -> Result:
        """What ``discover`` found for ``key``, now or for an earlier probe."""
        if key in self._results:
            return self._results[key]
        loop = asyncio.get_running_loop()
        running = self._running.get(loop)
        if running is None:
            running = self._running[loop] = _Running(ProcessSupervisor())
        if running.shutdown is not None:
            raise DomainError(ErrorCode.INVALID_STATE, "discovery is shutting down")
        task = running.tasks.get(key)
        if task is None:
            task = running.tasks[key] = asyncio.create_task(
                self._discover(running, key, discover), name=self._name
            )
        return await asyncio.shield(task)

    async def shutdown(self) -> None:
        """End this event loop's discoveries and every CLI they started.

        A caller cancelled meanwhile still waits for the end, as the CLIs would
        otherwise be left running.
        """
        loop = asyncio.get_running_loop()
        running = self._running.get(loop)
        if running is None:
            return
        if running.shutdown is None:
            running.shutdown = asyncio.create_task(
                self._drain(loop, running), name=f"{self._name}-shutdown"
            )
        cancelled = False
        while not running.shutdown.done():
            try:
                await asyncio.shield(running.shutdown)
            except asyncio.CancelledError:
                cancelled = True
        running.shutdown.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _discover(
        self,
        running: _Running[Key, Result],
        key: Key,
        discover: Callable[[ProcessSupervisor], Coroutine[Any, Any, Result]],
    ) -> Result:
        try:
            result = self._results[key] = await discover(running.supervisor)
            return result
        finally:
            del running.tasks[key]

    async def _drain(self, loop: asyncio.AbstractEventLoop, running: _Running[Key, Result]) -> None:
        tasks = tuple(running.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            # Also ends a CLI that was still being created.
            await running.supervisor.shutdown()
        finally:
            del self._running[loop]
