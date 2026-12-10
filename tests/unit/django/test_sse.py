"""SSE replay, reconciliation, and soft-delete regressions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest

from talktoharnesses.application.publisher import ConversationWakeup
from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.django.api import sse
from talktoharnesses.django.api.sse import (
    _bounded_replay,
    iter_sse,
    open_sse_stream,
)
from talktoharnesses.domain import new_conversation_state
from talktoharnesses.domain.events import (
    ConversationEvent,
    ConversationMetadataChangedPayload,
    TurnStartedPayload,
)
from talktoharnesses.domain.models import ConversationSnapshot


def _event(conversation_id: UUID, sequence: int) -> ConversationEvent:
    return ConversationEvent(
        conversation_id=conversation_id,
        sequence=sequence,
        timestamp=datetime(2026, 8, 8, tzinfo=UTC),
        type="turn_started",
        payload=TurnStartedPayload(turn_id=uuid4()),
    )


class _Service:
    def __init__(
        self,
        conversation_id: UUID,
        *,
        high_waters: Sequence[int],
        events: Sequence[ConversationEvent] = (),
        wakeups: Sequence[int] = (),
        defer_first_replay: bool = False,
    ) -> None:
        self.conversation_id = conversation_id
        self.high_waters = list(high_waters)
        self.events = tuple(events)
        self.wakeups = tuple(wakeups)
        self.defer_first_replay = defer_first_replay
        self.replay_calls = 0
        state = new_conversation_state(
            owner_id="owner",
            now=datetime(2026, 8, 8, tzinfo=UTC),
            conversation_id=conversation_id,
        )
        from talktoharnesses.domain.models import ConversationDetail

        self.snapshot = ConversationSnapshot(
            sequence=max(high_waters, default=0),
            detail=ConversationDetail(conversation=state.conversation),
        )
        self.publisher = self

    async def get_conversation(self, owner_id: str, conversation_id: UUID) -> object:
        return object()

    async def get_stream_high_water_sequence(
        self,
        owner_id: str,
        conversation_id: UUID,
    ) -> int:
        if len(self.high_waters) > 1:
            return self.high_waters.pop(0)
        return self.high_waters[0]

    async def replay_stream(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        after_sequence: int,
        event_count_limit: int,
        byte_limit: int,
        include_deleted: bool = True,
    ) -> tuple[int, Sequence[ConversationEvent]]:
        high_water = await self.get_stream_high_water_sequence(owner_id, conversation_id)
        self.replay_calls += 1
        if after_sequence >= high_water or (self.defer_first_replay and self.replay_calls == 1):
            return high_water, ()
        return high_water, tuple(event for event in self.events if event.sequence > after_sequence)

    async def get_stream_snapshot(
        self,
        owner_id: str,
        conversation_id: UUID,
    ) -> ConversationSnapshot:
        return self.snapshot

    def subscribe(self, conversation_id: UUID) -> AsyncIterator[ConversationWakeup]:
        async def generate() -> AsyncIterator[ConversationWakeup]:
            for sequence in self.wakeups:
                yield ConversationWakeup(conversation_id=conversation_id, sequence=sequence)

        return generate()


@pytest.mark.asyncio
@pytest.mark.parametrize("events", [(), ("prefix",)])
async def test_incomplete_replay_uses_snapshot_even_below_count_cap(
    events: tuple[str, ...],
) -> None:
    conversation_id = uuid4()
    replay = (_event(conversation_id, 1),) if events else ()
    service = _Service(conversation_id, high_waters=(2,), events=replay)

    frames, sequence, deleted = await _bounded_replay(
        cast(TalkToHarnessesService, service),
        owner_id="owner",
        conversation_id=conversation_id,
        after=0,
    )

    assert "event: snapshot" in frames[0]
    assert sequence == 2
    assert deleted is False


@pytest.mark.asyncio
async def test_incomplete_replay_uses_deleted_stream_snapshot() -> None:
    conversation_id = uuid4()
    service = _Service(conversation_id, high_waters=(1,))
    conversation = service.snapshot.detail.conversation.model_copy(
        update={"deleted_at": datetime(2026, 8, 8, tzinfo=UTC)}
    )
    service.snapshot = service.snapshot.model_copy(
        update={"detail": service.snapshot.detail.model_copy(update={"conversation": conversation})}
    )

    frames, sequence, deleted = await _bounded_replay(
        cast(TalkToHarnessesService, service),
        owner_id="owner",
        conversation_id=conversation_id,
        after=0,
    )

    assert "event: snapshot" in frames[0]
    assert sequence == 1
    assert deleted is True


@pytest.mark.asyncio
async def test_stale_wakeup_does_not_replay_until_high_water_advances() -> None:
    conversation_id = uuid4()
    service = _Service(
        conversation_id,
        high_waters=(0, 1),
        events=(_event(conversation_id, 1),),
        wakeups=(0, 1),
        defer_first_replay=True,
    )
    stream = cast(
        AsyncGenerator[str, None],
        iter_sse(
            cast(TalkToHarnessesService, service),
            owner_id="owner",
            conversation_id=conversation_id,
            last_event_id=0,
        ),
    )

    assert "event: sync" in await anext(stream)
    assert service.replay_calls == 1
    assert "event: turn_started" in await anext(stream)
    assert service.replay_calls == 2
    await stream.aclose()


@pytest.mark.asyncio
async def test_keepalive_does_not_replay_persistence() -> None:
    conversation_id = uuid4()
    service = _Service(conversation_id, high_waters=(0,))

    async def hang(_conversation_id: UUID) -> AsyncIterator[ConversationWakeup]:
        await asyncio.Event().wait()
        yield ConversationWakeup(conversation_id=_conversation_id, sequence=0)

    service.subscribe = hang  # type: ignore[method-assign]
    stream = cast(
        AsyncGenerator[str, None],
        iter_sse(
            cast(TalkToHarnessesService, service),
            owner_id="owner",
            conversation_id=conversation_id,
            last_event_id=0,
        ),
    )
    with patch("talktoharnesses.django.api.sse._KEEPALIVE_S", 0.05):
        assert "event: sync" in await anext(stream)
        assert await anext(stream) == ": keepalive\n\n"
    assert service.replay_calls == 1
    await stream.aclose()


@pytest.mark.asyncio
async def test_existing_stream_receives_soft_delete_event_then_closes() -> None:
    conversation_id = uuid4()
    deleted = ConversationEvent(
        conversation_id=conversation_id,
        sequence=1,
        timestamp=datetime(2026, 8, 8, tzinfo=UTC),
        type="conversation_metadata_changed",
        payload=ConversationMetadataChangedPayload(deleted_at=datetime(2026, 8, 8, tzinfo=UTC)),
    )
    service = _Service(conversation_id, high_waters=(1,), events=(deleted,))
    stream = iter_sse(
        cast(TalkToHarnessesService, service),
        owner_id="owner",
        conversation_id=conversation_id,
        last_event_id=0,
    )

    assert "event: conversation_metadata_changed" in await anext(stream)
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


class _Connections:
    """Counts the stream's connection closes in place of Django's."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, vendor: str) -> None:
        self.closes = 0
        monkeypatch.setattr(sse, "close_idle_db", self._close)
        monkeypatch.setattr(sse.connections[sse.DEFAULT_DB_ALIAS], "vendor", vendor)

    async def _close(self) -> None:
        self.closes += 1


