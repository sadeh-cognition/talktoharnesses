"""SSE stream transport, reconnection, and frame decoding for remote split sessions."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

import httpx
from tth_types.adapter import HarnessInteractionRequest, HarnessSession
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.split_api import (
    FRAME_END,
    FRAME_HARNESS_EVENT,
    FRAME_INTERACTION,
    FRAME_PROCESS,
    HarnessEventFrame,
    InteractionFrame,
    ProcessFrame,
)

from talktoharnesses._sse import SseDecoder
from talktoharnesses.domain.events import HarnessEvent
from talktoharnesses.remote.handle import RemoteProcessHandle
from talktoharnesses.remote.split_errors import SplitDeliveryUncertain, raise_split_error

logger = logging.getLogger(__name__)

# The waits after attempts to open a split session's stream that brought no
# frame: the session still counts its previous subscriber as attached, the
# split could not be reached, or the stream dropped again at once. A split
# notices a dropped stream when it next writes to it, a keepalive after 15 s
# at the latest, so the 23.5 s these add up to leave it time to do so.
_REATTACH_RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0, 8.0, 8.0)
# A stream that stayed open this long worked, whether or not a frame came (a
# turn waiting on an approval sends none): its drop is not counted with the
# ones before it.
_STREAM_HELD_SECONDS = 10.0
_STREAM_TIMEOUT = httpx.Timeout(30.0, connect=10.0, read=None)


class ReopenWaits:
    """The waits one stream of a split session has left (``_REATTACH_RETRY_DELAYS``).

    Every attempt that brings no frame takes the next one, be it refused or a
    stream that drops at once; a stream that worked gives them all back.
    """

    def __init__(self) -> None:
        self._left = iter(_REATTACH_RETRY_DELAYS)

    def next(self) -> float | None:
        """The next wait, or None once they are spent."""
        return next(self._left, None)

    def reset(self) -> None:
        self._left = iter(_REATTACH_RETRY_DELAYS)


@dataclass(slots=True)
class AdapterSession:
    """Mutable per-session state shared between ``RemoteHarnessAdapter`` and its stream."""

    session_id: UUID
    binding_id: UUID
    last_frame_id: int = 0
    handle: RemoteProcessHandle | None = None
    pending_replay: httpx.Response | None = None


class _StreamHost(Protocol):
    kind: HarnessKind

    @property
    def _closed(self) -> bool: ...

    @property
    def _session(self) -> AdapterSession | None: ...

    def _record_seen(
        self,
        native_ids: tuple[str, ...],
        stream_offsets: tuple[str, ...],
    ) -> None: ...

    async def _client_for_split(self) -> httpx.AsyncClient: ...

    @property
    def _sleep(self) -> Callable[[float], Awaitable[None]]: ...


async def open_event_stream(
    host: _StreamHost,
    sid: UUID,
    *,
    after: int | None,
) -> httpx.Response:
    """Open the split session's frame stream; ``after`` replays from a cursor."""
    client = await host._client_for_split()
    request = client.build_request(
        "GET",
        f"/v1/sessions/{sid}/events",
        params={"after": after} if after is not None else None,
        timeout=_STREAM_TIMEOUT,
    )
    try:
        response = await client.send(request, stream=True)
    except httpx.HTTPError as exc:
        raise SplitDeliveryUncertain(
            ErrorCode.PROTOCOL_ERROR,
            f"split event stream could not be opened: {exc}",
            details={"kind": host.kind.value},
        ) from exc
    if response.status_code >= 400:
        await response.aread()
        await response.aclose()
        raise_split_error(response)
    return response


async def open_event_stream_patiently(
    host: _StreamHost,
    sid: UUID,
    *,
    after: int | None,
    waits: ReopenWaits,
) -> httpx.Response:
    """Open the session's frame stream, asking again after each wait
    ``waits`` still has while the session counts its previous stream as
    attached or the split cannot be reached.

    ``after`` replays from a cursor. An attempt that failed may have been
    sent frames all the same, so the ones after it ask for everything
    since the last frame read. Raises what the last attempt raised;
    NOT_FOUND and INVALID_CURSOR at once, since the split then has nothing
    to continue from.
    """
    while True:
        try:
            return await open_event_stream(host, sid, after=after)
        except DomainError as error:
            asked_again = error.code is ErrorCode.CONVERSATION_BUSY or isinstance(
                error, SplitDeliveryUncertain
            )
            delay = waits.next() if asked_again else None
            if delay is None or host._closed:
                raise
            logger.warning(
                "split stream not open yet; retrying in %ss kind=%s session=%s error=%s",
                delay,
                host.kind.value,
                sid,
                error,
            )
            await host._sleep(delay)
            if host._closed:
                # Closed or detached while it waited: asking again would
                # open a client nothing closes any more.
                raise
            after = host._session.last_frame_id if host._session is not None else 0


