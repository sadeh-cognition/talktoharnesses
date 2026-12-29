"""End-to-end command worker regressions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from tests.runtime.memory_persistence import MemoryPersistence
from tests.unit.application.service_doubles import RecordingPublisher
from tth_types.model_calls import (
    ModelCall,
    PromptSection,
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
    TurnModelCallsStatus,
    section_digest,
)

from talktoharnesses.application import command_processor
from talktoharnesses.application.command_processor import (
    MAX_TRANSIENT_STARTUP_ATTEMPTS,
    REPLACEMENT_START_RETRY_DELAYS,
    TRANSIENT_STARTUP_ERRORS,
    CommandProcessor,
)
from talktoharnesses.application.faults import FaultPoint
from talktoharnesses.domain import (
    CommandKind,
    CommandStatus,
    ErrorCode,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessKind,
    append_events,
    apply_steer,
    complete_turn,
    edit_queued_prompt,
    new_conversation_state,
    start_turn,
    submit_turn,
)
from talktoharnesses.domain.enums import TurnStatus
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import (
    AssistantMessageDeltaPayload,
    HarnessEvent,
    ProviderWarningPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnOutcomeUnknownPayload,
)
from talktoharnesses.domain.models import (
    Command,
    ConversationHarnessBinding,
    EditQueuedPayload,
    InterruptPayload,
    SplitStreamCursor,
)
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.providers.adapter import HarnessSession, SteerRequest, TurnRequest
from talktoharnesses.remote.split_errors import SplitDeliveryUncertain

_TRANSIENT_CODES: list[ErrorCode] = sorted(TRANSIENT_STARTUP_ERRORS, key=lambda c: c.value)


class _Adapter:
    def __init__(self, *, steer_ok: bool = True) -> None:
        self.submissions: list[TurnRequest] = []
        self.steers: list[SteerRequest] = []
        self.steer_ok = steer_ok
        self.imported: tuple[frozenset[str], frozenset[str]] | None = None

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        self.submissions.append(request)

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        self.steers.append(request)
        return self.steer_ok

    def import_seen(
        self,
        native_ids: Iterable[str],
        stream_offsets: Iterable[str],
    ) -> None:
        self.imported = frozenset(native_ids), frozenset(stream_offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset({"native-1"}), frozenset({"session-1:1"})

    def split_cursor(self) -> SplitStreamCursor | None:
        return None

    async def reattach(
        self,
        session: HarnessSession,
        *,
        configuration: HarnessConfiguration,
        cursor: SplitStreamCursor,
    ) -> None:
        raise NotImplementedError

    async def detach(self) -> None:
        raise NotImplementedError

    def shares_sandbox(self, other: object) -> bool:
        return False

    def events(self, session: HarnessSession) -> AsyncIterator[HarnessEvent]:
        async def gen() -> AsyncIterator[HarnessEvent]:
            while not self.submissions:
                await asyncio.sleep(0)
            yield TurnCompletedPayload(
                turn_id=self.submissions[0].turn_id,
                terminal_reason="end_turn",
            )

        return gen()


class _ConflictingAdapter(_Adapter):
    def __init__(
        self,
        persistence: MemoryPersistence,
        conversation_id: UUID,
        turn_id: UUID,
        *,
        invalidate_runtime: bool = False,
    ) -> None:
        super().__init__()
        self._persistence = persistence
        self._conversation_id = conversation_id
        self._turn_id = turn_id
        self._invalidate_runtime = invalidate_runtime

    def events(self, session: HarnessSession) -> AsyncIterator[HarnessEvent]:
        async def gen() -> AsyncIterator[HarnessEvent]:
            yield AssistantMessageDeltaPayload(
                turn_id=self._turn_id,
                message_id=uuid4(),
                sequence=1,
                text="partial",
            )
            state = await self._persistence.get_worker_snapshot(self._conversation_id)
            if self._invalidate_runtime:
                assert state.binding is not None
                state = state.model_copy(
                    update={
                        "binding": state.binding.model_copy(
                            update={"requires_session_recreation": True}
                        )
                    }
                )
            next_state, events = append_events(
                state,
                datetime.now(UTC),
                [ProviderWarningPayload(message="concurrent lifecycle commit")],
            )
            await self._persistence.commit_runtime_lifecycle(
                self._conversation_id,
                state.conversation.version,
                next_state,
                None,
                None,
                events,
            )
            await asyncio.sleep(0.1)

        return gen()


class _Runtime:
    def __init__(self, persistence: MemoryPersistence, adapter: _Adapter) -> None:
        self.persistence = persistence
        self.adapter = adapter
        self.managed: SimpleNamespace | None = None
        self.closed_replaced_reason: str | None = None
        self.let_go_reasons: list[str] = []
        # Stands in for the manager's split sessions too: ``let_go`` below.
        self.split_sessions = self

    def get_runtime(self, conversation_id: UUID):
        return self.managed

    async def ensure_binding_current(self, conversation_id: UUID, state: Any):
        return self.managed

    async def start(
        self,
        *,
        conversation_id: UUID,
        owner_id: str,
        **kwargs: Any,
    ) -> HarnessSession:
        # Model the lifecycle commit performed by RuntimeManager.start(). This
        # invalidates the snapshot the command worker loaded before lazy start.
        state = await self.persistence.get_worker_snapshot(conversation_id)
        assert state.binding is not None
        binding = state.binding.model_copy(update={"native_session_id": "session-1"})
        state = state.model_copy(update={"binding": binding})
        next_state, events = append_events(
            state,
            datetime.now(UTC),
            [ProviderWarningPayload(message="runtime started")],
        )
        await self.persistence.commit_runtime_lifecycle(
            conversation_id,
            state.conversation.version,
            next_state,
            None,
            None,
            events,
        )
        session = HarnessSession(
            conversation_id=conversation_id,
            binding_id=binding.id,
            kind=HarnessKind.GROK,
            native_session_id="session-1",
        )
        self.managed = SimpleNamespace(
            adapter=self.adapter, session=session, model_call_reads=set()
        )
        return session

    async def resume(self, **kwargs: Any) -> HarnessSession:
        return await self.start(**kwargs)

    async def close(self, conversation_id: UUID, *, reason: str) -> None:
        self.managed = None

    async def let_go(self, conversation_id: UUID, *, reason: str) -> None:
        self.let_go_reasons.append(reason)
        self.managed = None

    async def close_replaced_runtime(self, managed: Any, *, reason: str) -> None:
        self.closed_replaced_reason = reason
        if self.managed is managed:
            self.managed = None

    def attach(self, state: ConversationState, *, native_session_id: str | None = None) -> None:
        """Model a runtime this worker already started for ``state``'s binding."""
        assert state.binding is not None
        self.managed = SimpleNamespace(
            adapter=self.adapter,
            session=HarnessSession(
                conversation_id=state.conversation.id,
                binding_id=state.binding.id,
                kind=HarnessKind.GROK,
                native_session_id=native_session_id,
            ),
            model_call_reads=set(),
        )


class _HangingRuntime:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    def get_runtime(self, conversation_id: UUID):
        return None

    async def ensure_binding_current(self, conversation_id: UUID, state: Any):
        return None

    async def start(self, **kwargs: Any) -> None:
        self.started.set()
        try:
            await asyncio.Future()
        finally:
            self.cancelled.set()

    async def resume(self, **kwargs: Any) -> None:
        return await self.start(**kwargs)


class _FailingStartRuntime:
    def __init__(self, error: BaseException, *, delay: float = 0.0) -> None:
        self.error = error
        self.delay = delay
        self.starts = 0

    def get_runtime(self, conversation_id: UUID):
        return None

    async def ensure_binding_current(self, conversation_id: UUID, state: Any):
        return None

    async def start(self, **kwargs: Any) -> None:
        self.starts += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        raise self.error

    async def resume(self, **kwargs: Any) -> None:
        await self.start(**kwargs)

    async def close(self, conversation_id: UUID, *, reason: str) -> None:
        return None