class _OneWakeup:
    """A subscription that wakes the stream once ``gate`` is set and then stays
    silent; unlike a generator it survives the stream's keepalive timeouts."""

    def __init__(self, conversation_id: UUID, gate: asyncio.Event) -> None:
        self._conversation_id = conversation_id
        self._gate = gate
        self._woken = False

    def __aiter__(self) -> _OneWakeup:
        return self

    async def __anext__(self) -> ConversationWakeup:
        if self._woken:
            await asyncio.Event().wait()
        await self._gate.wait()
        self._woken = True
        return ConversationWakeup(conversation_id=self._conversation_id, sequence=2)


def _two_batch_stream(
    conversation_id: UUID, gate: asyncio.Event
) -> tuple[_Service, AsyncGenerator[str, None]]:
    """A stream that replays one event at once and a second after ``gate``,
    then stays open with nothing to send."""
    service = _Service(
        conversation_id,
        high_waters=(1, 2),
        events=(_event(conversation_id, 1), _event(conversation_id, 2)),
    )
    events = service.events

    async def replay(
        owner_id: str,
        conversation_id: UUID,
        *,
        after_sequence: int,
        event_count_limit: int,
        byte_limit: int,
        include_deleted: bool = True,
    ) -> tuple[int, Sequence[ConversationEvent]]:
        high_water = await service.get_stream_high_water_sequence(owner_id, conversation_id)
        service.replay_calls += 1
        return high_water, tuple(
            e for e in events if after_sequence < e.sequence <= service.replay_calls
        )

    service.replay_stream = replay  # type: ignore[method-assign]
    service.subscribe = lambda _conversation_id: _OneWakeup(conversation_id, gate)  # type: ignore[method-assign]
    stream = cast(
        AsyncGenerator[str, None],
        iter_sse(
            cast(TalkToHarnessesService, service),
            owner_id="owner",
            conversation_id=conversation_id,
            last_event_id=0,
        ),
    )
    return service, stream