def decode_frame(
    host: _StreamHost,
    event_name: str | None,
    data: str,
) -> HarnessEvent | HarnessInteractionRequest | None:
    if event_name == FRAME_HARNESS_EVENT:
        frame = HarnessEventFrame.model_validate_json(data)
        host._record_seen(frame.new_native_ids, frame.new_stream_offsets)
        return frame.item
    if event_name == FRAME_INTERACTION:
        interaction = InteractionFrame.model_validate_json(data)
        host._record_seen(interaction.new_native_ids, interaction.new_stream_offsets)
        return HarnessInteractionRequest(
            payload=interaction.payload,
            provider_correlation=interaction.provider_correlation,
        )
    if event_name == FRAME_PROCESS:
        process = ProcessFrame.model_validate_json(data)
        if host._session is not None and host._session.handle is not None:
            host._session.handle.on_frame(process)
        return None
    return None


async def read_stream(
    host: _StreamHost,
    response: httpx.Response,
    sid: UUID,
    frames: dict[str, int],
) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
    """What one stream of the session delivers, up to the split's end frame
    if it sends one; ``frames`` counts every frame read by its name.

    A stream gets its own decoder: a frame cut off by a drop is sent again
    on the stream that follows.
    """
    decoder = SseDecoder()
    async for chunk in response.aiter_bytes():
        for sse in decoder.feed(chunk):
            name = sse.event or "?"
            frames[name] = frames.get(name, 0) + 1
            if sse.id is not None and sse.id.isdigit() and host._session is not None:
                host._session.last_frame_id = int(sse.id)
            if sse.event == FRAME_END:
                return
            item = decode_frame(host, sse.event, sse.data)
            if isinstance(item, HarnessInteractionRequest):
                logger.info(
                    "split interaction received kind=%s session=%s id=%s",
                    host.kind.value,
                    sid,
                    item.payload.interaction_id,
                )
            if item is not None:
                yield item


async def stream_session_events(
    host: _StreamHost,
    active: AdapterSession,
    session: HarnessSession,
    *,
    sleep: Callable[[float], Awaitable[None]],
) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
    sid = active.session_id
    frames: dict[str, int] = {}
    outcome = "generator closed"
    logger.info(
        "split event stream opening kind=%s session=%s conversation=%s",
        host.kind.value,
        sid,
        session.conversation_id,
    )
    response, active.pending_replay = active.pending_replay, None
    # A session's first stream replays nothing; a later one resumes
    # after the last frame read.
    after = None if response is None else active.last_frame_id
    waits = ReopenWaits()
    try:
        while True:
            try:
                if response is None:
                    response = await open_event_stream_patiently(
                        host, sid, after=after, waits=waits
                    )
            except DomainError as error:
                if after is None and not isinstance(error, SplitDeliveryUncertain):
                    # The split refused the session's first stream.
                    raise
                # The session is gone, or the split stayed out of reach.
                outcome = f"{outcome}; not reopened: {error!r}"
                return
            opened, before = time.monotonic(), active.last_frame_id
            try:
                async for item in read_stream(host, response, sid, frames):
                    yield item
                outcome = "response ended"
            except httpx.HTTPError as exc:
                outcome = f"http error: {exc!r}"
            finally:
                await response.aclose()
            if FRAME_END in frames:
                # The split ended the session: nothing follows.
                outcome = "end frame"
                return
            # The stream dropped, but the split did not end the session:
            # its harness keeps running and it keeps the frames it
            # sent. Every frame read so far was handed on, so the
            # stream resumes after the last one, without loss or
            # repetition.
            response, after = None, active.last_frame_id
            delay: float | None = 0.0
            if after > before or time.monotonic() - opened >= _STREAM_HELD_SECONDS:
                waits.reset()
            else:
                delay = waits.next()
            if delay is None or host._closed:
                return
            logger.warning(
                "split event stream dropped kind=%s session=%s after=%s: %s; reopening in %ss",
                host.kind.value,
                sid,
                after,
                outcome,
                delay,
            )
            if delay:
                await sleep(delay)
                if host._closed:
                    return
    finally:
        logger.info(
            "split event stream closed kind=%s session=%s outcome=%s frames=%s",
            host.kind.value,
            sid,
            outcome,
            frames,
        )
        if active.handle is not None:
            active.handle.mark_stream_closed()
