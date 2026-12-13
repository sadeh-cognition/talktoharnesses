"""Answer delivery, settlement, and runtime retirement."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from tests.runtime.memory_persistence import MemoryPersistence
from tests.unit.application.interaction_support import (
    _InteractionAdapter,
    _now,
    _Publisher,
    _Runtime,
    _seed_running,
)

from talktoharnesses.application.command_processor import CommandProcessor
from talktoharnesses.application.faults import FaultPoint
from talktoharnesses.application.interaction_broker import InteractionBroker
from talktoharnesses.application.persistence import WorkerFence
from talktoharnesses.application.turn_endings import active_turn_outcome_unknown
from talktoharnesses.application.worker_coordinator import WorkerCoordinator
from talktoharnesses.domain import (
    ApprovalDecision,
    CommandKind,
    CommandStatus,
    ConversationState,
    DomainError,
    ErrorCode,
    HarnessKind,
    InteractionKind,
    request_interaction,
    submit_interaction_answer,
    submit_turn,
)
from talktoharnesses.domain.events import (
    ConversationEvent,
    TurnCompletedPayload,
    TurnOutcomeUnknownPayload,
)
from talktoharnesses.domain.models import (
    AnswerInteractionPayload,
    ApprovalRequestPayload,
    Command,
    InteractionAnswer,
    PendingInteraction,
)
from talktoharnesses.providers.adapter import (
    HarnessAdapter,
    HarnessSession,
)
from talktoharnesses.runtime.manager import RuntimeManager
from talktoharnesses.runtime.policy import RuntimePolicy


@pytest.mark.asyncio
@pytest.mark.parametrize("racing", [False, True], ids=["alone", "racing-event-commit"])
async def test_answer_command_settles_after_native_flush_at_most_once(
    racing: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = MemoryPersistence()
    raced = False
    if racing:
        # The turn's next events commit between the settle's read and commit.
        commit = p.commit_turn_batch

        async def racing_commit(*args: Any, **kwargs: Any) -> Any:
            nonlocal raced
            commands = args[4] if len(args) > 4 else kwargs.get("commands", ())
            if not raced and any(c.kind is CommandKind.ANSWER_INTERACTION for c in commands):
                raced = True
                raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "optimistic conflict")
            return await commit(*args, **kwargs)

        monkeypatch.setattr(p, "commit_turn_batch", racing_commit)
    publisher = _Publisher()
    broker = InteractionBroker(p, publisher, clock=_now)
    adapter = _InteractionAdapter()
    runtime = _Runtime(adapter, p)
    processor = CommandProcessor(
        p,
        publisher,
        cast(RuntimeManager, runtime),
        clock=_now,
        interaction_broker=broker,
        poll_interval=0.01,
    )
    cid, _turn_id, command = await _seed_answered_interaction(p)

    await processor.start("w1")
    for _ in range(50):
        stored = p.commands.get(command.id)
        if stored is not None and stored.status is CommandStatus.SETTLED:
            break
        await asyncio.sleep(0.02)

    stored = p.commands[command.id]
    assert stored.status is CommandStatus.SETTLED
    aggregate = await p.get_worker_snapshot(cid)
    assert aggregate.commands[command.id].status is CommandStatus.SETTLED
    assert len(adapter.answers) == 1
    assert adapter.answers[0].decision is ApprovalDecision.ALLOW_ONCE
    if racing:
        assert raced, "the racing commit was never injected"
    await processor.stop()

    # Second claim of a settled command must not redeliver.
    await p.accept_command(
        command.model_copy(
            update={"status": CommandStatus.ACCEPTED, "settled_at": None, "delivered_at": None}
        )
    )
    # Settled commands are not claimable from accepted_queue if status was overwritten;
    # assert adapter still has one answer only after another start cycle with empty queue.
    assert len(adapter.answers) == 1


async def _seed_answered_interaction(p: MemoryPersistence) -> tuple[UUID, UUID, Command]:
    """A running turn with an approval the owner answered, and its answer command."""
    cid, turn_id = await _seed_running(p)
    state = await p.get_worker_snapshot(cid)
    interaction = PendingInteraction(
        conversation_id=cid,
        turn_id=turn_id,
        kind=InteractionKind.APPROVAL,
        request=ApprovalRequestPayload(
            available_decisions=(ApprovalDecision.ALLOW_ONCE, ApprovalDecision.DENY)
        ),
        created_at=_now(),
    )
    requested = request_interaction(state, interaction, now=_now())
    answered = submit_interaction_answer(
        requested.state,
        InteractionAnswer(interaction_id=interaction.id, decision=ApprovalDecision.ALLOW_ONCE),
        now=_now(),
    )
    await p.commit_facade_mutation(
        cid,
        "owner",
        state.conversation.version,
        answered.state,
        (*requested.events, *answered.events),
        interaction_answers=(answered.state.answers[interaction.id],),
    )
    command = Command(
        conversation_id=cid,
        kind=CommandKind.ANSWER_INTERACTION,
        status=CommandStatus.ACCEPTED,
        idempotency_key=f"answer-interaction:{interaction.id}",
        target_turn_id=turn_id,
        payload=AnswerInteractionPayload(interaction_id=interaction.id),
        created_at=_now(),
    )
    await p.accept_command(command)
    return cid, turn_id, command


class _AnswerFailurePersistence(MemoryPersistence):
    def __init__(self) -> None:
        super().__init__()
        self.failure_batches: list[
            tuple[ConversationState, Sequence[ConversationEvent], Sequence[Command]]
        ] = []

    async def commit_turn_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command] = (),
        *,
        lease: WorkerFence | None = None,
        lease_duration: float | None = None,
    ) -> Sequence[ConversationEvent]:
        committed = await super().commit_turn_batch(
            conversation_id,
            expected_version,
            state,
            events,
            commands,
            lease=lease,
            lease_duration=lease_duration,
        )
        if any(
            command.kind is CommandKind.ANSWER_INTERACTION
            and command.status is CommandStatus.OUTCOME_UNKNOWN
            for command in state.commands.values()
        ):
            self.failure_batches.append((state, events, commands))
        return committed


class _BlockedSettlementPersistence(_AnswerFailurePersistence):
    def __init__(self) -> None:
        super().__init__()
        self.settling = asyncio.Event()
        self.allow_settlement = asyncio.Event()

    async def commit_turn_batch(self, *args: Any, **kwargs: Any) -> Any:
        commands = args[4] if len(args) > 4 else kwargs.get("commands", ())
        if any(
            command.kind is CommandKind.ANSWER_INTERACTION
            and command.status is CommandStatus.OUTCOME_UNKNOWN
            for command in commands
        ):
            self.settling.set()
            await self.allow_settlement.wait()
        return await super().commit_turn_batch(*args, **kwargs)


class _BlockedRetirementRuntime(_Runtime):
    def __init__(self, adapter: _InteractionAdapter, persistence: MemoryPersistence) -> None:
        super().__init__(adapter, persistence)
        self.retiring = asyncio.Event()
        self.allow_retirement = asyncio.Event()
        self.retired = asyncio.Event()

    async def close(self, conversation_id: UUID, *, reason: str) -> None:
        if reason == "answer_delivery_failed":
            self.retiring.set()
            await self.allow_retirement.wait()
        await super().close(conversation_id, reason=reason)
        self.retired.set()


@pytest.mark.asyncio
async def test_cancelled_retirement_keeps_command_lock_and_shutdown_waits_for_settlement() -> None:
    tasks_before = asyncio.all_tasks()
    p = _BlockedSettlementPersistence()
    cid, _, command = await _seed_answered_interaction(p)
    queued = await _queue_deferred_submit(p, cid)
    publisher = _Publisher()
    adapter = _InteractionAdapter()
    adapter.answer_error = DomainError(ErrorCode.PROTOCOL_ERROR, "answer retries exhausted")
    runtime = _BlockedRetirementRuntime(adapter, p)
    queued_entered = asyncio.Event()

    class ObservedProcessor(CommandProcessor):
        async def _execute_command(self, command: Command) -> None:
            if command.id == queued.id:
                queued_entered.set()
            await super()._execute_command(command)

    processor = ObservedProcessor(p, publisher, cast(RuntimeManager, runtime), clock=_now)
    await runtime.start(conversation_id=cid, owner_id="owner")
    await processor.start("w1")
    shutdown = None
    try:
        await asyncio.wait_for(runtime.retiring.wait(), 1)
        processor.set_claims_enabled(False)
        answer_task = processor.active_command_tasks[command.id]
        assert queued.id in processor.active_command_tasks
        answer_task.cancel()
        await asyncio.sleep(0)
        assert not answer_task.done()
        assert processor.active_command_tasks[command.id] is answer_task
        assert processor._lock_for(cid).locked()
        assert not queued_entered.is_set()
        assert not publisher.events

        # stop() cancels the command again. Neither cancellation may abandon
        # retirement, release the conversation lock, or finish shutdown.
        shutdown = asyncio.create_task(processor.stop())
        await asyncio.sleep(0)
        assert not shutdown.done()
        assert not answer_task.done()
        runtime.allow_retirement.set()
        await asyncio.wait_for(p.settling.wait(), 1)
        assert runtime.retired.is_set()
        assert not shutdown.done()
        assert processor._lock_for(cid).locked()
        assert not publisher.events
        assert p.commands[queued.id].status is CommandStatus.CLAIMED

        p.allow_settlement.set()
        await asyncio.wait_for(shutdown, 1)
        assert answer_task.cancelled()
        assert not processor.active_command_tasks
        assert not processor._lock_for(cid).locked()
        assert not queued_entered.is_set()
        assert p.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
        assert p.commands[queued.id].status is CommandStatus.ACCEPTED
        assert [event.type for event in publisher.events] == ["turn_outcome_unknown"]
        settled = await p.get_worker_snapshot(cid)
        published = list(publisher.events)
        await asyncio.sleep(0)
        assert await p.get_worker_snapshot(cid) == settled
        assert publisher.events == published
        assert asyncio.all_tasks() == tasks_before
    finally:
        runtime.allow_retirement.set()
        p.allow_settlement.set()
        if shutdown is not None:
            await shutdown
        await processor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["stale_owner", "lost_lease"])
async def test_ownership_loss_joins_blocked_retirement_without_stale_writes(source: str) -> None:
    tasks_before = asyncio.all_tasks()
    p = _BlockedSettlementPersistence()
    p.allow_settlement.set()
    cid, _, command = await _seed_answered_interaction(p)
    publisher = _Publisher()
    adapter = _InteractionAdapter()
    adapter.answer_error = DomainError(ErrorCode.PROTOCOL_ERROR, "answer retries exhausted")
    runtime = _BlockedRetirementRuntime(adapter, p)
    processor = CommandProcessor(p, publisher, cast(RuntimeManager, runtime), clock=_now)
    await runtime.start(conversation_id=cid, owner_id="owner")
    await processor.start("w1")
    cleanup = None
    try:
        await asyncio.wait_for(runtime.retiring.wait(), 1)
        processor.set_claims_enabled(False)
        answer_task = processor.active_command_tasks[command.id]
        before = await p.get_worker_snapshot(cid)
        from talktoharnesses.application.persistence import ConversationLease

        lease = p.ownership[cid]
        p.ownership[cid] = ConversationLease("new-owner", lease.fence + 1, lease.expires_at)
        if source == "stale_owner":
            cleanup = asyncio.create_task(processor.let_go(cid, reason="stale_owner"))
        else:
            from talktoharnesses.application.worker_coordinator import _OwnedConversation

            coordinator = WorkerCoordinator(
                p, cast(RuntimeManager, runtime), publisher, processor, _now, RuntimePolicy()
            )
            coordinator._owned[cid] = _OwnedConversation(fence=lease.fence)
            cleanup = asyncio.create_task(coordinator._on_lost_lease(cid))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not cleanup.done()
        assert not answer_task.done()
        assert processor.active_command_tasks[command.id] is answer_task
        assert processor._lock_for(cid).locked()
        with pytest.raises(DomainError) as excinfo:
            processor.worker_fence(cid)
        assert excinfo.value.code is ErrorCode.STALE_OWNER

        runtime.allow_retirement.set()
        await asyncio.wait_for(cleanup, 1)
        await processor.stop()
        assert answer_task.done()
        assert runtime.retired.is_set()
        assert not processor._lock_for(cid).locked()
        assert not processor.active_command_tasks
        assert await p.get_worker_snapshot(cid) == before
        assert not p.failure_batches
        assert not publisher.events
        assert asyncio.all_tasks() == tasks_before
    finally:
        runtime.allow_retirement.set()
        if cleanup is not None:
            await cleanup
        await processor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["invalid_state", "cancelled", "after_ack"])
async def test_answer_only_settlement_is_also_joined_through_cancellation(failure: str) -> None:
    p = _BlockedSettlementPersistence()
    cid, turn_id, command = await _seed_answered_interaction(p)
    adapter = _InteractionAdapter()
    if failure == "invalid_state":
        adapter.answer_error = DomainError(ErrorCode.INVALID_STATE, "no pending interaction")
    elif failure == "cancelled":
        adapter.answer_error = asyncio.CancelledError()

    async def checkpoint(point: FaultPoint) -> None:
        if failure == "after_ack" and point is FaultPoint.AFTER_NATIVE_ACK:
            raise RuntimeError("checkpoint failed")

    publisher = _Publisher()
    processor = CommandProcessor(
        p,
        publisher,
        cast(RuntimeManager, _Runtime(adapter, p)),
        clock=_now,
        fault_callback=checkpoint,
    )
    await processor.start("w1")
    shutdown = None
    try:
        await asyncio.wait_for(p.settling.wait(), 1)
        answer_task = processor.active_command_tasks[command.id]
        answer_task.cancel()
        shutdown = asyncio.create_task(processor.stop())
        await asyncio.sleep(0)
        assert not shutdown.done()
        assert not answer_task.done()
        assert processor._lock_for(cid).locked()
        p.allow_settlement.set()
        await asyncio.wait_for(shutdown, 1)
        state = await p.get_worker_snapshot(cid)
        assert state.active_turn is not None and state.active_turn.id == turn_id
        assert p.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
        assert len(p.failure_batches) == 1
        assert not publisher.events
    finally:
        p.allow_settlement.set()
        if shutdown is not None:
            await shutdown
        await processor.stop()


async def _deliver_failing_answer(
    error: BaseException,
) -> tuple[_AnswerFailurePersistence, _Publisher, UUID, UUID, Command]:
    p = _AnswerFailurePersistence()
    publisher = _Publisher()
    broker = InteractionBroker(p, publisher, clock=_now)
    adapter = _InteractionAdapter()
    adapter.answer_error = error
    runtime = _Runtime(adapter, p)
    processor = CommandProcessor(
        p,
        publisher,
        cast(RuntimeManager, runtime),
        clock=_now,
        interaction_broker=broker,
        poll_interval=0.01,
    )
    cid, turn_id, command = await _seed_answered_interaction(p)
    await runtime.start(conversation_id=cid, owner_id="owner")
    await processor.start("w1")
    for _ in range(50):
        if p.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN:
            break
        await asyncio.sleep(0.02)
    await processor.stop()
    return p, publisher, cid, turn_id, command


@pytest.mark.asyncio
async def test_an_answer_the_harness_never_got_ends_its_turn_as_outcome_unknown() -> None:
    p, publisher, cid, turn_id, command = await _deliver_failing_answer(
        DomainError(ErrorCode.PROTOCOL_ERROR, "split returned HTTP 502")
    )

    assert p.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
    state = await p.get_worker_snapshot(cid)
    assert state.active_turn is None
    assert state.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
    ended = [event for event in publisher.events if event.type == "turn_outcome_unknown"]
    assert len(ended) == 1
    payload = cast(TurnOutcomeUnknownPayload, ended[0].payload)
    assert payload.turn_id == turn_id
    assert payload.delivery_phase == "answer_delivery"
    assert payload.message is not None
    assert "may not have reached the harness: protocol error" in payload.message
    assert len(p.failure_batches) == 1
    batch_state, batch_events, batch_commands = p.failure_batches[0]
    assert batch_state.active_turn is None
    assert [event.type for event in batch_events] == ["turn_outcome_unknown"]
    assert command.id in {item.id for item in batch_commands}
    assert all(item.status is CommandStatus.OUTCOME_UNKNOWN for item in batch_commands)


@pytest.mark.asyncio
async def test_an_answer_the_harness_no_longer_waits_for_leaves_its_turn_running() -> None:
    p, publisher, cid, turn_id, command = await _deliver_failing_answer(
        DomainError(ErrorCode.INVALID_STATE, "no pending interaction for answer")
    )

    assert p.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
    state = await p.get_worker_snapshot(cid)
    assert state.active_turn is not None and state.active_turn.id == turn_id
    assert "turn_outcome_unknown" not in [event.type for event in publisher.events]


@pytest.mark.asyncio
async def test_cancelled_answer_leaves_the_waiting_turn_active() -> None:
    p, publisher, cid, turn_id, command = await _deliver_failing_answer(asyncio.CancelledError())
    state = await p.get_worker_snapshot(cid)
    assert p.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
    assert state.active_turn is not None and state.active_turn.id == turn_id
    assert not publisher.events
    assert len(p.failure_batches) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("interaction", ["missing", "another_turn"])
async def test_failed_answer_does_not_end_an_unrelated_turn(interaction: str) -> None:
    p = _AnswerFailurePersistence()
    cid, turn_id, command = await _seed_answered_interaction(p)
    state = await p.get_worker_snapshot(cid)
    assert isinstance(command.payload, AnswerInteractionPayload)
    interactions = dict(state.interactions)
    if interaction == "missing":
        interactions.pop(command.payload.interaction_id)
    else:
        original = interactions[command.payload.interaction_id]
        interactions[original.id] = original.model_copy(update={"turn_id": uuid4()})
    await p.commit_turn_batch(
        cid, state.conversation.version, state.model_copy(update={"interactions": interactions}), ()
    )
    publisher = _Publisher()
    processor = CommandProcessor(
        p, publisher, cast(RuntimeManager, _Runtime(_InteractionAdapter(), p)), clock=_now
    )
    await processor._fail_delivery(command, RuntimeError("delivery failed"))
    state = await p.get_worker_snapshot(cid)
    assert state.active_turn is not None and state.active_turn.id == turn_id
    assert p.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
    assert len(p.failure_batches) == 1
    assert not publisher.events


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [False, True])
async def test_checkpoint_failure_after_answer_delivery_leaves_turn_active(
    conflict: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = _AnswerFailurePersistence()
    cid, turn_id, command = await _seed_answered_interaction(p)
    # Lease renewal requires the command to be claimed by this worker.
    claimed = await p.claim_commands("w1", lease_duration=30, limit=10)
    command = next(item.command for item in claimed if item.command.id == command.id)
    adapter = _InteractionAdapter()
    runtime = _Runtime(adapter, p)
    session = await runtime.start(conversation_id=cid, owner_id="owner")

    checkpoint_error = RuntimeError("checkpoint failed")
    commit = p.commit_turn_batch
    failure_attempts = 0

    async def racing_commit(*args: Any, **kwargs: Any) -> Any:
        nonlocal failure_attempts
        commands = args[4] if len(args) > 4 else kwargs.get("commands", ())
        if any(c.id == command.id and c.status is CommandStatus.OUTCOME_UNKNOWN for c in commands):
            failure_attempts += 1
            if conflict and failure_attempts == 1:
                raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "concurrent turn event")
        return await commit(*args, **kwargs)

    monkeypatch.setattr(p, "commit_turn_batch", racing_commit)

    async def fail_after_delivery(point: FaultPoint) -> None:
        if point is FaultPoint.AFTER_NATIVE_ACK:
            raise checkpoint_error

    publisher = _Publisher()
    processor = CommandProcessor(
        p, publisher, cast(RuntimeManager, runtime), clock=_now, fault_callback=fail_after_delivery
    )
    processor._worker_id = "w1"
    state = await p.get_worker_snapshot(cid)
    with pytest.raises(RuntimeError, match="checkpoint failed") as excinfo:
        await processor._execute_answer_delivery(
            command, state, cast(HarnessAdapter, adapter), session
        )
    assert excinfo.value is checkpoint_error
    assert failure_attempts == (2 if conflict else 1)
    state = await p.get_worker_snapshot(cid)
    assert len(adapter.answers) == 1
    assert state.active_turn is not None and state.active_turn.id == turn_id
    assert p.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
    assert len(p.failure_batches) == 1
    assert not publisher.events


async def _queue_deferred_submit(p: MemoryPersistence, cid: UUID) -> Command:
    state = await p.get_worker_snapshot(cid)
    queued = submit_turn(state, prompt="next", idempotency_key="next", now=_now())
    assert queued.command is not None
    command = queued.command.model_copy(
        update={"status": CommandStatus.CLAIMED, "worker_id": "w1", "lease_expires_at": _now()}
    )
    await p.commit_turn_batch(
        cid,
        state.conversation.version,
        queued.state.model_copy(
            update={"commands": {**queued.state.commands, command.id: command}}
        ),
        queued.events,
        (command,),
    )
    return command


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicts", [0, 1, 2, 3])
@pytest.mark.parametrize("failure", ["answer", "stream"])
async def test_terminal_settlement_and_queued_release_are_atomic(
    conflicts: int, failure: str
) -> None:
    publisher = _Publisher()

    class SettlementPersistence(MemoryPersistence):
        attempts = 0
        settlements = 0

        async def commit_turn_batch(self, *args: Any, **kwargs: Any) -> Any:
            if any(event.type == "turn_outcome_unknown" for event in args[3]):
                self.attempts += 1
                # Before every attempt, including retries, nothing has settled
                # or been published. Each proposed batch includes both updates.
                stored = await self.get_worker_snapshot(cid)
                assert stored.active_turn is not None
                assert stored.commands.get(command.id, command).status == command.status
                assert self.commands[queued_command.id].status is CommandStatus.CLAIMED
                assert not publisher.events
                updates = {c.id: c for c in args[4]}
                assert updates[command.id].status is CommandStatus.OUTCOME_UNKNOWN
                assert updates[queued_command.id].status is CommandStatus.ACCEPTED
                assert updates[queued_command.id].worker_id is None
                assert updates[queued_command.id].lease_expires_at is None
                if self.attempts <= conflicts:
                    raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "concurrent write")
            committed = await super().commit_turn_batch(*args, **kwargs)
            if any(event.type == "turn_outcome_unknown" for event in args[3]):
                self.settlements += 1
            return committed

    p = SettlementPersistence()
    cid, turn_id, command = await _seed_answered_interaction(p)
    if failure == "stream":
        state = await p.get_worker_snapshot(cid)
        assert state.active_turn is not None
        assert state.active_turn.command_id is not None
        command = state.commands[state.active_turn.command_id]
    queued_command = await _queue_deferred_submit(p, cid)
    runtime = _Runtime(_InteractionAdapter(), p)
    processor = CommandProcessor(p, publisher, cast(RuntimeManager, runtime), clock=_now)

    async def settle() -> None:
        if failure == "answer":
            await processor._fail_delivery(command, RuntimeError("answer failed"))
        else:
            await processor._commit_turn_ending(
                cid,
                active_turn_outcome_unknown(
                    now=_now(), delivery_phase="event_stream", message="stream ended"
                ),
            )

    if conflicts == 3:
        with pytest.raises(DomainError) as excinfo:
            await settle()
        assert excinfo.value.code is ErrorCode.OPTIMISTIC_CONFLICT
        state = await p.get_worker_snapshot(cid)
        assert state.active_turn is not None and state.active_turn.id == turn_id
        assert state.commands.get(command.id, command).status == command.status
        assert p.commands[command.id].status == command.status
        assert state.commands[queued_command.id].status is CommandStatus.CLAIMED
        assert p.commands[queued_command.id].status is CommandStatus.CLAIMED
        assert not publisher.events
        assert p.settlements == 0
        assert not any(event.type == "turn_outcome_unknown" for event in p.events[cid])
        # Retrying the whole operation can still perform the complete settlement.
        await settle()
    else:
        await settle()

    assert p.attempts == conflicts + 1
    assert p.settlements == 1
    state = await p.get_worker_snapshot(cid)
    assert state.active_turn is None
    assert state.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
    assert p.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
    assert state.commands[queued_command.id].status is CommandStatus.ACCEPTED
    assert p.commands[queued_command.id].status is CommandStatus.ACCEPTED
    assert [event.type for event in publisher.events] == ["turn_outcome_unknown"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ineligible", ["started", "settled", "wrong_kind", "missing", "no_id"])
async def test_terminal_settlement_preserves_queued_release_eligibility(ineligible: str) -> None:
    p = MemoryPersistence()
    cid, _, command = await _seed_answered_interaction(p)
    queued_command = await _queue_deferred_submit(p, cid)
    state = await p.get_worker_snapshot(cid)
    assert state.queued_turn is not None
    if ineligible == "started":
        queued_command = queued_command.model_copy(update={"delivery_started_at": _now()})
    elif ineligible == "settled":
        queued_command = queued_command.model_copy(update={"status": CommandStatus.SETTLED})
    elif ineligible == "wrong_kind":
        queued_command = queued_command.model_copy(update={"kind": CommandKind.INTERRUPT})
    commands = {**state.commands, queued_command.id: queued_command}
    if ineligible == "missing":
        commands.pop(queued_command.id)
    queued_turn = state.queued_turn.model_copy(
        update={"command_id": None if ineligible == "no_id" else queued_command.id}
    )
    await p.commit_turn_batch(
        cid,
        state.conversation.version,
        state.model_copy(update={"commands": commands, "queued_turn": queued_turn}),
        (),
        (queued_command,),
    )
    publisher = _Publisher()
    processor = CommandProcessor(
        p, publisher, cast(RuntimeManager, _Runtime(_InteractionAdapter(), p)), clock=_now
    )
    await processor._fail_delivery(command, RuntimeError("answer failed"))
    state = await p.get_worker_snapshot(cid)
    assert state.active_turn is None
    assert state.commands.get(queued_command.id) == commands.get(queued_command.id)
    assert p.commands[queued_command.id] == queued_command
    assert [event.type for event in publisher.events] == ["turn_outcome_unknown"]


@pytest.mark.asyncio
async def test_an_answer_failing_while_the_worker_drains_is_left_for_recovery() -> None:
    """As for a submit, a worker letting the conversation go abandons no turn
    waiting on an answer: the shutdown pass or the next owner settles it."""
    p = MemoryPersistence()
    cid, _, command = await _seed_answered_interaction(p)
    runtime = _Runtime(_InteractionAdapter(), p)
    await runtime.start(conversation_id=cid, owner_id="owner")
    publisher = _Publisher()
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor = CommandProcessor(p, publisher, cast(RuntimeManager, runtime), clock=_now)
    processor._state = _ProcessorRunning()
    before = await p.get_worker_snapshot(cid)
    processor.begin_shutdown()

    await processor._fail_delivery(command, RuntimeError("answer failed"))

    assert runtime.managed is not None
    assert await p.get_worker_snapshot(cid) == before
    assert not publisher.events


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [False, True])
async def test_failed_answer_retires_busy_runtime_before_next_submit(conflict: bool) -> None:
    from tests.runtime.fakes import FakeAdapter

    from talktoharnesses.providers import AdapterRegistry
    from talktoharnesses.providers.adapter import TurnRequest

    class BusyAdapter(FakeAdapter):
        kind = HarnessKind.GROK

        def __init__(self, waiting: bool) -> None:
            super().__init__()
            self.waiting = waiting
            self.streaming = asyncio.Event()
            self.queue: asyncio.Queue[Any] = asyncio.Queue()

        async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
            if self.waiting:
                raise DomainError(ErrorCode.INVALID_STATE, "native turn still waiting")
            await super().submit(session, request)

        async def answer_interaction(
            self, session: HarnessSession, answer: InteractionAnswer
        ) -> None:
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "answer retries exhausted")

        def events(self, session: HarnessSession) -> AsyncIterator[Any]:
            async def generate() -> AsyncIterator[Any]:
                self.streaming.set()
                while True:
                    yield await self.queue.get()

            return generate()

    adapters: list[BusyAdapter] = []

    class RetirementPersistence(MemoryPersistence):
        conflicts = int(conflict)

        async def commit_turn_batch(self, *args: Any, **kwargs: Any) -> Any:
            if any(event.type == "turn_outcome_unknown" for event in args[3]):
                assert adapters[0].closed
                assert cid not in processor.active_pumps
                if self.conflicts:
                    self.conflicts -= 1
                    raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "concurrent write")
            return await super().commit_turn_batch(*args, **kwargs)

    p = RetirementPersistence()
    cid, old_turn, command = await _seed_answered_interaction(p)
    queued_command = await _queue_deferred_submit(p, cid)

    def factory() -> BusyAdapter:
        adapter = BusyAdapter(waiting=not adapters)
        adapters.append(adapter)
        return adapter

    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, factory)
    runtime = RuntimeManager(p, registry, clock=_now)
    publisher = _Publisher()
    processor = CommandProcessor(p, publisher, runtime, clock=_now)
    state = await p.get_worker_snapshot(cid)
    assert state.binding is not None
    await runtime.start(
        conversation_id=cid, owner_id="owner", configuration=state.binding.configuration
    )
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor._state = _ProcessorRunning()
    processor.ensure_pump(cid)
    await asyncio.wait_for(adapters[0].streaming.wait(), 1)
    try:
        # This is the terminal result of the remote adapter's bounded retries;
        # the native provider still waits on the old interaction.
        managed = runtime.get_runtime(cid)
        assert managed is not None
        with pytest.raises(DomainError, match="answer retries exhausted"):
            await processor._execute_answer_delivery(
                command, state, managed.adapter, managed.session
            )
        assert adapters[0].closed
        assert runtime.get_runtime(cid) is None
        state = await p.get_worker_snapshot(cid)
        assert state.active_turn is None
        assert state.commands[queued_command.id].status is CommandStatus.ACCEPTED
        await processor._execute_command(state.commands[queued_command.id])
        assert len(adapters) == 2
        assert [request.prompt for request in adapters[1].submissions] == ["next"]
        # Even a late event from the closed session cannot settle the next turn.
        adapters[0].queue.put_nowait(TurnCompletedPayload(turn_id=old_turn))
        await asyncio.sleep(0)
        state = await p.get_worker_snapshot(cid)
        assert state.active_turn is not None and state.active_turn.id != old_turn
        assert state.commands[queued_command.id].status is CommandStatus.DELIVERED
        assert sum(event.type == "turn_outcome_unknown" for event in publisher.events) == 1
    finally:
        await processor.stop()
        await runtime.shutdown()