@pytest.mark.asyncio
async def test_lazy_start_delivers_coalesced_prompt_with_claim_and_dedupe_state() -> None:
    now = datetime(2026, 8, 8, tzinfo=UTC)
    state = new_conversation_state(owner_id="owner", now=now)
    binding = ConversationHarnessBinding(
        conversation_id=state.conversation.id,
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        created_at=now,
    )
    state = state.model_copy(
        update={
            "binding": binding,
            "conversation": state.conversation.model_copy(
                update={"current_binding_id": binding.id}
            ),
        }
    )
    first = submit_turn(state, prompt="one", idempotency_key="one", now=now)
    assert first.command is not None
    second = submit_turn(first.state, prompt="two", idempotency_key="two", now=now)
    assert second.command is not None

    persistence = MemoryPersistence()
    persistence.seed(second.state)
    await persistence.accept_command(first.command)
    await persistence.accept_command(second.command)
    claimed = first.command.model_copy(
        update={
            "status": CommandStatus.CLAIMED,
            "worker_id": "worker-1",
            "attempts": 1,
            "lease_expires_at": now + timedelta(seconds=30),
        }
    )
    persistence.commands[claimed.id] = claimed
    adapter = _Adapter()
    runtime = _Runtime(persistence, adapter)
    processor = CommandProcessor(persistence, RecordingPublisher(), runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"

    await processor._execute_command(claimed)
    final = await persistence.get_worker_snapshot(state.conversation.id)
    for _ in range(100):
        final = await persistence.get_worker_snapshot(state.conversation.id)
        if final.active_turn is None:
            break
        await asyncio.sleep(0.01)
    await processor.stop()

    assert adapter.submissions[0].prompt == "one\ntwo"
    stored = persistence.commands[claimed.id]
    assert stored.worker_id == "worker-1"
    assert stored.attempts == 1
    assert final.seen_native_ids == frozenset({"native-1"})
    assert final.seen_stream_offsets == frozenset({"session-1:1"})


class _TurnBatchRecorder(MemoryPersistence):
    def __init__(self) -> None:
        super().__init__()
        self.settled: list[tuple[UUID, ...]] = []

    async def commit_turn_batch(self, *args: Any, **kwargs: Any) -> Any:
        commands = args[4] if len(args) > 4 else kwargs.get("commands", ())
        self.settled.append(tuple(command.id for command in commands))
        return await super().commit_turn_batch(*args, **kwargs)


@pytest.mark.asyncio
async def test_turn_start_settles_only_the_commands_it_changed() -> None:
    now, state = _bound_state()
    earlier = submit_turn(state, prompt="earlier", idempotency_key="earlier", now=now)
    assert earlier.command is not None
    finished = earlier.command.model_copy(
        update={"status": CommandStatus.SETTLED, "settled_at": now}
    )
    state = state.model_copy(update={"commands": {finished.id: finished}})
    queued = submit_turn(state, prompt="next", idempotency_key="next", now=now)
    assert queued.command is not None

    persistence = _TurnBatchRecorder()
    persistence.seed(queued.state)
    await persistence.accept_command(finished)
    await persistence.accept_command(queued.command)
    claimed = queued.command.model_copy(
        update={
            "status": CommandStatus.CLAIMED,
            "worker_id": "worker-1",
            "attempts": 1,
            "lease_expires_at": now + timedelta(seconds=30),
        }
    )
    persistence.commands[claimed.id] = claimed
    runtime = _Runtime(persistence, _Adapter())
    processor = CommandProcessor(persistence, RecordingPublisher(), runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"

    await processor._execute_command(claimed)
    await processor.stop()

    # The turn start writes the command it starts; the settled one from an
    # earlier turn is left as it is instead of being settled again.
    turn_start = persistence.settled[0]
    assert claimed.id in turn_start
    assert finished.id not in turn_start


@pytest.mark.asyncio
async def test_event_batch_rebases_after_concurrent_lifecycle_commit() -> None:
    now, state = _bound_state()
    queued = submit_turn(state, prompt="active", idempotency_key="active", now=now)
    started = start_turn(queued.state, now=now)
    assert started.state.active_turn is not None

    persistence = MemoryPersistence()
    persistence.seed(started.state)
    adapter = _ConflictingAdapter(
        persistence,
        state.conversation.id,
        started.state.active_turn.id,
    )
    runtime = _Runtime(persistence, adapter)
    runtime.attach(state)
    publisher = RecordingPublisher()
    processor = CommandProcessor(persistence, publisher, runtime)  # type: ignore[arg-type]

    await processor._event_pump(state.conversation.id)

    event_types = [event.type for event in persistence.events[state.conversation.id]]
    assert event_types == ["provider_warning", "assistant_message_delta"]
    assert [event.type for event in publisher.events] == ["assistant_message_delta"]


@pytest.mark.asyncio
async def test_event_batch_discards_stale_runtime_after_rotation_conflict() -> None:
    now, state = _bound_state()
    queued = submit_turn(state, prompt="active", idempotency_key="active", now=now)
    started = start_turn(queued.state, now=now)
    assert started.state.active_turn is not None

    persistence = MemoryPersistence()
    persistence.seed(started.state)
    adapter = _ConflictingAdapter(
        persistence,
        state.conversation.id,
        started.state.active_turn.id,
        invalidate_runtime=True,
    )
    runtime = _Runtime(persistence, adapter)
    runtime.attach(state)
    publisher = RecordingPublisher()
    processor = CommandProcessor(persistence, publisher, runtime)  # type: ignore[arg-type]

    await processor._event_pump(state.conversation.id)

    assert [event.type for event in persistence.events[state.conversation.id]] == [
        "provider_warning"
    ]
    assert publisher.events == []
    assert runtime.closed_replaced_reason == "stale_binding"


@pytest.mark.asyncio
async def test_stop_waits_for_in_flight_command_tasks() -> None:
    now = datetime(2026, 8, 8, tzinfo=UTC)
    state = new_conversation_state(owner_id="owner", now=now)
    binding = ConversationHarnessBinding(
        conversation_id=state.conversation.id,
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        created_at=now,
    )
    state = state.model_copy(update={"binding": binding})
    queued = submit_turn(state, prompt="wait", idempotency_key="wait", now=now)
    assert queued.command is not None
    persistence = MemoryPersistence()
    persistence.seed(queued.state)
    await persistence.accept_command(queued.command)
    runtime = _HangingRuntime()
    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        runtime,  # type: ignore[arg-type]
        poll_interval=0.001,
    )

    await processor.start("worker")
    await asyncio.wait_for(runtime.started.wait(), timeout=1)
    await processor.stop()

    assert runtime.cancelled.is_set()
    assert not processor.active_command_tasks


@pytest.mark.asyncio
async def test_a_wake_claims_a_command_before_the_next_poll() -> None:
    """Before 2026-11-17 a command accepted in the worker's own process still
    waited for the claim loop's next poll."""
    now = datetime(2026, 8, 8, tzinfo=UTC)
    state = new_conversation_state(owner_id="owner", now=now)
    binding = ConversationHarnessBinding(
        conversation_id=state.conversation.id,
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        created_at=now,
    )
    state = state.model_copy(update={"binding": binding})
    queued = submit_turn(state, prompt="go", idempotency_key="go", now=now)
    assert queued.command is not None
    persistence = MemoryPersistence()
    persistence.seed(queued.state)
    runtime = _HangingRuntime()
    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        runtime,  # type: ignore[arg-type]
        poll_interval=30.0,
    )

    await processor.start("worker")
    # The loop's first claim finds nothing and it settles into its poll.
    await asyncio.sleep(0.05)
    await persistence.accept_command(queued.command)
    await asyncio.sleep(0.05)
    assert not runtime.started.is_set()

    processor.wake()
    await asyncio.wait_for(runtime.started.wait(), timeout=1)
    await processor.stop()


def _bound_state(*, steer: bool = False):
    now = datetime(2026, 8, 8, tzinfo=UTC)
    state = new_conversation_state(
        owner_id="owner",
        now=now,
        capabilities=HarnessCapabilities(
            kind=HarnessKind.GROK,
            version="1.0.0",
            supports_steer=steer,
            supports_interrupt=True,
            supports_resume=True,
        ),
    )
    binding = ConversationHarnessBinding(
        conversation_id=state.conversation.id,
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        created_at=now,
    )
    state = state.model_copy(
        update={
            "binding": binding,
            "conversation": state.conversation.model_copy(
                update={"current_binding_id": binding.id}
            ),
        }
    )
    return now, state


