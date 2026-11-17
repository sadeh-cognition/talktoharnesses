"""Replay-safe SSE stream for conversation events."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from uuid import UUID

from asgiref.sync import sync_to_async
from django.db import DEFAULT_DB_ALIAS, connections

from talktoharnesses.application.publisher import ConversationWakeup
from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import ConversationEvent, ConversationMetadataChangedPayload
from talktoharnesses.domain.models import ConversationSnapshot, SyncProjection

logger = logging.getLogger(__name__)

_EVENT_COUNT_LIMIT = 5000
_BYTE_LIMIT = 5 * 1024 * 1024
_KEEPALIVE_S = 15.0


def parse_last_event_id(value: str | None) -> int:
    if value is None or value == "":
        return 0
    try:
        seq = int(value)
    except (TypeError, ValueError) as exc:
        raise DomainError(ErrorCode.INVALID_STATE, "invalid Last-Event-ID") from exc
    if seq < 0:
        raise DomainError(ErrorCode.INVALID_STATE, "invalid Last-Event-ID")
    return seq


def _frame(*, event: str, data: str, event_id: int | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    for part in data.split("\n"):
        lines.append(f"data: {part}")
    lines.append("")
    return "\n".join(lines) + "\n"


def _event_frame(event: ConversationEvent, data: str) -> str:
    return _frame(event=event.type, data=data, event_id=event.sequence)


def _snapshot_frame(snapshot: ConversationSnapshot) -> str:
    return _frame(
        event="snapshot",
        data=snapshot.model_dump_json(),
        event_id=snapshot.sequence,
    )


def _sync_frame(sequence: int) -> str:
    return _frame(
        event="sync",
        data=SyncProjection(sequence=sequence).model_dump_json(),
        event_id=sequence,
    )


def _keepalive_frame() -> str:
    return ": keepalive\n\n"


def _exceeds_caps(
    events: list[ConversationEvent], encoded: list[str], *, after: int, high_water: int
) -> bool:
    if len(events) > _EVENT_COUNT_LIMIT:
        return True
    total = 0
    for data in encoded:
        size = len(data.encode("utf-8"))
        if size > _BYTE_LIMIT or total + size > _BYTE_LIMIT:
            return True
        total += size
    replayed_through = events[-1].sequence if events else after
    return replayed_through < high_water


async def _bounded_replay(
    service: TalkToHarnessesService,
    *,
    owner_id: str,
    conversation_id: UUID,
    after: int,
) -> tuple[list[str], int, bool]:
    """Return frames and new last_sent after replay-or-snapshot (no sync)."""
    high_water = await service.get_stream_high_water_sequence(owner_id, conversation_id)
    if after <= high_water:
        events = list(
            await service.replay_stream_events(
                owner_id,
                conversation_id,
                after_sequence=after,
                event_count_limit=_EVENT_COUNT_LIMIT + 1,
                byte_limit=_BYTE_LIMIT + 1,
            )
        )
        # Serialize once: the same JSON feeds the byte cap and the frame body.
        encoded = [event.model_dump_json() for event in events]
        if not _exceeds_caps(events, encoded, after=after, high_water=high_water):
            frames = [_event_frame(e, data) for e, data in zip(events, encoded, strict=True)]
            last_sent = events[-1].sequence if events else after
            deleted = any(
                isinstance(event.payload, ConversationMetadataChangedPayload)
                and event.payload.deleted_at is not None
                for event in events
            )
            return frames, last_sent, deleted

    snapshot = await service.get_stream_snapshot(owner_id, conversation_id)
    deleted = snapshot.detail.conversation.deleted_at is not None
    return [_snapshot_frame(snapshot)], snapshot.sequence, deleted


async def close_idle_db() -> None:
    """Drop the request thread's connections."""
    await sync_to_async(connections.close_all, thread_sensitive=True)()


def _keeps_connection_while_streaming() -> bool:
    """Whether a stream's connection may stay open between its replays.

    A live SSE request must not hold SQLite, so there every replay closes its
    connection. PostgreSQL is not held by an idle connection (the stream's
    reads run in autocommit and leave no transaction or cursor open), while
    closing it made every batch of a streamed reply pay for a new connection:
    a backend process and an authentication, several times a second.
    """
    return connections[DEFAULT_DB_ALIAS].vendor == "postgresql"


async def release_stream_db() -> None:
    """Close the request thread's connections unless the stream keeps its own."""
    if not _keeps_connection_while_streaming():
        await close_idle_db()


class _StreamConnection:
    """When a stream gives its database connection back.

    Where streams keep their connection (``_keeps_connection_while_streaming``),
    it stays open while events come and goes back once the stream has been
    quiet for a keepalive interval, and when it ends: only streams with recent
    events hold a connection, never every open one. Elsewhere every replay
    gives it back.
    """

    def __init__(self) -> None:
        self._keeps = _keeps_connection_while_streaming()
        self._open = self._keeps

    async def after_replay(self) -> None:
        if self._keeps:
            self._open = True
        else:
            await close_idle_db()

    async def on_quiet(self) -> None:
        if self._open:
            self._open = False
            await close_idle_db()

    async def close(self) -> None:
        if self._open:
            self._open = False
            with contextlib.suppress(Exception):
                await close_idle_db()


async def _replay_and_release(
    service: TalkToHarnessesService,
    connection: _StreamConnection,
    *,
    owner_id: str,
    conversation_id: UUID,
    after: int,
) -> tuple[list[str], int, bool]:
    try:
        return await _bounded_replay(
            service,
            owner_id=owner_id,
            conversation_id=conversation_id,
            after=after,
        )
    finally:
        await connection.after_replay()


async def iter_sse(
    service: TalkToHarnessesService,
    *,
    owner_id: str,
    conversation_id: UUID,
    last_event_id: int,
) -> AsyncIterator[str]:
    """Yield SSE frames: replay|snapshot → sync → live (until cancelled)."""
    publisher = service.publisher
    subscribe = getattr(publisher, "subscribe", None)
    if not callable(subscribe):
        raise DomainError(ErrorCode.INVALID_STATE, "event broker is not available")

    from typing import cast

    subscription = cast(AsyncIterator[ConversationWakeup], subscribe(conversation_id))
    last_sent = last_event_id
    connection = _StreamConnection()
    try:
        # Open subscription before reading replay state (close race).
        aiter = subscription.__aiter__()

        frames, last_sent, deleted = await _replay_and_release(
            service,
            connection,
            owner_id=owner_id,
            conversation_id=conversation_id,
            after=last_event_id,
        )
        for frame in frames:
            yield frame
        if deleted:
            return
        yield _sync_frame(last_sent)

        while True:
            try:
                wakeup = await asyncio.wait_for(aiter.__anext__(), timeout=_KEEPALIVE_S)
            except TimeoutError:
                await connection.on_quiet()
                yield _keepalive_frame()
                continue
            except StopAsyncIteration:
                break
            if wakeup.sequence <= last_sent:
                continue
            frames, last_sent, deleted = await _replay_and_release(
                service,
                connection,
                owner_id=owner_id,
                conversation_id=conversation_id,
                after=last_sent,
            )
            for frame in frames:
                yield frame
            if deleted:
                return
    except asyncio.CancelledError:
        raise
    finally:
        await connection.close()
        aclose = getattr(subscription, "aclose", None)
        if callable(aclose):
            with contextlib.suppress(Exception):
                await cast_awaitable(aclose())


async def cast_awaitable(value: object) -> None:
    from collections.abc import Awaitable
    from typing import cast

    if value is not None:
        await cast(Awaitable[object], value)
