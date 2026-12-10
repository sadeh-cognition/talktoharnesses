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
    initial: bool = False,
) -> tuple[list[str], int, bool]:
    """Return frames and new last_sent after replay-or-snapshot (no sync)."""
    if initial:
        high_water, replayed = await service.replay_initial_stream(
            owner_id,
            conversation_id,
            after_sequence=after,
            event_count_limit=_EVENT_COUNT_LIMIT + 1,
            byte_limit=_BYTE_LIMIT + 1,
        )
    else:
        high_water, replayed = await service.replay_stream(
            owner_id,
            conversation_id,
            after_sequence=after,
            event_count_limit=_EVENT_COUNT_LIMIT + 1,
            byte_limit=_BYTE_LIMIT + 1,
        )
    if after <= high_water:
        events = list(replayed)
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


class _StreamConnection:
    """When a stream gives its database connection back.

    A live SSE request must not hold SQLite, so there the stream gives the
    request's connection back before it starts and after every replay.
    PostgreSQL is not held by an idle connection (the stream's reads run in
    autocommit and leave no transaction or cursor open), while closing it
    made every batch of a streamed reply pay for a new connection: a backend
    process and an authentication, several times a second. There the
    connection stays open while events come and goes back once the stream
    has been quiet for a keepalive interval, and when it ends: only streams
    with recent events hold a connection, never every open one.
    """

    def __init__(self) -> None:
        self._keeps = connections[DEFAULT_DB_ALIAS].vendor == "postgresql"
        # The request's reads before the stream left its connection open.
        self._open = True

    async def start(self) -> None:
        """Before the stream's first replay."""
        if not self._keeps:
            await self._release()

    async def after_replay(self) -> None:
        if self._keeps:
            self._open = True
        else:
            await self._release()

    async def on_quiet(self) -> None:
        if self._keeps and self._open:
            await self._release()

    async def close(self) -> None:
        if self._open:
            with contextlib.suppress(Exception):
                await self._release()

    async def _release(self) -> None:
        self._open = False
        await close_idle_db()


async def _replay_and_release(
    service: TalkToHarnessesService,
    connection: _StreamConnection,
    *,
    owner_id: str,
    conversation_id: UUID,
    after: int,
    initial: bool = False,
) -> tuple[list[str], int, bool]:
    try:
        return await _bounded_replay(
            service,
            owner_id=owner_id,
            conversation_id=conversation_id,
            after=after,
            initial=initial,
        )
    finally:
        await connection.after_replay()


async def open_sse_stream(
    service: TalkToHarnessesService,
    *,
    owner_id: str,
    conversation_id: UUID,
    last_event_id: int,
) -> AsyncIterator[str]:
    """Authorize, subscribe, and perform the initial replay before streaming headers.

    Combining the existence/ownership check with the first replay avoids a
    duplicate ``ConversationAggregate`` read on every SSE connect while still
    surfacing HTTP 404 for missing, foreign, or already soft-deleted
    conversations before a ``StreamingHttpResponse`` is returned.
    """
    publisher = service.publisher
    subscribe = getattr(publisher, "subscribe", None)
    if not callable(subscribe):
        raise DomainError(ErrorCode.INVALID_STATE, "event broker is not available")

    from typing import cast

    subscription = cast(AsyncIterator[ConversationWakeup], subscribe(conversation_id))
    connection = _StreamConnection()
    try:
        await connection.start()
        aiter = subscription.__aiter__()
        initial_frames, last_sent, deleted = await _replay_and_release(
            service,
            connection,
            owner_id=owner_id,
            conversation_id=conversation_id,
            after=last_event_id,
            initial=True,
        )
    except BaseException:
        await connection.close()
        aclose = getattr(subscription, "aclose", None)
        if callable(aclose):
            with contextlib.suppress(Exception):
                await cast_awaitable(aclose())
        raise

    return _live_sse(
        service,
        owner_id=owner_id,
        conversation_id=conversation_id,
        subscription=subscription,
        aiter=aiter,
        connection=connection,
        initial_frames=initial_frames,
        last_sent=last_sent,
        deleted=deleted,
    )


async def _live_sse(
    service: TalkToHarnessesService,
    *,
    owner_id: str,
    conversation_id: UUID,
    subscription: AsyncIterator[ConversationWakeup],
    aiter: AsyncIterator[ConversationWakeup],
    connection: _StreamConnection,
    initial_frames: list[str],
    last_sent: int,
    deleted: bool,
) -> AsyncIterator[str]:
    try:
        for frame in initial_frames:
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
        await connection.start()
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
