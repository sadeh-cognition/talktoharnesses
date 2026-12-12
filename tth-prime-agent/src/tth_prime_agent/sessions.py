"""In-memory session store: one adapter, optional supervised process, one stream.

Sessions do not survive a service restart. A dropped SSE stream only detaches
its session: the harness keeps running and its frames stay retained, so a
restarted proxy can reattach and replay from its last committed frame. A
session left detached longer than the grace period is closed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Generic, Literal, NamedTuple, TypeVar, cast
from uuid import UUID, uuid4

from tth_types.adapter import (
    HarnessAdapter,
    HarnessInteractionRequest,
    HarnessSession,
    TurnRequest,
)
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import InteractionAnswer, LaunchSnapshot
from tth_types.split_api import (
    FRAME_END,
    FRAME_HARNESS_EVENT,
    FRAME_INTERACTION,
    FRAME_PROCESS,
    EndFrame,
    HarnessEventFrame,
    InteractionFrame,
    ProcessFrame,
    ProcessSnapshot,
)

from tth_prime_agent.runtime.handle import ProcessHandle
from tth_prime_agent.shared.policy import RuntimePolicy

logger = logging.getLogger(__name__)

# Bounded so a proxy that never drains cannot grow memory without limit; the
# pumps block on a full queue, which backpressures the harness stream.
_FRAME_QUEUE_MAXSIZE = 4096
# Sent frames kept for a reattaching proxy to replay.
_RETAINED_FRAMES = 4096
_DETACH_GRACE_ENV = "TTH_SPLIT_DETACH_GRACE_SECONDS"


class Frame(NamedTuple):
    id: int
    event: str
    data: str


SeenExport = Callable[[], tuple[frozenset[str], frozenset[str]]]


def _export_seen(adapter: HarnessAdapter) -> tuple[frozenset[str], frozenset[str]]:
    export = getattr(adapter, "export_seen", None)
    if callable(export):
        return cast(SeenExport, export)()
    return frozenset(), frozenset()


def process_snapshot(handle: ProcessHandle) -> ProcessSnapshot:
    return ProcessSnapshot(
        pid=handle.pid,
        returncode=handle.returncode,
        redacted_stderr_tail=handle.redacted_stderr_tail,
        forced=handle.forced,
        forced_reason=handle.forced_reason,
        stderr_truncated=handle.stderr_truncated,
        retained_stderr_bytes=handle.retained_stderr_bytes,
    )


def _delivery_finished(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        task.exception()  # Retrieve failures even if the HTTP caller disconnected.


_Request = TypeVar("_Request", TurnRequest, InteractionAnswer)


@dataclass(frozen=True, slots=True)
class _Delivery(Generic[_Request]):
    request: _Request
    task: asyncio.Task[None]


@dataclass(frozen=True, slots=True)
class _Unattached:
    pass


@dataclass(frozen=True, slots=True)
class _Attached:
    pass


@dataclass(frozen=True, slots=True)
class _Detached:
    expiry: asyncio.Task[None]


@dataclass(frozen=True, slots=True)
class _Closed:
    pass


_StreamState = _Unattached | _Attached | _Detached | _Closed
_UNATTACHED = _Unattached()
_ATTACHED = _Attached()
_CLOSED = _Closed()


def _join_delivery(
    prior: _Delivery[_Request] | None,
    request: _Request,
    deliver: Callable[[], Coroutine[Any, Any, None]],
    *,
    what: str,
) -> _Delivery[_Request]:
    """The delivery of ``request``: ``prior`` again for a duplicate, else a new one.

    The proxy sends a turn or an answer again when an attempt may not have
    reached the split (a gateway answering 502), so a duplicate joins the
    original delivery and replays its outcome, refusals included, and the
    request reaches the harness once; a changed one is refused. The delivery
    runs apart from its HTTP request: a lost request leaves it running, and a
    retry does not take a provider error for an acknowledgement.
    """
    if prior is None:
        task = asyncio.create_task(deliver())
        task.add_done_callback(_delivery_finished)
        return _Delivery(request=request, task=task)
    if prior.request != request:
        raise DomainError(ErrorCode.IDEMPOTENCY_CONFLICT, f"{what} changed")
    return prior


@dataclass
class SessionEntry:
    session_id: UUID
    adapter: HarnessAdapter
    session: HarnessSession
    launch: LaunchSnapshot
    handle: ProcessHandle | None = None
    queue: asyncio.Queue[Frame | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=_FRAME_QUEUE_MAXSIZE)
    )
    pump_task: asyncio.Task[None] | None = None
    process_pump_task: asyncio.Task[None] | None = None
    # Frame ids are assigned when a frame is queued, so they survive replay.
    next_frame_id: int = 1
    # Frames already written to a subscriber, oldest first.
    retained: deque[Frame] = field(default_factory=lambda: deque(maxlen=_RETAINED_FRAMES))
    last_sent_id: int = 0
    stream_state: _StreamState = _UNATTACHED

    # The latest turn submitted; the proxy submits a session's turns one at a time.
    turn: _Delivery[TurnRequest] | None = None
    answers: dict[UUID, _Delivery[InteractionAnswer]] = field(default_factory=dict)

    @property
    def stream_attached(self) -> bool:
        return isinstance(self.stream_state, _Attached)

    @property
    def closed(self) -> bool:
        return isinstance(self.stream_state, _Closed)

    @property
    def expiry(self) -> asyncio.Task[None] | None:
        return self.stream_state.expiry if isinstance(self.stream_state, _Detached) else None

    async def submit(self, request: TurnRequest) -> None:
        """Deliver a turn once however often it is sent (:func:`_join_delivery`)."""
        prior = (
            self.turn
            if self.turn is not None and self.turn.request.turn_id == request.turn_id
            else None
        )
        delivery = _join_delivery(
            prior,
            request,
            lambda: self.adapter.submit(self.session, request),
            what="turn submission",
        )
        self.turn = delivery
        await asyncio.shield(delivery.task)

    async def answer_interaction(self, answer: InteractionAnswer) -> None:
        """Deliver an answer once however often it is sent (:func:`_join_delivery`)."""
        delivery = _join_delivery(
            self.answers.get(answer.interaction_id),
            answer,
            lambda: self.adapter.answer_interaction(self.session, answer),
            what="interaction answer",
        )
        self.answers[answer.interaction_id] = delivery
        await asyncio.shield(delivery.task)

    def deliveries(self) -> list[asyncio.Task[None]]:
        """The turn and answer deliveries started on this session."""
        tasks = [delivery.task for delivery in self.answers.values()]
        if self.turn is not None:
            tasks.append(self.turn.task)
        return tasks

    def frame(self, event_name: str, data_json: str) -> Frame:
        frame_id = self.next_frame_id
        self.next_frame_id += 1
        return Frame(frame_id, event_name, data_json)

    async def enqueue(self, event_name: str, data_json: str) -> None:
        await self.queue.put(self.frame(event_name, data_json))

    def sent(self, frame: Frame) -> None:
        self.retained.append(frame)
        self.last_sent_id = frame.id

    @property
    def ended(self) -> bool:
        """Whether a subscriber was sent the end frame."""
        return bool(self.retained) and self.retained[-1].event == FRAME_END

    def frames_after(self, after: int) -> list[Frame]:
        """The sent frames a reattaching subscriber has not committed.

        Raises INVALID_CURSOR when frames after ``after`` are no longer retained
        or ``after`` was never sent.
        """
        replay = [frame for frame in self.retained if frame.id > after]
        # Sent frames carry consecutive ids, so the replay is complete exactly
        # when it starts at the frame right after the cursor.
        first = replay[0].id if replay else self.last_sent_id + 1
        if not 0 <= after <= self.last_sent_id or first != after + 1:
            raise DomainError(
                ErrorCode.INVALID_CURSOR,
                "split frames after this cursor are no longer retained",
                details={
                    "session_id": str(self.session_id),
                    "after": after,
                    "last_sent_id": self.last_sent_id,
                },
            )
        return replay

    def cancel_expiry(self) -> None:
        """Stop a pending expiry, unless it is the task closing the session."""
        if isinstance(self.stream_state, _Detached):
            task = self.stream_state.expiry
            if task is not asyncio.current_task():
                task.cancel()
            self.stream_state = _UNATTACHED

    def attach(self) -> None:
        self.cancel_expiry()
        self.stream_state = _ATTACHED

    def detach(self, expiry: asyncio.Task[None]) -> None:
        self.cancel_expiry()
        self.stream_state = _Detached(expiry=expiry)

    def mark_closed(self) -> None:
        self.cancel_expiry()
        self.stream_state = _CLOSED


class SessionStore:
    def __init__(self, *, policy: RuntimePolicy | None = None) -> None:
        self._policy = policy or RuntimePolicy()
        self._entries: dict[UUID, SessionEntry] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def add(
        self,
        adapter: HarnessAdapter,
        session: HarnessSession,
        launch: LaunchSnapshot,
        *,
        handle: ProcessHandle | None = None,
        session_id: UUID | None = None,
    ) -> SessionEntry:
        if len(self._entries) >= self._policy.max_runtimes:
            raise DomainError(
                ErrorCode.CONVERSATION_BUSY,
                "split session capacity reached",
                details={"max_sessions": self._policy.max_runtimes},
            )
        entry = SessionEntry(
            session_id=session_id or uuid4(),
            adapter=adapter,
            session=session,
            launch=launch,
            handle=handle,
        )
        self._entries[entry.session_id] = entry
        loop = asyncio.get_running_loop()
        entry.pump_task = loop.create_task(
            self._pump(entry),
            name=f"split-pump-{entry.session_id}",
        )
        if handle is not None:
            entry.process_pump_task = loop.create_task(
                self._process_pump(entry, handle),
                name=f"split-process-pump-{entry.session_id}",
            )
        return entry

    def attach_stream(
        self, session_id: UUID, *, after: int | None = None
    ) -> tuple[SessionEntry, list[Frame]]:
        """Attach the single subscriber and return the frames to replay first.

        ``after`` reattaches from the last frame the subscriber committed.
        """
        entry = self.get(session_id)
        if entry.stream_attached:
            raise DomainError(
                ErrorCode.CONVERSATION_BUSY,
                "split session already has an event subscriber",
                details={"session_id": str(session_id)},
            )
        replay = entry.frames_after(after) if after is not None else []
        entry.attach()
        return entry, replay

    async def release_stream(self, session_id: UUID) -> None:
        """Let the subscriber go.

        A session whose end frame was sent closes. Any other keeps its harness
        running for a reattach and closes after the detach grace period.
        """
        entry = self._entries.get(session_id)
        if entry is None or entry.closed:
            return
        grace = self._policy.detach_grace
        if entry.ended or grace <= 0:
            await self.close(session_id, reason="stream_ended")
            return
        if isinstance(entry.stream_state, _Detached):
            return
        logger.info("session %s detached; closing in %.0fs unless reattached", session_id, grace)
        entry.detach(asyncio.create_task(self._expire(session_id, grace)))

    async def _expire(self, session_id: UUID, grace: float) -> None:
        await asyncio.sleep(grace)
        await self.close(session_id, reason="stream_ended")

    async def close_binding(self, conversation_id: UUID, binding_id: UUID) -> None:
        for entry in tuple(self._entries.values()):
            if (
                entry.session.conversation_id == conversation_id
                and entry.session.binding_id == binding_id
            ):
                await self.close(entry.session_id, reason="terminated")

    def get(self, session_id: UUID) -> SessionEntry:
        entry = self._entries.get(session_id)
        if entry is None:
            raise DomainError(
                ErrorCode.NOT_FOUND,
                "split session not found",
                details={"session_id": str(session_id)},
            )
        return entry

    async def close(
        self,
        session_id: UUID,
        *,
        reason: Literal["closed", "stream_ended", "terminated"] = "closed",
    ) -> None:
        entry = self._entries.pop(session_id, None)
        if entry is None or entry.closed:
            return
        entry.mark_closed()
        deliveries = entry.deliveries()
        for task in deliveries:
            task.cancel()
        await asyncio.gather(*deliveries, return_exceptions=True)
        try:
            await asyncio.wait_for(
                entry.adapter.close(entry.session),
                timeout=self._policy.graceful_close_timeout,
            )
        except (TimeoutError, Exception):  # noqa: BLE001
            if entry.handle is not None:
                with contextlib.suppress(Exception):
                    await entry.handle.force_terminate(reason="graceful_close_timeout")
        else:
            if entry.handle is not None:
                with contextlib.suppress(Exception):
                    await entry.handle.close()
        tasks = [task for task in (entry.pump_task, entry.process_pump_task) if task is not None]
        if tasks:
            _, pending = await asyncio.wait(
                tasks,
                timeout=0 if entry.queue.full() else self._policy.graceful_close_timeout,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        drop_count = (
            max(0, entry.queue.qsize() + 2 - entry.queue.maxsize) if entry.queue.maxsize > 0 else 0
        )
        for _ in range(drop_count):
            entry.queue.get_nowait()
        entry.queue.put_nowait(entry.frame(FRAME_END, EndFrame(reason=reason).model_dump_json()))
        entry.queue.put_nowait(None)

    async def terminate(self, session_id: UUID, *, reason: str | None) -> None:
        """Force-kill the supervised process, then settle the session."""
        entry = self._entries.get(session_id)
        if entry is None:
            raise DomainError(
                ErrorCode.NOT_FOUND,
                "split session not found",
                details={"session_id": str(session_id)},
            )
        if entry.handle is not None:
            with contextlib.suppress(Exception):
                await entry.handle.force_terminate(reason=reason or "forced")
        await self.close(session_id, reason="terminated")

    async def shutdown(self) -> None:
        for session_id in list(self._entries):
            await self.close(session_id, reason="terminated")

    async def _pump(self, entry: SessionEntry) -> None:
        """Forward normalized harness output as SSE frames with dedupe deltas."""
        before_ids, before_offsets = _export_seen(entry.adapter)
        forwarded = 0
        logger.info("session pump started for %s", entry.session_id)
        try:
            async for item in entry.adapter.events(entry.session):
                forwarded += 1
                if isinstance(item, HarnessInteractionRequest):
                    logger.info(
                        "session %s forwarding interaction %s kind=%s",
                        entry.session_id,
                        item.payload.interaction_id,
                        item.payload.kind.value,
                    )
                elif entry.queue.qsize() >= entry.queue.maxsize // 2 and forwarded % 100 == 0:
                    logger.warning(
                        "session %s frame queue backing up: %d/%d frames waiting for the proxy",
                        entry.session_id,
                        entry.queue.qsize(),
                        entry.queue.maxsize,
                    )
                after_ids, after_offsets = _export_seen(entry.adapter)
                new_ids = tuple(sorted(after_ids - before_ids))
                new_offsets = tuple(sorted(after_offsets - before_offsets))
                before_ids, before_offsets = after_ids, after_offsets
                if isinstance(item, HarnessInteractionRequest):
                    frame_json = InteractionFrame(
                        payload=item.payload,
                        provider_correlation=item.provider_correlation,
                        new_native_ids=new_ids,
                        new_stream_offsets=new_offsets,
                    ).model_dump_json()
                    await entry.enqueue(FRAME_INTERACTION, frame_json)
                else:
                    frame_json = HarnessEventFrame(
                        item=item,
                        new_native_ids=new_ids,
                        new_stream_offsets=new_offsets,
                    ).model_dump_json()
                    await entry.enqueue(FRAME_HARNESS_EVENT, frame_json)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("session pump failed for %s", entry.session_id)
        logger.info(
            "session pump ended for %s after %d items (closed=%s)",
            entry.session_id,
            forwarded,
            entry.closed,
        )
        if not entry.closed:
            await entry.enqueue(FRAME_END, EndFrame(reason="stream_ended").model_dump_json())
            await entry.queue.put(None)

    async def _process_pump(self, entry: SessionEntry, handle: ProcessHandle) -> None:
        """Forward supervised-process lifecycle events with fresh snapshots."""
        try:
            async for event in handle.events():
                logger.info("session %s process event %s", entry.session_id, type(event).__name__)
                frame = ProcessFrame(event=event, snapshot=process_snapshot(handle))
                await entry.enqueue(FRAME_PROCESS, frame.model_dump_json())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("process pump failed for %s", entry.session_id)


_store: SessionStore | None = None


def get_session_store() -> SessionStore:
    global _store
    if _store is None:
        grace = os.environ.get(_DETACH_GRACE_ENV)
        policy = RuntimePolicy(detach_grace=float(grace)) if grace else RuntimePolicy()
        _store = SessionStore(policy=policy)
    return _store


def reset_session_store_for_tests() -> None:
    global _store
    _store = None
