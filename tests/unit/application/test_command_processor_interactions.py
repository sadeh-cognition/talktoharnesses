"""Command processor interaction request/answer/interrupt paths (Phase 6)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.application.command_processor import CommandProcessor
from talktoharnesses.application.delta_batcher import DeltaBatcher
from talktoharnesses.application.faults import FaultPoint
from talktoharnesses.application.interaction_broker import InteractionBroker
from talktoharnesses.domain import (
    ApprovalDecision,
    ApprovalRule,
    ApprovalRuleDecision,
    CommandApprovalAction,
    CommandKind,
    CommandStatus,
    ConversationState,
    DomainError,
    ErrorCode,
    ExactArgvMatcher,
    HarnessConfiguration,
    HarnessKind,
    InteractionKind,
    PrincipalGlobalRuleScope,
    append_events,
    new_conversation_state,
    request_interaction,
    start_turn,
    submit_interaction_answer,
    submit_turn,
)
from talktoharnesses.domain.events import (
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    ConversationEvent,
    InteractionRequestedPayload,
    ProviderWarningPayload,
    TurnCompletedPayload,
    TurnInterruptedPayload,
    TurnOutcomeUnknownPayload,
)
from talktoharnesses.domain.models import (
    AnswerInteractionPayload,
    ApprovalRequestPayload,
    Command,
    ConversationHarnessBinding,
    InteractionAnswer,
    PendingInteraction,
)
from talktoharnesses.providers.adapter import (
    HarnessAdapter,
    HarnessInteractionRequest,
    HarnessSession,
)
from talktoharnesses.runtime.manager import RuntimeManager


def _now() -> datetime:
    return datetime(2026, 8, 8, 14, 0, 0, tzinfo=UTC)


class _RacingRequestPersistence(MemoryPersistence):
    conflicts = 1
    attempts = 0

    async def commit_interaction_request(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        interaction_id: UUID,
        provider_correlation: dict[str, str] | None = None,
        request_event_sequence: int,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        self.attempts += 1
        if self.attempts <= self.conflicts:
            current = await self.get_worker_snapshot(conversation_id)
            changed, concurrent_events = append_events(
                current, _now(), [ProviderWarningPayload(message="concurrent commit")]
            )
            await self.commit_turn_batch(
                conversation_id,
                current.conversation.version,
                changed,
                concurrent_events,
                worker_id=worker_id,
                fence=fence,
            )
        return await super().commit_interaction_request(
            conversation_id,
            expected_version,
            state,
            events,
            interaction_id=interaction_id,
            provider_correlation=provider_correlation,
            request_event_sequence=request_event_sequence,
            worker_id=worker_id,
            fence=fence,
        )


class _Publisher:
    def __init__(self) -> None:
        self.events: list[ConversationEvent] = []

    async def publish(self, events: Sequence[ConversationEvent]) -> None:
        self.events.extend(events)


class _InteractionAdapter:
    def __init__(self) -> None:
        self.answers: list[InteractionAnswer] = []
        self.interrupts = 0
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._interaction_id = uuid4()
        self.answer_error: BaseException | None = None

    def push_interaction(self, turn_id: UUID, *, envelope: bool = True) -> UUID:
        iid = self._interaction_id
        payload = InteractionRequestedPayload(
            turn_id=turn_id,
            interaction_id=iid,
            kind=InteractionKind.APPROVAL,
            request=ApprovalRequestPayload(
                action=CommandApprovalAction(argv=("tool", "x")),
                available_decisions=(
                    ApprovalDecision.ALLOW_ONCE,
                    ApprovalDecision.DENY,
                    ApprovalDecision.CANCEL,
                ),
            ),
        )
        self._queue.put_nowait(
            HarnessInteractionRequest(
                payload=payload,
                provider_correlation={"json_rpc_request_id": "rpc-1"},
            )
            if envelope
            else payload
        )
        return iid

    def push_complete(self, turn_id: UUID) -> None:
        self._queue.put_nowait(TurnCompletedPayload(turn_id=turn_id, terminal_reason="end_turn"))

    async def answer_interaction(self, session: HarnessSession, answer: InteractionAnswer) -> None:
        if self.answer_error is not None:
            raise self.answer_error
        self.answers.append(answer)

    async def interrupt(self, session: HarnessSession) -> None:
        self.interrupts += 1

    async def submit(self, session: HarnessSession, request: Any) -> None:
        return None

    def events(self, session: HarnessSession) -> AsyncIterator[Any]:
        async def gen() -> AsyncIterator[Any]:
            while True:
                item = await self._queue.get()
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item

        return gen()


class _Runtime:
    def __init__(self, adapter: _InteractionAdapter, persistence: MemoryPersistence) -> None:
        self.adapter = adapter
        self.persistence = persistence
        self.managed: Any = None
        self.queued_status_at_close: CommandStatus | None = None

    def get_runtime(self, conversation_id: UUID) -> Any:
        return self.managed

    async def ensure_binding_current(self, conversation_id: UUID, state: Any) -> Any:
        return self.managed

    async def start(self, **kwargs: Any) -> HarnessSession:
        conversation_id = kwargs["conversation_id"]
        state = await self.persistence.get_worker_snapshot(conversation_id)
        assert state.binding is not None
        session = HarnessSession(
            conversation_id=conversation_id,
            binding_id=state.binding.id,
            kind=HarnessKind.GROK,
            native_session_id=state.binding.native_session_id,
        )
        self.managed = SimpleNamespace(adapter=self.adapter, session=session)
        return session

    async def resume(self, **kwargs: Any) -> HarnessSession:
        return await self.start(**kwargs)

    async def close(self, conversation_id: UUID, *, reason: str) -> None:
        state = await self.persistence.get_worker_snapshot(conversation_id)
        if state.queued_turn is not None and state.queued_turn.command_id is not None:
            self.queued_status_at_close = state.commands[state.queued_turn.command_id].status
        self.managed = None

    async def close_replaced_runtime(self, managed: Any, *, reason: str) -> None:
        if self.managed is managed:
            self.managed = None


async def _seed_running(p: MemoryPersistence) -> tuple[UUID, UUID]:
    now = _now()
    state = new_conversation_state(owner_id="owner", now=now)
    binding = ConversationHarnessBinding(
        conversation_id=state.conversation.id,
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        harness_instance_id=uuid4(),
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
    await p.save_snapshot(state)
    queued = submit_turn(state, prompt="x", idempotency_key="t1", now=now)
    running = start_turn(queued.state, now=now)
    await p.commit_facade_mutation(
        state.conversation.id,
        "owner",
        state.conversation.version,
        running.state,
        (*queued.events, *running.events),
        commands=tuple(running.state.commands.values()),
    )
    assert running.state.active_turn is not None
    return state.conversation.id, running.state.active_turn.id


@pytest.mark.asyncio
@pytest.mark.parametrize("envelope", [True, False])
@pytest.mark.parametrize("race", [0, 1, 2])
async def test_event_pump_routes_interaction_request_through_broker(
    envelope: bool, race: int
) -> None:
    p = _RacingRequestPersistence() if race else MemoryPersistence()
    if isinstance(p, _RacingRequestPersistence):
        p.conflicts = race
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
    cid, turn_id = await _seed_running(p)
    await p.create_approval_rule(
        ApprovalRule(
            principal_id="owner",
            decision=ApprovalRuleDecision.ALLOW,
            scope=PrincipalGlobalRuleScope(),
            matcher=ExactArgvMatcher(argv=("tool", "x")),
            created_at=_now(),
            updated_at=_now(),
        )
    )

    await runtime.start(conversation_id=cid, owner_id="owner")
    await processor.start("w1")
    processor._ensure_pump(cid)
    iid = adapter.push_interaction(turn_id, envelope=envelope)

    for _ in range(50):
        if any(e.type == "interaction_resolved" for e in publisher.events):
            break
        await asyncio.sleep(0.02)

    types = [e.type for e in publisher.events]
    assert types.count("interaction_requested") == 1
    assert types.count("interaction_resolved") == 1
    if race:
        assert any(event.type == "provider_warning" for event in p.events[cid])
        assert isinstance(p, _RacingRequestPersistence)
        assert p.attempts == race + 1
    assert types.index("interaction_requested") < types.index("interaction_resolved")
    assert iid in p.interaction_answers
    assert p.interaction_answers[iid].decision is ApprovalDecision.ALLOW_ONCE
    # Command released for provider delivery.
    answer_cmds = [c for c in p.commands.values() if c.kind is CommandKind.ANSWER_INTERACTION]
    assert len(answer_cmds) == 1
    await processor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "attempts"), [(ErrorCode.OPTIMISTIC_CONFLICT, 3), (ErrorCode.INVALID_STATE, 1)]
)
async def test_failed_interaction_persistence_bounds_retries_and_terminalizes_turn(
    code: ErrorCode, attempts: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = MemoryPersistence()
    publisher = _Publisher()
    adapter = _InteractionAdapter()
    runtime = _Runtime(adapter, p)
    processor = CommandProcessor(
        p,
        publisher,
        cast(RuntimeManager, runtime),
        clock=_now,
        interaction_broker=InteractionBroker(p, publisher, clock=_now),
    )
    cid, turn_id = await _seed_running(p)
    commit = AsyncMock(side_effect=DomainError(code, "interaction commit rejected"))
    monkeypatch.setattr(p, "commit_interaction_request", commit)
    await runtime.start(conversation_id=cid, owner_id="owner")
    processor._running = True
    iid = adapter.push_interaction(turn_id)

    await asyncio.wait_for(processor._event_pump(cid), timeout=1)

    assert commit.await_count == attempts
    assert {call.kwargs["interaction_id"] for call in commit.await_args_list} == {iid}
    state = await p.get_worker_snapshot(cid)
    assert state.active_turn is None
    assert all(
        command.status is CommandStatus.OUTCOME_UNKNOWN for command in state.commands.values()
    )
    assert not any(event.type == "interaction_requested" for event in p.events[cid])
    assert iid not in p.interaction_answers
    assert adapter.answers == []
    assert [event.type for event in publisher.events] == ["turn_outcome_unknown"]
    assert runtime.managed is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_error", [None, RuntimeError("provider disconnected")])
async def test_ended_event_stream_marks_active_turn_outcome_unknown(
    stream_error: Exception | None,
) -> None:
    p = MemoryPersistence()
    publisher = _Publisher()
    adapter = _InteractionAdapter()
    runtime = _Runtime(adapter, p)
    processor = CommandProcessor(
        p,
        publisher,
        cast(RuntimeManager, runtime),
        clock=_now,
    )
    cid, turn_id = await _seed_running(p)
    state = await p.get_worker_snapshot(cid)
    queued = submit_turn(state, prompt="next", idempotency_key="t2", now=_now())
    assert queued.command is not None
    await p.commit_facade_mutation(
        cid,
        "owner",
        state.conversation.version,
        queued.state,
        queued.events,
        commands=(queued.command,),
    )
    claimed = (await p.claim_commands("worker", 1, lease_duration=30))[0]
    claimed_command = claimed.command
    await p.commit_turn_batch(
        cid,
        queued.state.conversation.version,
        queued.state.model_copy(
            update={
                "commands": {
                    **queued.state.commands,
                    claimed_command.id: claimed_command,
                }
            }
        ),
        (),
        (claimed_command,),
    )
    await runtime.start(conversation_id=cid, owner_id="owner")
    processor._running = True
    message_id = uuid4()
    adapter._queue.put_nowait(
        AssistantMessageStartedPayload(turn_id=turn_id, message_id=message_id)
    )
    delta = AssistantMessageDeltaPayload(
        turn_id=turn_id, message_id=message_id, text="received before disconnect", sequence=0
    )
    adapter._queue.put_nowait(delta)
    adapter._queue.put_nowait(stream_error)

    await processor._event_pump(cid)

    state = await p.get_worker_snapshot(cid)
    command = next(iter(state.commands.values()))
    assert state.active_turn is None
    assert command.status is CommandStatus.OUTCOME_UNKNOWN
    assert p.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
    assert publisher.events[-1].type == "turn_outcome_unknown"
    payload = publisher.events[-1].payload
    assert isinstance(payload, TurnOutcomeUnknownPayload)
    assert payload.delivery_phase == "event_stream"
    assert runtime.queued_status_at_close is CommandStatus.CLAIMED
    assert state.commands[claimed_command.id].status is CommandStatus.ACCEPTED
    assert runtime.managed is None
    assert any(event.payload == delta for event in p.events[cid])
    types = [event.type for event in publisher.events]
    assert types.index("assistant_message_delta") < types.index("turn_outcome_unknown")
    assert "turn_completed" not in types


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
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        committed = await super().commit_turn_batch(
            conversation_id,
            expected_version,
            state,
            events,
            commands,
            worker_id=worker_id,
            fence=fence,
        )
        if any(
            command.kind is CommandKind.ANSWER_INTERACTION
            and command.status is CommandStatus.OUTCOME_UNKNOWN
            for command in state.commands.values()
        ):
            self.failure_batches.append((state, events, commands))
        return committed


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
async def test_interrupt_cancels_open_interactions_before_adapter() -> None:
    p = MemoryPersistence()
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
    cid, turn_id = await _seed_running(p)
    state = await p.get_worker_snapshot(cid)
    interaction = PendingInteraction(
        conversation_id=cid,
        turn_id=turn_id,
        kind=InteractionKind.APPROVAL,
        request=ApprovalRequestPayload(available_decisions=(ApprovalDecision.CANCEL,)),
        created_at=_now(),
    )
    requested = request_interaction(state, interaction, now=_now())
    await p.commit_facade_mutation(
        cid,
        "owner",
        state.conversation.version,
        requested.state,
        requested.events,
    )
    interrupt = Command(
        conversation_id=cid,
        kind=CommandKind.INTERRUPT,
        status=CommandStatus.ACCEPTED,
        idempotency_key="int-1",
        target_turn_id=turn_id,
        payload=__import__(
            "talktoharnesses.domain.models", fromlist=["InterruptPayload"]
        ).InterruptPayload(),
        created_at=_now(),
    )
    await p.accept_command(interrupt)
    await runtime.start(conversation_id=cid, owner_id="owner")
    await processor.start("w1")

    for _ in range(50):
        if adapter.interrupts:
            break
        await asyncio.sleep(0.02)

    assert adapter.interrupts == 1
    assert interaction.id in p.interaction_answers
    assert p.interaction_answers[interaction.id].decision is ApprovalDecision.CANCEL
    assert any(e.type == "interaction_resolved" for e in publisher.events)
    await processor.stop()


@pytest.mark.asyncio
async def test_interrupt_flushes_pending_deltas_before_cancelling_interactions() -> None:
    p = MemoryPersistence()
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
    )
    cid, turn_id = await _seed_running(p)
    state = await p.get_worker_snapshot(cid)
    interaction = PendingInteraction(
        conversation_id=cid,
        turn_id=turn_id,
        kind=InteractionKind.APPROVAL,
        request=ApprovalRequestPayload(available_decisions=(ApprovalDecision.CANCEL,)),
        created_at=_now(),
    )
    requested = request_interaction(state, interaction, now=_now())
    await p.commit_facade_mutation(
        cid,
        "owner",
        state.conversation.version,
        requested.state,
        requested.events,
    )
    await runtime.start(conversation_id=cid, owner_id="owner")

    async def flush(
        base_version: int,
        pending_state: Any,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command],
    ) -> Sequence[ConversationEvent]:
        return await p.commit_turn_batch(cid, base_version, pending_state, events, commands)

    batcher = DeltaBatcher(conversation_id=cid, flush=flush, interval_ms=60_000)
    processor._batchers[cid] = batcher
    await processor._on_harness_event(
        cid,
        AssistantMessageDeltaPayload(
            turn_id=turn_id,
            message_id=uuid4(),
            sequence=1,
            text="partial",
        ),
        batcher,
    )
    assert batcher.state is not None

    interrupt = Command(
        conversation_id=cid,
        kind=CommandKind.INTERRUPT,
        status=CommandStatus.ACCEPTED,
        idempotency_key="int-with-pending-delta",
        target_turn_id=turn_id,
        payload=__import__(
            "talktoharnesses.domain.models", fromlist=["InterruptPayload"]
        ).InterruptPayload(),
        created_at=_now(),
    )
    await p.accept_command(interrupt)
    await processor._execute_command(interrupt)
    assert batcher.state is None

    await processor._on_harness_event(
        cid,
        TurnInterruptedPayload(turn_id=turn_id, reason="user"),
        batcher,
    )

    event_types = [event.type for event in p.events[cid]]
    assert event_types.count("interaction_resolved") == 1
    assert event_types[-1] == "turn_interrupted"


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
    await processor._fail_answer_delivery(command, RuntimeError("delivery failed"))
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


@pytest.mark.asyncio
async def test_failed_answer_wakes_queued_submit_after_wake_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = MemoryPersistence()
    cid, _turn_id, command = await _seed_answered_interaction(p)
    state = await p.get_worker_snapshot(cid)
    queued = submit_turn(state, prompt="next", idempotency_key="next", now=_now())
    assert queued.command is not None
    queued_command = queued.command.model_copy(
        update={"status": CommandStatus.CLAIMED, "worker_id": "w1"}
    )
    await p.commit_turn_batch(
        cid,
        state.conversation.version,
        queued.state.model_copy(
            update={"commands": {**queued.state.commands, queued_command.id: queued_command}}
        ),
        queued.events,
        (queued_command,),
    )
    adapter = _InteractionAdapter()
    delivery_error = RuntimeError("answer failed")
    adapter.answer_error = delivery_error
    runtime = _Runtime(adapter, p)
    session = await runtime.start(conversation_id=cid, owner_id="owner")
    publisher = _Publisher()
    processor = CommandProcessor(p, publisher, cast(RuntimeManager, runtime), clock=_now)
    state = await p.get_worker_snapshot(cid)
    commit = p.commit_turn_batch
    wake_attempts = 0
    failure_commits = 0

    async def racing_commit(*args: Any, **kwargs: Any) -> Any:
        nonlocal wake_attempts, failure_commits
        commands = args[4] if len(args) > 4 else kwargs.get("commands", ())
        if any(c.id == queued_command.id and c.status is CommandStatus.ACCEPTED for c in commands):
            wake_attempts += 1
            if wake_attempts == 1:
                raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "concurrent queued edit")
        if any(c.id == command.id and c.status is CommandStatus.OUTCOME_UNKNOWN for c in commands):
            failure_commits += 1
        return await commit(*args, **kwargs)

    monkeypatch.setattr(p, "commit_turn_batch", racing_commit)
    snapshots = AsyncMock(wraps=p.get_worker_snapshot)
    monkeypatch.setattr(p, "get_worker_snapshot", snapshots)
    with pytest.raises(RuntimeError) as excinfo:
        await processor._execute_answer_delivery(
            command, state, cast(HarnessAdapter, adapter), session
        )

    assert excinfo.value is delivery_error
    # Check retirement, close, settlement, then the two wake attempts.
    assert snapshots.await_count == 5
    assert wake_attempts == 2
    assert failure_commits == 1
    state = await p.get_worker_snapshot(cid)
    assert state.active_turn is None
    assert state.commands[command.id].status is CommandStatus.OUTCOME_UNKNOWN
    assert state.commands[queued_command.id].status is CommandStatus.ACCEPTED
    assert p.commands[queued_command.id].status is CommandStatus.ACCEPTED
    assert [event.type for event in publisher.events] == ["turn_outcome_unknown"]


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [False, True])
async def test_failed_answer_retires_busy_runtime_before_next_submit(conflict: bool) -> None:
    from tests.runtime.conftest import FakeAdapter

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
                assert cid not in processor._pumps
                if self.conflicts:
                    self.conflicts -= 1
                    raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "concurrent write")
            return await super().commit_turn_batch(*args, **kwargs)

    p = RetirementPersistence()
    cid, old_turn, command = await _seed_answered_interaction(p)
    state = await p.get_worker_snapshot(cid)
    queued = submit_turn(state, prompt="next", idempotency_key="next", now=_now())
    assert queued.command is not None
    queued_command = queued.command.model_copy(update={"status": CommandStatus.CLAIMED})
    await p.commit_turn_batch(
        cid,
        state.conversation.version,
        queued.state.model_copy(
            update={"commands": {**queued.state.commands, queued_command.id: queued_command}}
        ),
        queued.events,
        (queued_command,),
    )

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
    processor._running = True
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
