"""Shared doubles for the application-layer unit tests."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.domain import HarnessCapabilities, HarnessConfiguration, HarnessKind
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.providers.registry import AdapterRegistry
from talktoharnesses.runtime.manager import RuntimeManager


class RecordingPublisher:
    """Committed-event publisher that records what it publishes.

    ``fail`` makes every publish raise; ``fail_on`` makes a publish raise when
    it carries one of those event types. A failed publish records nothing.
    """

    def __init__(self) -> None:
        self.events: list[ConversationEvent] = []
        self.fail = False
        self.fail_on: set[str] = set()
        self.started = False
        self.stopped = False

    async def publish(self, events: Sequence[ConversationEvent]) -> None:
        if self.fail:
            raise RuntimeError("publisher failed")
        for event in events:
            if event.type in self.fail_on:
                raise RuntimeError(f"publisher fail on {event.type}")
        self.events.extend(events)

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


class GrokProbeAdapter:
    """A GROK adapter that only answers probes."""

    kind = HarnessKind.GROK

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        return HarnessCapabilities(kind=HarnessKind.GROK, version="1.0.0", supports_steer=True)


def grok_service(
    clock: Callable[[], datetime],
    persistence: MemoryPersistence | None = None,
    publisher: RecordingPublisher | None = None,
) -> tuple[TalkToHarnessesService, MemoryPersistence, RecordingPublisher]:
    """A service over in-memory persistence whose GROK harnesses probe successfully."""
    persistence = persistence if persistence is not None else MemoryPersistence()
    publisher = publisher if publisher is not None else RecordingPublisher()
    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: GrokProbeAdapter())  # type: ignore[arg-type, return-value]
    runtime = RuntimeManager(persistence, registry, clock=clock)
    service = TalkToHarnessesService(persistence, registry, publisher, clock, runtime)
    return service, persistence, publisher