@pytest.mark.asyncio
async def test_sqlite_stream_closes_its_connection_after_every_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connections = _Connections(monkeypatch, vendor="sqlite")
    gate = asyncio.Event()
    _service, stream = _two_batch_stream(uuid4(), gate)

    assert "id: 1" in await anext(stream)
    assert "event: sync" in await anext(stream)
    # The request's connection before the stream, then the first replay's.
    assert connections.closes == 2
    gate.set()
    assert "id: 2" in await anext(stream)
    assert connections.closes == 3
    await stream.aclose()
    assert connections.closes == 3


@pytest.mark.asyncio
async def test_postgresql_stream_keeps_its_connection_until_it_goes_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before 2026-11-17 every replay closed the connection, so each batch of
    a streamed reply opened a new one."""
    connections = _Connections(monkeypatch, vendor="postgresql")
    gate = asyncio.Event()
    service, stream = _two_batch_stream(uuid4(), gate)

    with patch("talktoharnesses.django.api.sse._KEEPALIVE_S", 0.05):
        assert "id: 1" in await anext(stream)
        assert "event: sync" in await anext(stream)
        gate.set()
        assert "id: 2" in await anext(stream)
        assert service.replay_calls == 2
        assert connections.closes == 0

        # Quiet for a keepalive interval: the connection goes back, once.
        assert await anext(stream) == ": keepalive\n\n"
        assert connections.closes == 1
        assert await anext(stream) == ": keepalive\n\n"
        assert connections.closes == 1
    await stream.aclose()
    assert connections.closes == 1


@pytest.mark.asyncio
async def test_postgresql_stream_closes_its_connection_when_it_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connections = _Connections(monkeypatch, vendor="postgresql")
    _service, stream = _two_batch_stream(uuid4(), asyncio.Event())

    assert "id: 1" in await anext(stream)
    assert "event: sync" in await anext(stream)
    assert connections.closes == 0
    await stream.aclose()
    assert connections.closes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("vendor", "closes"), [("sqlite", 1), ("postgresql", 0)])
async def test_only_sqlite_drops_the_request_s_connection_before_the_stream_replays(
    monkeypatch: pytest.MonkeyPatch, vendor: str, closes: int
) -> None:
    connections = _Connections(monkeypatch, vendor=vendor)
    service, stream = _two_batch_stream(uuid4(), asyncio.Event())
    replay = service.replay_stream
    closed_before: list[int] = []

    async def counted(*args: Any, **kwargs: Any) -> tuple[int, Sequence[ConversationEvent]]:
        closed_before.append(connections.closes)
        return await replay(*args, **kwargs)

    service.replay_stream = counted  # type: ignore[method-assign]
    assert "id: 1" in await anext(stream)
    assert closed_before == [closes]
    await stream.aclose()


@pytest.mark.asyncio
async def test_open_sse_stream_aclose_before_first_next_releases_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connections = _Connections(monkeypatch, vendor="postgresql")
    cid = uuid4()
    subscription_closed = False

    class _TrackedSub:
        def __aiter__(self) -> _TrackedSub:
            return self

        async def __anext__(self) -> ConversationWakeup:
            await asyncio.Event().wait()
            raise StopAsyncIteration

        async def aclose(self) -> None:
            nonlocal subscription_closed
            subscription_closed = True

    service = _Service(cid, high_waters=(1,), events=(_event(cid, 1),))
    service.subscribe = lambda _cid: _TrackedSub()  # type: ignore[method-assign]

    stream = await open_sse_stream(
        cast(TalkToHarnessesService, service),
        owner_id="owner",
        conversation_id=cid,
        last_event_id=0,
    )
    assert connections.closes == 0
    assert not subscription_closed
    # Close without ever iterating the stream: both DB connection and broker subscription close.
    await cast(Any, stream).aclose()
    assert connections.closes == 1
    assert subscription_closed
    # Idempotent second close.
    await cast(Any, stream).aclose()
    assert connections.closes == 1
