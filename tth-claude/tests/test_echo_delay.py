"""The echo adapter's delay directive keeps a turn in flight for restart tests."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from tth_types.adapter import HarnessSession, TurnRequest
from tth_types.enums import HarnessKind
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    TurnCompletedPayload,
)

from tth_claude.testing import EchoAdapter


def _session() -> HarnessSession:
    return HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="echo",
    )


async def _drain(adapter: EchoAdapter, session: HarnessSession) -> list[object]:
    events: list[object] = []
    async for item in adapter.events(session):
        events.append(item)
        if isinstance(item, TurnCompletedPayload):
            return events
    return events


@pytest.mark.asyncio
async def test_delayed_turn_queues_its_first_delta_and_completes_later() -> None:
    adapter = EchoAdapter()
    session = _session()

    await adapter.submit(
        session, TurnRequest(turn_id=uuid4(), prompt="[echo-delay=0.05] restart probe")
    )
    queued = [adapter._queue.get_nowait() for _ in range(adapter._queue.qsize())]
    events = queued + await asyncio.wait_for(_drain(adapter, session), timeout=1.0)

    deltas = [e.text for e in events if isinstance(e, AssistantMessageDeltaPayload)]
    completed = [e.text for e in events if isinstance(e, AssistantMessageCompletedPayload)]
    assert [type(e).__name__ for e in queued] == [
        "AssistantMessageStartedPayload",
        "AssistantMessageDeltaPayload",
    ]
    assert deltas == ["echo: ", "restart probe"]
    assert completed == ["echo: restart probe"]


@pytest.mark.asyncio
async def test_closing_cancels_a_delayed_turn() -> None:
    adapter = EchoAdapter()
    session = _session()
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="[echo-delay=30] slow"))
    pending = list(adapter._delayed)

    await adapter.close(session)
    await asyncio.gather(*pending, return_exceptions=True)

    assert [task.cancelled() for task in pending] == [True]


@pytest.mark.asyncio
async def test_an_undelayed_turn_completes_at_once() -> None:
    adapter = EchoAdapter()
    session = _session()
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hello"))

    events = await asyncio.wait_for(_drain(adapter, session), timeout=1.0)

    assert [e.text for e in events if isinstance(e, AssistantMessageDeltaPayload)] == [
        "echo: hello"
    ]