@pytest.mark.asyncio
async def test_queued_submit_does_not_run_against_active_turn() -> None:
    now, state = _bound_state()
    first = submit_turn(state, prompt="active", idempotency_key="a", now=now)
    started = start_turn(first.state, now=now)
    second = submit_turn(started.state, prompt="queued", idempotency_key="b", now=now)
    assert second.command is not None

    persistence = MemoryPersistence()
    persistence.seed(second.state)
    await persistence.accept_command(first.command)  # type: ignore[arg-type]
    await persistence.accept_command(second.command)
    claimed = second.command.model_copy(
        update={
            "status": CommandStatus.CLAIMED,
            "worker_id": "worker-1",
            "attempts": 1,
            "lease_expires_at": now + timedelta(seconds=30),
        }
    )
    persistence.commands[claimed.id] = claimed
    adapter = _Adapter()
    runtime = _Runtime(persistence, adapter)
    runtime.attach(state, native_session_id="session-1")
    processor = CommandProcessor(persistence, RecordingPublisher(), runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"

    await processor._execute_command(claimed)

    assert adapter.submissions == []
    stored = persistence.commands[claimed.id]
    assert stored.status is CommandStatus.CLAIMED
    assert stored.delivery_started_at is None
    aggregate = await persistence.get_worker_snapshot(state.conversation.id)
    assert aggregate.commands[claimed.id].status is CommandStatus.CLAIMED

    terminal = complete_turn(aggregate, now=now, has_assistant_message=False)
    await persistence.commit_turn_batch(
        state.conversation.id,
        aggregate.conversation.version,
        terminal.state,
        terminal.events,
        tuple(terminal.state.commands.values()),
    )
    await processor._wake_queued_submit(state.conversation.id)
    assert persistence.commands[claimed.id].status is CommandStatus.ACCEPTED
    assert claimed.id in persistence.accepted_queue
    aggregate = await persistence.get_worker_snapshot(state.conversation.id)
    assert aggregate.commands[claimed.id].status is CommandStatus.ACCEPTED


@pytest.mark.asyncio
async def test_unsupported_command_is_settled() -> None:
    now, state = _bound_state()
    persistence = MemoryPersistence()
    persistence.seed(state)
    from talktoharnesses.domain.models import Command

    command = Command(
        conversation_id=state.conversation.id,
        kind=CommandKind.EDIT_QUEUED,
        status=CommandStatus.CLAIMED,
        idempotency_key="edit-1",
        payload=EditQueuedPayload(prompt="x"),
        created_at=now,
        worker_id="worker-1",
        attempts=1,
        lease_expires_at=now + timedelta(seconds=30),
    )
    persistence.commands[command.id] = command
    adapter = _Adapter()
    runtime = _Runtime(persistence, adapter)
    runtime.attach(state, native_session_id="session-1")
    processor = CommandProcessor(persistence, RecordingPublisher(), runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"

    await processor._execute_command(command)

    stored = persistence.commands[command.id]
    assert stored.status is CommandStatus.SETTLED
    assert stored.settled_at is not None


class _SlowStartRuntime(_Runtime):
    """Models a cold sandbox start that outlives the claim lease."""

    def __init__(self, persistence: MemoryPersistence, adapter: _Adapter, delay: float) -> None:
        super().__init__(persistence, adapter)
        self.delay = delay
        self.starts = 0

    async def ensure_binding_current(self, conversation_id: UUID, state: Any):
        return self.managed

    async def start(self, **kwargs: Any) -> HarnessSession:
        self.starts += 1
        await asyncio.sleep(self.delay)
        return await super().start(**kwargs)


def _seed_submit(prompt: str = "one") -> tuple[datetime, Any, Any, MemoryPersistence]:
    now, state = _bound_state()
    queued = submit_turn(state, prompt=prompt, idempotency_key=prompt, now=now)
    assert queued.command is not None
    persistence = MemoryPersistence()
    persistence.seed(queued.state)
    return now, state, queued.command, persistence


async def _wait_for_settled(persistence: MemoryPersistence, command_id: UUID) -> None:
    for _ in range(300):
        stored = persistence.commands[command_id]
        if stored.status is CommandStatus.SETTLED:
            return
        await asyncio.sleep(0.01)


def _refresh_ownership(persistence: MemoryPersistence, conversation_id: UUID) -> asyncio.Task[None]:
    """Model the worker coordinator heartbeat, which keeps this worker's
    conversation ownership lease fresh independently of command delivery."""

    async def refresh() -> None:
        from talktoharnesses.application.persistence import ConversationLease

        while True:
            ownership = persistence.ownership.get(conversation_id)
            if ownership is not None:
                persistence.ownership[conversation_id] = ConversationLease(
                    ownership.worker_id,
                    ownership.fence,
                    datetime.now(UTC) + timedelta(seconds=30),
                )
            await asyncio.sleep(0.02)

    return asyncio.create_task(refresh())


@pytest.mark.asyncio
async def test_expired_lease_during_cold_start_does_not_double_deliver() -> None:
    """Regression for the duplicate-turn incident: a cold start longer than
    the claim lease must not lead to a second adapter.submit."""
    _, state, command, persistence = _seed_submit()
    await persistence.accept_command(command)
    adapter = _Adapter()
    runtime = _SlowStartRuntime(persistence, adapter, delay=0.15)
    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        runtime,  # type: ignore[arg-type]
        lease_seconds=0.05,
        poll_interval=0.005,
    )

    heartbeat = _refresh_ownership(persistence, state.conversation.id)
    await processor.start("worker-1")
    try:
        await _wait_for_settled(persistence, command.id)
        # Leave room for any duplicate task to run before shutdown.
        await asyncio.sleep(0.02)
    finally:
        await processor.stop()
        heartbeat.cancel()

    assert len(adapter.submissions) == 1
    stored = persistence.commands[command.id]
    assert stored.status is CommandStatus.SETTLED
    # The keepalive kept the lease fresh, so the claim loop never re-claimed.
    assert stored.attempts == 1


@pytest.mark.asyncio
async def test_reclaimed_in_flight_command_is_not_delivered_twice() -> None:
    """Even without the lease keepalive, a re-claim of our own in-flight
    command must be skipped by the claim loop."""
    _, state, command, persistence = _seed_submit()
    await persistence.accept_command(command)
    adapter = _Adapter()
    runtime = _SlowStartRuntime(persistence, adapter, delay=0.15)
    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        runtime,  # type: ignore[arg-type]
        lease_seconds=0.04,
        poll_interval=0.005,
    )
    processor.spawn_lease_keepalive = lambda command: None  # type: ignore[method-assign]

    heartbeat = _refresh_ownership(persistence, state.conversation.id)
    await processor.start("worker-1")
    try:
        await _wait_for_settled(persistence, command.id)
        await asyncio.sleep(0.02)
    finally:
        await processor.stop()
        heartbeat.cancel()

    assert len(adapter.submissions) == 1
    assert runtime.starts == 1
    stored = persistence.commands[command.id]
    assert stored.status is CommandStatus.SETTLED
    # The lease expired mid-start, so the claim loop re-claimed at least once
    # and skipped spawning a duplicate task each time.
    assert stored.attempts > 1


@pytest.mark.asyncio
async def test_lease_keepalive_renews_during_slow_start() -> None:
    _, _, command, persistence = _seed_submit()
    await persistence.accept_command(command)
    claimed = command.model_copy(
        update={
            "status": CommandStatus.CLAIMED,
            "worker_id": "worker-1",
            "attempts": 1,
            "lease_expires_at": datetime.now(UTC) + timedelta(seconds=0.05),
        }
    )
    persistence.commands[claimed.id] = claimed
    initial_lease = claimed.lease_expires_at
    adapter = _Adapter()
    runtime = _SlowStartRuntime(persistence, adapter, delay=0.1)
    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        runtime,  # type: ignore[arg-type]
        lease_seconds=0.05,
    )
    processor._worker_id = "worker-1"

    await processor._execute_command(claimed)
    await processor.stop()

    stored = persistence.commands[claimed.id]
    assert initial_lease is not None
    assert stored.lease_expires_at is not None
    assert stored.lease_expires_at > initial_lease
    assert stored.attempts == 1
    assert len(adapter.submissions) == 1


def _guard_fixture(
    *,
    status: CommandStatus,
    delivery_started: bool,
    delivered: bool = False,
) -> tuple[Any, MemoryPersistence, _Adapter, CommandProcessor, Any]:
    now, state = _bound_state()
    queued = submit_turn(state, prompt="guarded", idempotency_key="guarded", now=now)
    assert queued.command is not None
    started = start_turn(queued.state, now=now)
    persistence = MemoryPersistence()
    persistence.seed(started.state)
    durable = queued.command.model_copy(
        update={
            "status": status,
            "worker_id": "worker-1",
            "attempts": 1,
            "lease_expires_at": now + timedelta(seconds=30),
            "delivery_started_at": now if delivery_started else None,
            "delivered_at": now if delivered else None,
        }
    )
    persistence.commands[durable.id] = durable
    adapter = _Adapter()
    runtime = _Runtime(persistence, adapter)
    runtime.attach(state, native_session_id="session-1")
    processor = CommandProcessor(persistence, RecordingPublisher(), runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"
    claimed = durable.model_copy(
        update={"status": CommandStatus.CLAIMED, "delivery_started_at": None}
    )
    return claimed, persistence, adapter, processor, durable


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [CommandStatus.DELIVERED, CommandStatus.SETTLED],
    ids=["delivered", "settled"],
)
async def test_delivered_or_settled_command_is_not_redelivered(status: CommandStatus) -> None:
    claimed, persistence, adapter, processor, _ = _guard_fixture(
        status=status,
        delivery_started=True,
        delivered=True,
    )

    await processor._execute_command(claimed)
    await processor.stop()

    assert adapter.submissions == []
    assert persistence.commands[claimed.id].status is status


@pytest.mark.asyncio
async def test_ambiguous_prior_delivery_marks_outcome_unknown() -> None:
    claimed, persistence, adapter, processor, _ = _guard_fixture(
        status=CommandStatus.CLAIMED,
        delivery_started=True,
    )

    await processor._execute_command(claimed)
    await processor.stop()

    assert adapter.submissions == []
    stored = persistence.commands[claimed.id]
    assert stored.status is CommandStatus.OUTCOME_UNKNOWN
    assert stored.worker_id is None
    assert stored.lease_expires_at is None


@pytest.mark.asyncio
async def test_steer_failure_queues_instead_of_delivered() -> None:
    now, state = _bound_state(steer=True)
    first = submit_turn(state, prompt="active", idempotency_key="a", now=now)
    started = start_turn(first.state, now=now)
    steered = apply_steer(
        started.state,
        prompt="nudge",
        idempotency_key="s1",
        now=now,
        steer_succeeded=True,
    )
    assert steered.command is not None

    persistence = MemoryPersistence()
    persistence.seed(steered.state)
    await persistence.accept_command(steered.command)
    claimed = steered.command.model_copy(
        update={
            "status": CommandStatus.CLAIMED,
            "worker_id": "worker-1",
            "attempts": 1,
            "lease_expires_at": now + timedelta(seconds=30),
        }
    )
    persistence.commands[claimed.id] = claimed
    adapter = _Adapter(steer_ok=False)
    runtime = _Runtime(persistence, adapter)
    runtime.attach(state, native_session_id="session-1")
    processor = CommandProcessor(persistence, RecordingPublisher(), runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"

    await processor._execute_command(claimed)

    assert len(adapter.steers) == 1
    snap = await persistence.get_worker_snapshot(state.conversation.id)
    assert snap.queued_user_text == "nudge"
    stored = persistence.commands[claimed.id]
    assert stored.status is CommandStatus.ACCEPTED
    assert stored.kind is CommandKind.SUBMIT_TURN
    assert stored.delivered_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        DomainError(ErrorCode.SANDBOX_PATH_NOT_MOUNTED, "not mounted"),
        DomainError(ErrorCode.SANDBOX_UNAVAILABLE, "unavailable"),
        DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "private provider output",
            details={"reason": "authentication_failed"},
        ),
        DomainError(ErrorCode.PROTOCOL_ERROR, "split HTTP 500"),
        DomainError(ErrorCode.RUNTIME_TIMEOUT, "startup timed out"),
        DomainError(
            ErrorCode.WORKSPACE_SETUP_FAILED,
            "private output: .tth/setup.sh exited 7",
            details={"reason": "exit_status", "exit_code": 7, "output_tail": "private output"},
        ),
        RuntimeError("unexpected startup failure with private output"),
    ],
)
@pytest.mark.parametrize("active", [False, True])
async def test_startup_error_settles_command_instead_of_retrying(
    error: Exception,
    active: bool,
) -> None:
    now = datetime(2026, 8, 8, tzinfo=UTC)
    state = new_conversation_state(owner_id="owner", now=now)
    binding = ConversationHarnessBinding(
        conversation_id=state.conversation.id,
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        created_at=now,
    )
    state = state.model_copy(
        update={
            "binding": binding,
            "conversation": state.conversation.model_copy(
                update={"current_binding_id": binding.id}
            ),
        }
    )
    submitted = submit_turn(state, prompt="hello", idempotency_key="k1", now=now)
    assert submitted.command is not None

    persistence = MemoryPersistence()
    persistence.seed(start_turn(submitted.state, now=now).state if active else submitted.state)
    await persistence.accept_command(submitted.command)
    # Transient codes get a bounded number of retries; at the cap they settle.
    attempts = (
        MAX_TRANSIENT_STARTUP_ATTEMPTS
        if isinstance(error, DomainError) and error.code in TRANSIENT_STARTUP_ERRORS
        else 1
    )
    claimed = submitted.command.model_copy(
        update={
            "status": CommandStatus.CLAIMED,
            "worker_id": "worker-1",
            "attempts": attempts,
            "lease_expires_at": now + timedelta(seconds=30),
        }
    )
    persistence.commands[claimed.id] = claimed

    publisher = RecordingPublisher()
    processor = CommandProcessor(persistence, publisher, _FailingStartRuntime(error))  # type: ignore[arg-type]
    processor._worker_id = "worker-1"

    await processor._handle_command(claimed)
    await processor.stop()

    stored = persistence.commands[claimed.id]
    assert stored.status is CommandStatus.SETTLED
    assert stored.worker_id is None
    assert stored.lease_expires_at is None
    final = await persistence.get_worker_snapshot(state.conversation.id)
    assert final.queued_turn is None
    assert final.active_turn is None
    failures = [
        event.payload for event in publisher.events if isinstance(event.payload, TurnFailedPayload)
    ]
    assert len(failures) == 1
    assert failures[0].turn_id == submitted.command.target_turn_id
    expected_code = error.code if isinstance(error, DomainError) else ErrorCode.INVALID_STATE
    assert failures[0].error_code == expected_code.value
    assert "private output" not in failures[0].message
    if expected_code is ErrorCode.PROVIDER_INCOMPATIBLE:
        assert "refresh the provider credentials" in failures[0].message
    if expected_code is ErrorCode.WORKSPACE_SETUP_FAILED:
        assert failures[0].message == (
            "workspace setup script (.tth/setup.sh) exited with an error"
        )
    await processor._handle_command(claimed)
    assert len(publisher.events) == 1


