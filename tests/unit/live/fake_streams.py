"""Fake conversation event streams shared by the live-gate unit tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from tests.live.helpers import LiveStream
from tests.live.report import GateReport

from talktoharnesses.domain.events import ConversationEvent


def make_event(conversation_id: UUID, sequence: int, payload: Any) -> ConversationEvent:
    return ConversationEvent(
        conversation_id=conversation_id,
        sequence=sequence,
        timestamp=datetime.now(UTC),
        type=payload.type,
        payload=payload,
    )


def replay(items: list[ConversationEvent]) -> AsyncIterator[ConversationEvent]:
    async def _events() -> AsyncIterator[ConversationEvent]:
        for item in items:
            yield item

    return _events()


def live_stream(
    items: AsyncIterator[ConversationEvent],
    on_event: Callable[[ConversationEvent], Awaitable[None]],
    report: GateReport | None = None,
) -> LiveStream:
    """A stream over ``items``; a reopen reads on from where they stopped."""
    return LiveStream(lambda _sequence: items, on_event, report)