def _claimed(command: Command, now: datetime, *, attempts: int = 1) -> Command:
    return command.model_copy(
        update={
            "status": CommandStatus.CLAIMED,
            "worker_id": "worker-1",
            "attempts": attempts,
            "lease_expires_at": now + timedelta(seconds=30),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    # Transient codes retry below the attempt cap; SANDBOX_PREPARING always retries.
    [*_TRANSIENT_CODES, ErrorCode.SANDBOX_PREPARING],
    ids=lambda code: code.value,
)
async def test_retryable_startup_error_keeps_command_claimed_below_attempt_cap(
    code: ErrorCode,
) -> None:
    """A split restarting mid-probe or a sandbox still being prepared must be
    retried, not fail the user's turn."""
    now, state = _bound_state()
    submitted = submit_turn(state, prompt="hello", idempotency_key="k1", now=now)
    assert submitted.command is not None
    persistence = MemoryPersistence()
    persistence.seed(submitted.state)
    await persistence.accept_command(submitted.command)
    claimed = _claimed(submitted.command, now, attempts=MAX_TRANSIENT_STARTUP_ATTEMPTS - 1)
    persistence.commands[claimed.id] = claimed

    publisher = RecordingPublisher()
    runtime = _FailingStartRuntime(DomainError(code, "split request failed"))
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor = CommandProcessor(persistence, publisher, runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"
    processor._state = _ProcessorRunning()

    await processor._handle_command(claimed)
    await processor.stop()

    assert persistence.commands[claimed.id].status is CommandStatus.CLAIMED
    assert publisher.events == []
    final = await persistence.get_worker_snapshot(state.conversation.id)
    assert final.queued_turn is not None


@pytest.mark.asyncio
async def test_cold_start_snapshot_read_error_keeps_command_claimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now, state = _bound_state()
    submitted = submit_turn(state, prompt="hello", idempotency_key="k1", now=now)
    assert submitted.command is not None
    persistence = MemoryPersistence()
    persistence.seed(submitted.state)
    claimed = _claimed(submitted.command, now)
    persistence.commands[claimed.id] = claimed
    runtime = _Runtime(persistence, _Adapter())
    publisher = RecordingPublisher()
    processor = CommandProcessor(persistence, publisher, runtime)  # type: ignore[arg-type]
    snapshot = persistence.get_worker_snapshot
    reads = 0

    async def read(conversation_id: UUID) -> ConversationState:
        nonlocal reads
        reads += 1
        if reads == 2:
            raise ConnectionError("snapshot read failed")
        return await snapshot(conversation_id)

    async def start(**kwargs: Any) -> None:
        runtime.attach(state, native_session_id="session-1")

    monkeypatch.setattr(persistence, "get_worker_snapshot", read)
    monkeypatch.setattr(runtime, "start", start)
    with pytest.raises(ConnectionError, match="snapshot read failed"):
        await processor._execute_command(claimed)

    assert persistence.commands[claimed.id].status is CommandStatus.CLAIMED
    assert (await snapshot(state.conversation.id)).queued_turn is not None
    assert publisher.events == []


@pytest.mark.asyncio
async def test_startup_failure_fails_active_turn_for_non_turn_command() -> None:
    """INTERRUPT against a runtime that can never start must still terminalize
    the active turn instead of settling silently and leaving it RUNNING."""
    now, state = _bound_state()
    submitted = submit_turn(state, prompt="hello", idempotency_key="k1", now=now)
    assert submitted.command is not None
    started = start_turn(submitted.state, now=now)
    assert started.state.active_turn is not None
    interrupt = Command(
        conversation_id=state.conversation.id,
        kind=CommandKind.INTERRUPT,
        status=CommandStatus.ACCEPTED,
        idempotency_key="interrupt-1",
        payload=InterruptPayload(),
        created_at=now,
    )
    persistence = MemoryPersistence()
    persistence.seed(started.state)
    await persistence.accept_command(interrupt)
    claimed = _claimed(interrupt, now)
    persistence.commands[claimed.id] = claimed

    publisher = RecordingPublisher()
    runtime = _FailingStartRuntime(DomainError(ErrorCode.SANDBOX_UNAVAILABLE, "gone"))
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor = CommandProcessor(persistence, publisher, runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"
    processor._state = _ProcessorRunning()

    await processor._handle_command(claimed)
    await processor.stop()

    assert persistence.commands[claimed.id].status is CommandStatus.SETTLED
    final = await persistence.get_worker_snapshot(state.conversation.id)
    assert final.active_turn is None
    failures = [
        event.payload for event in publisher.events if isinstance(event.payload, TurnFailedPayload)
    ]
    assert [failure.turn_id for failure in failures] == [started.state.active_turn.id]
    assert failures[0].error_code == ErrorCode.SANDBOX_UNAVAILABLE.value


@pytest.mark.asyncio
async def test_startup_failure_fails_waiting_active_turn_and_queued_turn() -> None:
    """A queued SUBMIT hitting a permanent startup failure must not leave the
    conversation WAITING with no runtime and no command left to drive it."""
    now, state = _bound_state()
    first = submit_turn(state, prompt="active", idempotency_key="a", now=now)
    started = start_turn(first.state, now=now)
    assert started.state.active_turn is not None
    waiting = started.state.model_copy(
        update={
            "active_turn": started.state.active_turn.model_copy(
                update={"status": TurnStatus.WAITING}
            )
        }
    )
    second = submit_turn(waiting, prompt="queued", idempotency_key="b", now=now)
    assert second.command is not None
    assert second.state.queued_turn is not None
    persistence = MemoryPersistence()
    persistence.seed(second.state)
    await persistence.accept_command(second.command)
    claimed = _claimed(second.command, now)
    persistence.commands[claimed.id] = claimed

    publisher = RecordingPublisher()
    runtime = _FailingStartRuntime(DomainError(ErrorCode.SANDBOX_PATH_NOT_MOUNTED, "nope"))
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor = CommandProcessor(persistence, publisher, runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"
    processor._state = _ProcessorRunning()

    await processor._handle_command(claimed)
    await processor.stop()

    assert persistence.commands[claimed.id].status is CommandStatus.SETTLED
    final = await persistence.get_worker_snapshot(state.conversation.id)
    assert final.active_turn is None
    assert final.queued_turn is None
    assert final.idle_reap_eligible is True
    failed = {
        event.payload.turn_id
        for event in publisher.events
        if isinstance(event.payload, TurnFailedPayload)
    }
    assert failed == {started.state.active_turn.id, second.state.queued_turn.id}


@pytest.mark.asyncio
async def test_startup_failure_cancels_lease_keepalive_before_settling() -> None:
    """The keepalive must be gone before the settle commit; otherwise a renew
    tick after the commit fails, cancels the task, and skips the publish."""
    now, state = _bound_state()
    submitted = submit_turn(state, prompt="hello", idempotency_key="k1", now=now)
    assert submitted.command is not None
    persistence = MemoryPersistence()
    persistence.seed(submitted.state)
    await persistence.accept_command(submitted.command)
    claimed = _claimed(submitted.command, now)
    persistence.commands[claimed.id] = claimed

    publisher = RecordingPublisher()
    runtime = _FailingStartRuntime(DomainError(ErrorCode.SANDBOX_UNAVAILABLE, "gone"), delay=0.05)
    processor = CommandProcessor(
        persistence,
        publisher,
        runtime,  # type: ignore[arg-type]
        lease_seconds=0.03,
    )
    processor._worker_id = "worker-1"

    keepalive_alive_at_settle: list[bool] = []
    original_commit = persistence.commit_turn_batch

    async def observing_commit(*args: Any, **kwargs: Any) -> Any:
        keepalive_alive_at_settle.append(
            any(
                not task.done()
                for task in asyncio.all_tasks()
                if (task.get_name() or "").startswith("lease-")
            )
        )
        return await original_commit(*args, **kwargs)

    persistence.commit_turn_batch = observing_commit  # type: ignore[method-assign]

    await processor._handle_command(claimed)
    await processor.stop()

    assert keepalive_alive_at_settle == [False]
    assert persistence.commands[claimed.id].status is CommandStatus.SETTLED
    assert any(isinstance(event.payload, TurnFailedPayload) for event in publisher.events)


class _StreamingAdapter(_Adapter):
    """A turn that streams one delta, a second once ``more`` is set, and keeps running."""

    def __init__(self, turn_id: UUID) -> None:
        super().__init__()
        self._turn_id = turn_id
        self.more = asyncio.Event()

    def events(self, session: HarnessSession) -> AsyncIterator[HarnessEvent]:
        async def gen() -> AsyncIterator[HarnessEvent]:
            message_id = uuid4()
            yield AssistantMessageDeltaPayload(
                turn_id=self._turn_id, message_id=message_id, sequence=1, text="partial"
            )
            await self.more.wait()
            yield AssistantMessageDeltaPayload(
                turn_id=self._turn_id, message_id=message_id, sequence=2, text=" reply"
            )
            await asyncio.Event().wait()

        return gen()


@pytest.mark.asyncio
async def test_a_batch_refused_for_a_lost_lease_lets_go_of_the_turn() -> None:
    """After a host slept past the lease, the pump's next write is what notices.

    The refusal reaches the batch's delayed flush, which holds the batch's
    lock: cleaning up from there used to wait for the pump, whose own last
    flush waited for that lock. And it closed the runtime, which deleted the
    split session the next owner would have reattached to.
    """
    now, state = _bound_state()
    started = start_turn(
        submit_turn(state, prompt="active", idempotency_key="active", now=now).state, now=now
    )
    assert started.state.active_turn is not None
    conversation_id = state.conversation.id
    persistence = MemoryPersistence()
    persistence.seed(started.state)
    # Another worker owns the conversation by now.
    from talktoharnesses.application.persistence import ConversationLease

    persistence.ownership[conversation_id] = ConversationLease(
        "worker-2",
        8,
        datetime.now(UTC) + timedelta(minutes=1),
    )
    runtime = _Runtime(persistence, _StreamingAdapter(started.state.active_turn.id))
    runtime.attach(state)
    publisher = RecordingPublisher()
    processor = CommandProcessor(persistence, publisher, runtime)  # type: ignore[arg-type]
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor._worker_id = "worker-1"
    processor._state = _ProcessorRunning()
    processor.set_fence(conversation_id, 7)
    events_before = list(persistence.events.get(conversation_id, []))

    processor.ensure_pump(conversation_id)
    pump = processor.active_pumps[conversation_id]
    await asyncio.wait_for(asyncio.gather(pump, return_exceptions=True), timeout=2)

    # Let go of, for the new owner to reattach to; never closed or settled.
    assert runtime.let_go_reasons == ["stale_owner"]
    assert conversation_id not in processor.active_pumps
    assert conversation_id not in processor.active_batchers
    assert list(persistence.events.get(conversation_id, [])) == events_before
    assert publisher.events == []
    assert persistence.states[conversation_id].active_turn is not None
    with pytest.raises(DomainError) as exc:
        processor.worker_fence(conversation_id)
    assert exc.value.code is ErrorCode.STALE_OWNER


@pytest.mark.asyncio
async def test_letting_go_of_everything_stops_pumps_without_writing() -> None:
    """A worker that lost its lease drops what it has not committed."""
    now, state = _bound_state()
    started = start_turn(
        submit_turn(state, prompt="active", idempotency_key="active", now=now).state, now=now
    )
    assert started.state.active_turn is not None
    conversation_id = state.conversation.id
    persistence = MemoryPersistence()
    persistence.seed(started.state)
    from talktoharnesses.application.persistence import ConversationLease

    persistence.ownership[conversation_id] = ConversationLease(
        "worker-1",
        7,
        datetime.now(UTC) + timedelta(minutes=1),
    )
    adapter = _StreamingAdapter(started.state.active_turn.id)
    runtime = _Runtime(persistence, adapter)
    runtime.attach(state)
    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        runtime,  # type: ignore[arg-type]
    )
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor._worker_id = "worker-1"
    processor._state = _ProcessorRunning()
    processor.set_fence(conversation_id, 7)
    events_before = len(persistence.events.get(conversation_id, []))
    processor.ensure_pump(conversation_id)
    pump = processor.active_pumps[conversation_id]

    async def until(reached: Callable[[], bool]) -> None:
        while not reached():
            await asyncio.sleep(0)

    # The first delta of a quiet stream is committed at once.
    await asyncio.wait_for(
        until(lambda: len(persistence.events.get(conversation_id, [])) > events_before),
        timeout=2,
    )
    committed = list(persistence.events[conversation_id])
    # The next one is read and waits in its batch for the window to end.
    adapter.more.set()
    await asyncio.wait_for(
        until(lambda: processor.active_batchers[conversation_id].state is not None), timeout=2
    )

    await asyncio.wait_for(processor.let_go_of_all(), timeout=2)
    await asyncio.sleep(0.1)

    assert pump.done()
    assert not processor.active_pumps and not processor.active_batchers
    # The pending delta was dropped: its frame is replayed from the cursor.
    assert list(persistence.events.get(conversation_id, [])) == committed
    # The caller lets go of the runtimes; the pump's end closed nothing.
    assert runtime.managed is not None and runtime.let_go_reasons == []
    with pytest.raises(DomainError) as exc:
        processor.worker_fence(conversation_id)
    assert exc.value.code is ErrorCode.STALE_OWNER


@pytest.mark.asyncio
async def test_stale_owner_cancels_sibling_tasks_and_refuses_unfenced_writes() -> None:
    _, state = _bound_state()
    conversation_id = state.conversation.id
    persistence = MemoryPersistence()
    persistence.seed(state)
    runtime = _Runtime(persistence, _Adapter())
    processor = CommandProcessor(persistence, RecordingPublisher(), runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"
    processor.set_fence(conversation_id, 7)

    started = asyncio.Event()

    async def in_flight() -> None:
        started.set()
        await asyncio.sleep(10)

    sibling_id = uuid4()
    task = asyncio.create_task(in_flight())
    processor._slot(conversation_id).command_tasks[sibling_id] = task
    await started.wait()

    await processor.let_go(conversation_id, reason="stale_owner")

    assert task.cancelled()
    with pytest.raises(DomainError) as exc:
        processor.worker_fence(conversation_id)
    assert exc.value.code is ErrorCode.STALE_OWNER

    # A fresh claim installs a new fence and lifts the refusal.
    from talktoharnesses.application.persistence import WorkerFence

    processor.set_fence(conversation_id, 8)
    assert processor.worker_fence(conversation_id) == WorkerFence(
        worker_id="worker-1",
        fence=8,
    )
    await processor.stop()


@pytest.mark.asyncio
async def test_submit_checkpoint_order_claim_to_delivered() -> None:
    now, _state, command, persistence = _seed_submit()
    await persistence.accept_command(command)
    seen: list[FaultPoint] = []

    async def _cb(point: FaultPoint) -> None:
        seen.append(point)

    adapter = _Adapter()
    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        _Runtime(persistence, adapter),  # type: ignore[arg-type]
        clock=lambda: now,
        poll_interval=0.001,
        fault_callback=_cb,
    )

    await processor.start("worker-1")
    expected = [
        FaultPoint.AFTER_CLAIM_COMMIT,
        FaultPoint.AFTER_DELIVERY_STARTED,
        FaultPoint.AFTER_NATIVE_ACK,
        FaultPoint.AFTER_DELIVERED,
    ]
    for _ in range(200):
        if all(point in seen for point in expected):
            break
        await asyncio.sleep(0.01)
    await processor.stop()

    assert adapter.submissions
    assert persistence.commands[command.id].status in {
        CommandStatus.DELIVERED,
        CommandStatus.SETTLED,
    }
    positions = [seen.index(point) for point in expected]
    assert positions == sorted(positions)


class _ScriptedSubmitAdapter(_Adapter):
    def __init__(self, outcomes: tuple[DomainError | None, ...]) -> None:
        super().__init__()
        self.outcomes = iter(outcomes)
        self.sessions: list[HarnessSession] = []
        self.while_submitting: Callable[[], None] = lambda: None

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        self.sessions.append(session)
        await super().submit(session, request)
        self.while_submitting()
        error = next(self.outcomes)
        if error is not None:
            raise error


class _ScriptedResumeRuntime(_Runtime):
    def __init__(
        self,
        persistence: MemoryPersistence,
        adapter: _Adapter,
        outcomes: tuple[ErrorCode | None, ...],
    ) -> None:
        super().__init__(persistence, adapter)
        self.outcomes = iter(outcomes)
        self.resume_count = 0
        self.while_resuming: Callable[[], None] = lambda: None
        self.after_close: Callable[[], None] = lambda: None

    async def close_replaced_runtime(self, managed: Any, *, reason: str) -> None:
        await super().close_replaced_runtime(managed, reason=reason)
        self.after_close()

    async def resume(self, **kwargs: Any) -> HarnessSession:
        self.resume_count += 1
        self.while_resuming()
        code = next(self.outcomes)
        if code is not None:
            raise DomainError(code, "resume failed")
        return await super().resume(**kwargs)


@dataclass
class _SubmitResult:
    conversation_id: UUID
    command: Command
    queued: Command
    adapter: _ScriptedSubmitAdapter
    runtime: _ScriptedResumeRuntime
    publisher: RecordingPublisher
    persistence: MemoryPersistence
    processor: CommandProcessor
    raised: DomainError | None = None

    async def payloads(self) -> list[Any]:
        return [event.payload for event in self.persistence.events[self.conversation_id]]


def _submit_case(
    state: ConversationState,
    first: Command,
    now: datetime,
    outcomes: tuple[DomainError | None, ...],
    *,
    resume_outcomes: tuple[ErrorCode | None, ...] = (),
    edited_prompt: str | None = None,
    attempts: int = 1,
) -> _SubmitResult:
    second = submit_turn(state, prompt="two", idempotency_key="two", now=now)
    assert second.command is not None
    state = second.state
    if edited_prompt is not None:
        state = edit_queued_prompt(state, prompt=edited_prompt, now=now).state
    persistence = MemoryPersistence()
    persistence.seed(state)
    claimed = _claimed(first, now, attempts=attempts)
    queued = _claimed(second.command, now)
    persistence.commands[claimed.id] = claimed
    persistence.commands[queued.id] = queued
    adapter = _ScriptedSubmitAdapter(outcomes)
    runtime = _ScriptedResumeRuntime(persistence, adapter, resume_outcomes)
    publisher = RecordingPublisher()
    processor = CommandProcessor(persistence, publisher, runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"
    processor._state = command_processor._ProcessorRunning()
    return _SubmitResult(
        state.conversation.id, claimed, queued, adapter, runtime, publisher, persistence, processor
    )


def _started_submit(*outcomes: DomainError | None) -> _SubmitResult:
    now, state = _bound_state()
    first = submit_turn(state, prompt="one", idempotency_key="one", now=now)
    assert first.command is not None
    return _submit_case(start_turn(first.state, now=now).state, first.command, now, outcomes)


def _lost_submit(
    next_outcome: DomainError | None = None,
    *,
    resume_outcomes: tuple[ErrorCode | None, ...] = (None,),
    edited_prompt: str | None = None,
    attempts: int = 1,
) -> _SubmitResult:
    now, state = _bound_state()
    assert state.binding is not None
    state = state.model_copy(
        update={"binding": state.binding.model_copy(update={"native_session_id": "original"})}
    )
    first = submit_turn(state, prompt="one", idempotency_key="one", now=now)
    assert first.command is not None
    lost = DomainError(ErrorCode.NOT_FOUND, "split session not found")
    case = _submit_case(
        first.state,
        first.command,
        now,
        (lost, next_outcome),
        resume_outcomes=resume_outcomes,
        edited_prompt=edited_prompt,
        attempts=attempts,
    )
    case.runtime.attach(case.persistence.states[case.conversation_id], native_session_id="original")
    return case


async def _run_submit(case: _SubmitResult, *, handle_stale_owner: bool = False) -> _SubmitResult:
    try:
        if handle_stale_owner:
            await case.processor._handle_command(case.command)
        else:
            await case.processor._execute_command(case.command)
    except DomainError as exc:
        case.raised = exc
    finally:
        await case.processor.stop()
    return case


@pytest.fixture
def immediate_replacement_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        command_processor,
        "REPLACEMENT_START_RETRY_DELAYS",
        (0.0,) * len(REPLACEMENT_START_RETRY_DELAYS),
    )


async def _submit_failing_with(error: DomainError, *, draining: bool = False) -> _SubmitResult:
    failed = _started_submit(error)
    failed.runtime.attach(failed.persistence.states[failed.conversation_id])
    if draining:
        failed.adapter.while_submitting = failed.processor.begin_shutdown
    await _run_submit(failed)
    assert failed.raised is error
    assert len(failed.adapter.submissions) == 1
    return failed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        SplitDeliveryUncertain(
            ErrorCode.PROTOCOL_ERROR, "split returned HTTP 502", details={"status": 502}
        ),
        # What raise_split_error makes of a split's 500 internal_error body:
        # the split may have failed after its harness took the turn.
        DomainError(ErrorCode.PROTOCOL_ERROR, "internal server error"),
    ],
    ids=["gateway-502", "split-internal-error"],
)
async def test_a_submit_of_unknown_outcome_ends_the_turn_for_its_client(
    error: DomainError,
) -> None:
    """Regression: a 502 from the split's gateway left the command
    DELIVERY_STARTED and the turn RUNNING until an ownership change, so the
    client following it waited for its own timeout."""
    failed = await _submit_failing_with(error)

    final = await failed.persistence.get_worker_snapshot(failed.conversation_id)
    assert final.active_turn is None
    row = failed.persistence.commands[failed.command.id]
    # Settled as recovery settles an ambiguous delivery: no worker holds it.
    assert row.status is CommandStatus.OUTCOME_UNKNOWN
    assert row.worker_id is None and row.lease_expires_at is None
    # Closed, so a turn that did reach the harness cannot run on unobserved.
    assert failed.runtime.managed is None
    [ended] = [p for p in await failed.payloads() if isinstance(p, TurnOutcomeUnknownPayload)]
    assert ended.turn_id == failed.adapter.submissions[0].turn_id
    # What clients resubmit a lost turn on.
    assert ended.message == "delivery_ambiguous"
    assert ended.delivery_phase == "delivery_started"
    assert any(isinstance(e.payload, TurnOutcomeUnknownPayload) for e in failed.publisher.events)
    # The next turn is claimable at once.
    assert failed.persistence.commands[failed.queued.id].status is CommandStatus.ACCEPTED


@pytest.mark.asyncio
async def test_a_refused_submit_fails_the_turn_with_the_refusal() -> None:
    """The split refused the turn before asking its harness: it fails with
    that code instead of ending as outcome unknown, which a client resubmits."""
    failed = await _submit_failing_with(
        DomainError(ErrorCode.CONVERSATION_BUSY, "a turn is already running")
    )

    final = await failed.persistence.get_worker_snapshot(failed.conversation_id)
    assert final.active_turn is None
    row = failed.persistence.commands[failed.command.id]
    assert row.status is CommandStatus.SETTLED
    assert row.worker_id is None and row.lease_expires_at is None
    assert row.delivered_at is None
    # The runtime is fine: only the turn was refused.
    assert failed.runtime.managed is not None
    payloads = await failed.payloads()
    assert not any(isinstance(p, TurnOutcomeUnknownPayload) for p in payloads)
    [turn_failed] = [p for p in payloads if isinstance(p, TurnFailedPayload)]
    assert turn_failed.turn_id == failed.adapter.submissions[0].turn_id
    assert turn_failed.error_code == ErrorCode.CONVERSATION_BUSY.value
    # The next turn is claimable at once, not after its lease lapses.
    assert failed.persistence.commands[failed.queued.id].status is CommandStatus.ACCEPTED


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
@pytest.mark.parametrize(
    ("retryable", "edited_prompt"),
    [
        (None, None),
        (ErrorCode.SANDBOX_PREPARING, None),
        (ErrorCode.CONVERSATION_BUSY, None),
        (ErrorCode.SANDBOX_PREPARING, "edited prompt"),
    ],
)
async def test_a_submit_to_a_lost_split_session_resumes_it_and_is_sent_once_more(
    retryable: ErrorCode | None,
    edited_prompt: str | None,
) -> None:
    resume_outcomes = (retryable, None) if retryable is not None else (None,)
    result = await _run_submit(
        _lost_submit(resume_outcomes=resume_outcomes, edited_prompt=edited_prompt)
    )

    assert result.raised is None
    assert result.runtime.closed_replaced_reason == "split_session_lost"
    assert result.runtime.resume_count == len(resume_outcomes)
    assert [session.native_session_id for session in result.adapter.sessions] == [
        "original",
        "session-1",
    ]
    first, resent = result.adapter.submissions
    assert first == resent
    assert resent.prompt == (edited_prompt if edited_prompt is not None else "one\ntwo")
    assert result.persistence.commands[result.command.id].status is CommandStatus.DELIVERED
    assert not any(
        isinstance(p, TurnOutcomeUnknownPayload | TurnFailedPayload)
        for p in await result.payloads()
    )


def _fail_runtime_retirement() -> None:
    raise ConnectionError("lifecycle write failed")


@pytest.mark.asyncio
async def test_lost_session_retirement_failure_still_resends() -> None:
    case = _lost_submit()
    case.runtime.after_close = _fail_runtime_retirement
    await _run_submit(case)

    assert case.runtime.closed_replaced_reason == "split_session_lost"
    assert case.runtime.resume_count == 1
    assert [s.native_session_id for s in case.adapter.sessions] == ["original", "session-1"]
    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERED
    assert not any(
        isinstance(p, TurnFailedPayload | TurnOutcomeUnknownPayload) for p in await case.payloads()
    )


@pytest.mark.asyncio
async def test_lost_session_retirement_failure_can_end_in_startup_failure() -> None:
    case = _lost_submit(resume_outcomes=(ErrorCode.INVALID_STATE,))
    case.runtime.after_close = _fail_runtime_retirement
    await _run_submit(case)

    assert case.runtime.resume_count == 1
    assert len(case.adapter.submissions) == 1
    assert case.persistence.commands[case.command.id].status is CommandStatus.SETTLED
    [failure] = [p for p in await case.payloads() if isinstance(p, TurnFailedPayload)]
    assert failure.error_code == ErrorCode.INVALID_STATE.value
    assert (await case.persistence.get_worker_snapshot(case.conversation_id)).active_turn is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_owner", [True, False], ids=["stale-owner", "draining"])
async def test_lost_session_retirement_failure_can_leave_turn_for_recovery(
    stale_owner: bool,
) -> None:
    case = _lost_submit()

    def lose_owner() -> None:
        raise DomainError(ErrorCode.STALE_OWNER, "ownership lost")

    def drain() -> None:
        case.processor.begin_shutdown()
        _fail_runtime_retirement()

    case.runtime.after_close = lose_owner if stale_owner else drain
    await _run_submit(case, handle_stale_owner=stale_owner)

    assert case.raised is None
    assert case.runtime.let_go_reasons == (["stale_owner"] if stale_owner else [])
    assert case.runtime.resume_count == 0
    assert len(case.adapter.submissions) == 1
    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERY_STARTED
    assert not any(
        isinstance(p, TurnFailedPayload | TurnOutcomeUnknownPayload) for p in await case.payloads()
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
@pytest.mark.parametrize("exhausted", [False, True], ids=["transient", "exhausted"])
async def test_replacement_snapshot_read_failures_are_retried(
    exhausted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit()
    snapshot = case.persistence.get_worker_snapshot
    failures = iter(range(len(REPLACEMENT_START_RETRY_DELAYS) + 1 if exhausted else 2))

    async def read(conversation_id: UUID) -> ConversationState:
        if next(failures, None) is not None:
            raise ConnectionError("snapshot read failed")
        return await snapshot(conversation_id)

    def fail_reads() -> None:
        monkeypatch.setattr(case.persistence, "get_worker_snapshot", read)

    case.runtime.after_close = fail_reads
    await _run_submit(case)
    stored = case.persistence.commands[case.command.id]
    if exhausted:
        assert stored.status is CommandStatus.SETTLED
        assert (await snapshot(case.conversation_id)).active_turn is None
        [failure] = [p for p in await case.payloads() if isinstance(p, TurnFailedPayload)]
        assert failure.error_code == ErrorCode.INVALID_STATE.value
    else:
        assert stored.status is CommandStatus.DELIVERED
        assert case.runtime.resume_count == 1
        assert len(case.adapter.submissions) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("handoff", [None, "draining", "lost_fence"])
async def test_replacement_failure_settlement_retries_conflict(
    handoff: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit(resume_outcomes=(ErrorCode.INVALID_STATE,))
    commit = case.persistence.commit_turn_batch
    conflicts = 0

    async def conflict_once(*args: Any, **kwargs: Any):
        nonlocal conflicts
        if any(isinstance(e.payload, TurnFailedPayload) for e in args[3]) and not conflicts:
            conflicts += 1
            if handoff == "draining":
                case.processor.begin_shutdown()
            if handoff == "lost_fence":
                case.processor._lose_fence(case.conversation_id)
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "version moved")
        return await commit(*args, **kwargs)

    monkeypatch.setattr(case.persistence, "commit_turn_batch", conflict_once)
    await _run_submit(case)

    assert conflicts == 1
    failures = [p for p in await case.payloads() if isinstance(p, TurnFailedPayload)]
    stored = case.persistence.commands[case.command.id]
    active = (await case.persistence.get_worker_snapshot(case.conversation_id)).active_turn
    if handoff is None:
        assert stored.status is CommandStatus.SETTLED
        assert active is None
        assert [p.error_code for p in failures] == [ErrorCode.INVALID_STATE.value]
    else:
        assert stored.status is CommandStatus.DELIVERY_STARTED
        assert active is not None
        assert not failures


@pytest.mark.asyncio
async def test_failed_claim_renewal_cannot_cancel_replacement_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit()
    resume = case.runtime.resume

    async def slow_resume(**kwargs: Any) -> HarnessSession:
        # Give a mistakenly spawned keepalive time to renew and cancel the task.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return await resume(**kwargs)

    async def fail_renewal(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("claim renewal failed")

    monkeypatch.setattr(case.runtime, "resume", slow_resume)
    monkeypatch.setattr(case.persistence, "renew_command_lease", fail_renewal)
    await _run_submit(case)

    assert case.runtime.resume_count == 1
    assert len(case.adapter.submissions) == 2
    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERED


@pytest.mark.asyncio
async def test_failed_claim_renewal_cancels_cold_start_and_command_can_be_reclaimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _started_submit(None)
    runtime = _HangingRuntime()

    async def fail_renewal(*args: Any, **kwargs: Any) -> None:
        await runtime.started.wait()
        raise ConnectionError("claim renewal failed")

    monkeypatch.setattr(case.processor, "_runtime", runtime)
    monkeypatch.setattr(case.persistence, "renew_command_lease", fail_renewal)
    task = asyncio.create_task(_run_submit(case))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)

    assert task.cancelled()
    assert runtime.cancelled.is_set()
    stored = case.persistence.commands[case.command.id]
    assert stored.status is CommandStatus.CLAIMED
    assert stored.delivery_started_at is None
    case.persistence.commands[stored.id] = stored.model_copy(
        update={"lease_expires_at": datetime.now(UTC) - timedelta(seconds=1)}
    )
    reclaimed = await case.persistence.claim_commands("worker-1", 10, lease_duration=30)
    assert case.command.id in {entry.command.id for entry in reclaimed}


@pytest.mark.asyncio
async def test_disappearing_cold_runtime_leaves_command_claimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _started_submit(None)
    def missing(conversation_id: UUID) -> None:
        return None

    monkeypatch.setattr(case.runtime, "get_runtime", missing)

    await _run_submit(case)

    assert case.raised is not None and case.raised.code is ErrorCode.INVALID_STATE
    assert case.persistence.commands[case.command.id].status is CommandStatus.CLAIMED
    assert not case.adapter.submissions


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
async def test_disappearing_replacement_runtime_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit(resume_outcomes=(None, None))
    get_runtime = case.runtime.get_runtime

    def lookup(conversation_id: UUID):
        if case.runtime.resume_count == 1:
            return None
        return get_runtime(conversation_id)

    monkeypatch.setattr(case.runtime, "get_runtime", lookup)
    await _run_submit(case)

    assert case.runtime.resume_count == 2
    assert len(case.adapter.submissions) == 2
    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERED


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [ErrorCode.PROTOCOL_ERROR, ErrorCode.RUNTIME_TIMEOUT])
async def test_replacement_retry_budget_is_independent_of_claim_attempts(
    code: ErrorCode,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []
    sleep = asyncio.sleep

    async def record_wait(delay: float) -> None:
        if delay in REPLACEMENT_START_RETRY_DELAYS:
            waits.append(delay)
        else:
            await sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", record_wait)
    result = await _run_submit(
        _lost_submit(resume_outcomes=(code, code, None), attempts=MAX_TRANSIENT_STARTUP_ATTEMPTS)
    )
    assert waits == [1, 2]
    assert result.runtime.resume_count == 3
    assert len(result.adapter.submissions) == 2
    assert result.persistence.commands[result.command.id].status is CommandStatus.DELIVERED


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_fence", [False, True])
async def test_replacement_wait_leaves_turn_for_recovery_when_worker_lets_go(
    lose_fence: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit(resume_outcomes=(ErrorCode.CONVERSATION_BUSY, None))

    def leave_during_wait() -> None:
        sleep = asyncio.sleep

        async def wait(delay: float) -> None:
            if delay != REPLACEMENT_START_RETRY_DELAYS[0]:
                await sleep(delay)
            elif lose_fence:
                case.processor._lose_fence(case.conversation_id)
            else:
                case.processor.begin_shutdown()

        monkeypatch.setattr(asyncio, "sleep", wait)

    case.runtime.after_close = leave_during_wait
    result = await _run_submit(case)
    assert result.runtime.resume_count == 1
    assert len(result.adapter.submissions) == 1
    assert result.persistence.commands[result.command.id].status is CommandStatus.DELIVERY_STARTED
    assert not any(
        isinstance(p, TurnFailedPayload | TurnOutcomeUnknownPayload)
        for p in await result.payloads()
    )


@pytest.mark.asyncio
async def test_a_submit_whose_resumed_session_is_lost_too_ends_the_turn() -> None:
    lost = DomainError(ErrorCode.NOT_FOUND, "split session not found")
    result = await _run_submit(_lost_submit(lost))

    assert result.raised is lost
    assert len(result.adapter.submissions) == 2
    assert result.runtime.resume_count == 1
    assert result.persistence.commands[result.command.id].status is CommandStatus.OUTCOME_UNKNOWN
    [ended] = [p for p in await result.payloads() if isinstance(p, TurnOutcomeUnknownPayload)]
    assert ended.message == "delivery_ambiguous"
    final = await result.persistence.get_worker_snapshot(result.conversation_id)
    assert final.active_turn is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
@pytest.mark.parametrize(
    "resume_outcomes",
    [
        (ErrorCode.INVALID_STATE,),
        (ErrorCode.CONVERSATION_BUSY,) * (len(REPLACEMENT_START_RETRY_DELAYS) + 1),
    ],
)
async def test_lost_session_replacement_failure_is_a_startup_failure(
    resume_outcomes: tuple[ErrorCode, ...],
) -> None:
    result = await _run_submit(_lost_submit(resume_outcomes=resume_outcomes))

    assert result.raised is None
    assert len(result.adapter.submissions) == 1
    assert result.runtime.resume_count == len(resume_outcomes)
    assert result.persistence.commands[result.command.id].status is CommandStatus.SETTLED
    [ended] = [p for p in await result.payloads() if isinstance(p, TurnFailedPayload)]
    assert ended.error_code == resume_outcomes[-1].value
    assert not any(isinstance(p, TurnOutcomeUnknownPayload) for p in await result.payloads())
    assert any(isinstance(event.payload, TurnFailedPayload) for event in result.publisher.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [None, ErrorCode.INVALID_STATE, ErrorCode.STALE_OWNER])
async def test_lost_session_replacement_leaves_the_turn_for_recovery(
    code: ErrorCode | None,
) -> None:
    stale = code is ErrorCode.STALE_OWNER
    case = _lost_submit(resume_outcomes=(code,))
    if not stale:
        case.runtime.while_resuming = case.processor.begin_shutdown
    result = await _run_submit(case, handle_stale_owner=stale)

    assert result.raised is None
    assert result.runtime.let_go_reasons == (["stale_owner"] if stale else [])
    assert len(result.adapter.submissions) == 1
    assert result.persistence.commands[result.command.id].status is CommandStatus.DELIVERY_STARTED
    assert not any(
        isinstance(p, TurnOutcomeUnknownPayload | TurnFailedPayload)
        for p in await result.payloads()
    )


@pytest.mark.asyncio
async def test_a_submit_failing_while_the_worker_drains_is_left_for_recovery() -> None:
    """A worker letting the conversation go abandons no turn: the shutdown
    pass or the conversation's next owner settles the delivery."""
    failed = await _submit_failing_with(
        SplitDeliveryUncertain(ErrorCode.PROTOCOL_ERROR, "split returned HTTP 502"),
        draining=True,
    )

    final = await failed.persistence.get_worker_snapshot(failed.conversation_id)
    assert final.active_turn is not None
    assert failed.persistence.commands[failed.command.id].status is CommandStatus.DELIVERY_STARTED
    assert failed.runtime.managed is not None
    assert not failed.publisher.events


class _ReadingAdapter(_Adapter):
    """An adapter that reads its harness's model calls (``ModelCallReader``)."""

    def __init__(self, *, delay: float = 0.0) -> None:
        super().__init__()
        self.delay = delay
        self.asked: list[UUID] = []

    async def turn_model_calls(self, session: HarnessSession, turn_id: UUID) -> Any:
        self.asked.append(turn_id)
        await asyncio.sleep(self.delay)
        text = "You are a coding agent."
        digest = section_digest(PromptSectionKind.INSTRUCTIONS, None, text)
        return TurnModelCallsReport(
            status=TurnModelCallsStatus.RECORDED,
            capture=TurnModelCallsCapture(
                turn_id=turn_id,
                calls=(ModelCall(index=0, input=(digest,)),),
                sections=(
                    PromptSection(
                        digest=digest,
                        kind=PromptSectionKind.INSTRUCTIONS,
                        title="Base instructions",
                        text=text,
                    ),
                ),
            ),
        )


async def _run_one_turn(adapter: _Adapter) -> tuple[MemoryPersistence, CommandProcessor, UUID]:
    """Deliver one turn the adapter completes; returns once it has ended."""
    now, state, command, persistence = _seed_submit()
    claimed = command.model_copy(
        update={
            "status": CommandStatus.CLAIMED,
            "worker_id": "worker-1",
            "attempts": 1,
            "lease_expires_at": now + timedelta(seconds=30),
        }
    )
    persistence.commands[claimed.id] = claimed
    runtime = _Runtime(persistence, adapter)
    processor = CommandProcessor(persistence, RecordingPublisher(), runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"
    await processor._execute_command(claimed)
    for _ in range(300):
        final = await persistence.get_worker_snapshot(state.conversation.id)
        if final.active_turn is None and adapter.submissions:
            break
        await asyncio.sleep(0.01)
    return persistence, processor, adapter.submissions[0].turn_id


@pytest.mark.asyncio
async def test_an_ended_turn_stores_the_model_calls_its_adapter_read() -> None:
    adapter = _ReadingAdapter()
    persistence, processor, turn_id = await _run_one_turn(adapter)
    for _ in range(300):
        if turn_id in persistence.turn_model_calls:
            break
        await asyncio.sleep(0.01)
    await processor.stop()

    assert adapter.asked == [turn_id]
    stored = persistence.turn_model_calls[turn_id]
    assert stored.status is TurnModelCallsStatus.RECORDED
    assert stored.capture is not None
    assert [call.index for call in stored.capture.calls] == [0]


@pytest.mark.asyncio
async def test_an_adapter_without_a_reader_stores_not_recorded() -> None:
    persistence, processor, turn_id = await _run_one_turn(_Adapter())
    for _ in range(300):
        if turn_id in persistence.turn_model_calls:
            break
        await asyncio.sleep(0.01)
    await processor.stop()

    assert persistence.turn_model_calls[turn_id].status is TurnModelCallsStatus.NOT_RECORDED


@pytest.mark.asyncio
async def test_stopping_the_worker_cancels_reads_still_running() -> None:
    adapter = _ReadingAdapter(delay=60)
    persistence, processor, turn_id = await _run_one_turn(adapter)
    for _ in range(300):
        if adapter.asked:
            break
        await asyncio.sleep(0.01)
    # The turn ended and was published before the read was asked.
    assert (
        await persistence.get_worker_snapshot(next(iter(persistence.states)))
    ).active_turn is None

    await asyncio.wait_for(processor.stop(), 5)

    assert turn_id not in persistence.turn_model_calls
    assert not processor._model_call_reads


@pytest.mark.asyncio
async def test_begin_shutdown_after_stop_stays_stopped_and_allows_restart() -> None:
    persistence = MemoryPersistence()
    runtime = _Runtime(persistence, _Adapter())
    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        runtime,  # type: ignore[arg-type]
        poll_interval=0.01,
    )
    await processor.start("worker-1")
    assert processor.is_running is True
    assert processor.is_draining is False

    processor.begin_shutdown()
    assert processor.is_draining is True
    await processor.stop()
    assert processor.is_running is False
    assert processor.is_draining is False

    # A second begin_shutdown (as service._shutdown_components invokes) must
    # not flip a stopped processor back to draining / running.
    processor.begin_shutdown()
    assert processor.is_running is False
    assert processor.is_draining is False
    assert processor._claims_enabled is False

    processor.set_claims_enabled(True)
    await processor.start("worker-2")
    assert processor.is_running is True
    assert processor.is_draining is False
    assert processor.claim_loop_healthy is True
    assert processor._worker_id == "worker-2"
    await processor.stop()


@pytest.mark.asyncio
async def test_stop_keeps_draining_true_while_in_flight_tasks_unwind() -> None:
    from talktoharnesses.application.command_processor import _ProcessorStopped

    persistence = MemoryPersistence()
    runtime = _Runtime(persistence, _Adapter())
    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        runtime,  # type: ignore[arg-type]
        poll_interval=0.01,
    )
    await processor.start("worker-1")
    cid = uuid4()
    entered = asyncio.Event()
    observed: list[tuple[bool, bool]] = []

    async def in_flight() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            observed.append((processor.is_draining, processor._letting_go(cid)))
            raise

    slot = processor._slot(cid)
    slot.command_tasks[uuid4()] = asyncio.create_task(in_flight())
    slot.pump = asyncio.create_task(in_flight())
    await entered.wait()

    await processor.stop()
    assert observed == [(True, True), (True, True)]
    assert processor._state == _ProcessorStopped(claims_enabled=False)


@pytest.mark.asyncio
async def test_renew_command_lease_enforces_fence_state() -> None:
    now, state = _bound_state()
    cid = state.conversation.id
    persistence = MemoryPersistence()
    persistence.seed(state)
    command = Command(
        conversation_id=cid,
        kind=CommandKind.INTERRUPT,
        status=CommandStatus.CLAIMED,
        idempotency_key="lease-fence-1",
        payload=InterruptPayload(),
        created_at=now,
        worker_id="worker-1",
        attempts=1,
        lease_expires_at=now + timedelta(seconds=30),
    )
    persistence.commands[command.id] = command

    recorded_fences: list[int | None] = []
    original_renew = persistence.renew_command_lease

    async def spy_renew(
        command_id: UUID,
        worker_id: str,
        *,
        lease_duration: float,
        fence: int | None = None,
    ) -> None:
        recorded_fences.append(fence)
        await original_renew(command_id, worker_id, lease_duration=lease_duration, fence=fence)

    persistence.renew_command_lease = spy_renew  # type: ignore[method-assign]

    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        _Runtime(persistence, _Adapter()),  # type: ignore[arg-type]
    )
    processor._worker_id = "worker-1"

    # Unfenced slot passes fence=None.
    await processor.renew_command_lease(command)
    assert recorded_fences == [None]

    # Fenced slot passes the integer fence.
    from talktoharnesses.application.persistence_types import ConversationLease

    persistence.ownership[cid] = ConversationLease(
        worker_id="worker-1",
        fence=7,
        expires_at=datetime.now(UTC) + timedelta(seconds=60),
    )
    processor.set_fence(cid, 7)
    await processor.renew_command_lease(command)
    assert recorded_fences == [None, 7]

    # Once the fence is lost, renew_command_lease fails closed with STALE_OWNER
    # without issuing an unfenced persistence renewal.
    processor._lose_fence(cid)
    with pytest.raises(DomainError) as exc_info:
        await processor.renew_command_lease(command)
    assert exc_info.value.code is ErrorCode.STALE_OWNER
    assert recorded_fences == [None, 7]


@pytest.mark.asyncio
async def test_spawn_lease_keepalive_cancels_parent_when_fence_is_lost() -> None:
    now, state = _bound_state()
    cid = state.conversation.id
    persistence = MemoryPersistence()
    persistence.seed(state)
    command = Command(
        conversation_id=cid,
        kind=CommandKind.INTERRUPT,
        status=CommandStatus.CLAIMED,
        idempotency_key="lease-keepalive-1",
        payload=InterruptPayload(),
        created_at=now,
        worker_id="worker-1",
        attempts=1,
        lease_expires_at=now + timedelta(seconds=30),
    )
    persistence.commands[command.id] = command

    from talktoharnesses.application.persistence_types import ConversationLease

    persistence.ownership[cid] = ConversationLease(
        worker_id="worker-1",
        fence=7,
        expires_at=datetime.now(UTC) + timedelta(seconds=60),
    )

    first_tick = asyncio.Event()
    recorded_fences: list[int | None] = []
    original_renew = persistence.renew_command_lease

    async def spy_renew(
        command_id: UUID,
        worker_id: str,
        *,
        lease_duration: float,
        fence: int | None = None,
    ) -> None:
        recorded_fences.append(fence)
        await original_renew(command_id, worker_id, lease_duration=lease_duration, fence=fence)
        first_tick.set()

    persistence.renew_command_lease = spy_renew  # type: ignore[method-assign]

    processor = CommandProcessor(
        persistence,
        RecordingPublisher(),
        _Runtime(persistence, _Adapter()),  # type: ignore[arg-type]
        lease_seconds=0.03,
    )
    processor._worker_id = "worker-1"
    processor.set_fence(cid, 7)

    parent_cancelled = False

    async def delivery_task() -> None:
        nonlocal parent_cancelled
        lease_task = processor.spawn_lease_keepalive(command)
        assert lease_task is not None
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            parent_cancelled = True
            raise
        finally:
            await processor.cancel_lease_keepalive(lease_task)

    parent = asyncio.create_task(delivery_task())
    await asyncio.wait_for(first_tick.wait(), timeout=2)
    assert recorded_fences == [7]

    processor._lose_fence(cid)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(parent, timeout=2)
    assert parent_cancelled is True
    assert recorded_fences == [7]
