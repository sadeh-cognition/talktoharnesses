"""Command processor interaction requests, ended streams, and interrupts."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, cast
from unittest.mock import AsyncMock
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

from talktoharnesses.application import command_processor as command_processor_module
from talktoharnesses.application.command_processor import CommandProcessor
from talktoharnesses.application.delta_batcher import DeltaBatcher
from talktoharnesses.application.interaction_broker import InteractionBroker
from talktoharnesses.domain import (
    ApprovalDecision,
    ApprovalRule,
    ApprovalRuleDecision,
    CommandKind,
    CommandStatus,
    ConversationState,
    DomainError,
    ErrorCode,
    ExactArgvMatcher,
    InteractionKind,
    PrincipalGlobalRuleScope,
    append_events,
    request_interaction,
    submit_turn,
)
from talktoharnesses.domain.events import (
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    ConversationEvent,
    ProviderWarningPayload,
    TurnInterruptedPayload,
    TurnOutcomeUnknownPayload,
)
from talktoharnesses.domain.models import (
    ApprovalRequestPayload,
    Command,
    PendingInteraction,
)
from talktoharnesses.runtime.manager import RuntimeManager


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
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor._state = _ProcessorRunning()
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


async def _seed_running_with_deferred_submit(p: MemoryPersistence) -> tuple[UUID, UUID, Command]:
    """A running turn with the next turn's submit claimed and deferred behind it."""
    cid, turn_id = await _seed_running(p, worker_id="worker")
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
    claimed = (await p.claim_commands("worker", 1, lease_duration=30))[0].command
    await p.commit_turn_batch(
        cid,
        queued.state.conversation.version,
        queued.state.model_copy(
            update={"commands": {**queued.state.commands, claimed.id: claimed}}
        ),
        (),
        (claimed,),
    )
    return cid, turn_id, claimed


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
    cid, turn_id, claimed_command = await _seed_running_with_deferred_submit(p)
    await runtime.start(conversation_id=cid, owner_id="owner")
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor._state = _ProcessorRunning()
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
async def test_an_event_the_dispatcher_refuses_ends_the_pump_and_its_turn_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pump's own exit retires the runtime and ends the turn, as for an
    ended stream: no event after the refused one commits, and the turn ends
    once, before the deferred submit is released."""
    p = MemoryPersistence()
    publisher = _Publisher()
    adapter = _InteractionAdapter()
    runtime = _Runtime(adapter, p)
    processor = CommandProcessor(p, publisher, cast(RuntimeManager, runtime), clock=_now)
    cid, turn_id, deferred = await _seed_running_with_deferred_submit(p)
    await runtime.start(conversation_id=cid, owner_id="owner")
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor._state = _ProcessorRunning()
    message_id = uuid4()

    def delta(text: str, sequence: int) -> AssistantMessageDeltaPayload:
        return AssistantMessageDeltaPayload(
            turn_id=turn_id, message_id=message_id, text=text, sequence=sequence
        )

    refused, after = delta("refused", 1), delta("after the refusal", 2)
    dispatch = command_processor_module.dispatch_harness_event

    def refusing_dispatch(state: ConversationState, event: Any, **kwargs: Any) -> Any:
        if event == refused:
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "unexpected event")
        return dispatch(state, event, **kwargs)

    monkeypatch.setattr(command_processor_module, "dispatch_harness_event", refusing_dispatch)
    for event in (
        AssistantMessageStartedPayload(turn_id=turn_id, message_id=message_id),
        delta("before", 0),
        refused,
        after,
    ):
        adapter._queue.put_nowait(event)

    # Ends by itself: nothing closes the fake stream.
    await asyncio.wait_for(processor._event_pump(cid), timeout=5)

    state = await p.get_worker_snapshot(cid)
    assert state.active_turn is None
    assert runtime.managed is None
    assert runtime.queued_status_at_close is CommandStatus.CLAIMED
    assert state.commands[deferred.id].status is CommandStatus.ACCEPTED
    [ended] = [e.payload for e in p.events[cid] if isinstance(e.payload, TurnOutcomeUnknownPayload)]
    assert ended.delivery_phase == "event_dispatch"
    committed = [e.payload for e in p.events[cid]]
    assert delta("before", 0) in committed
    assert after not in committed


@pytest.mark.asyncio
async def test_the_pump_of_a_replaced_runtime_leaves_the_new_one_and_its_turn() -> None:
    p = MemoryPersistence()
    publisher = _Publisher()
    adapter = _InteractionAdapter()
    runtime = _Runtime(adapter, p)
    processor = CommandProcessor(p, publisher, cast(RuntimeManager, runtime), clock=_now)
    cid, _ = await _seed_running(p, worker_id="worker")
    await runtime.start(conversation_id=cid, owner_id="owner")
    from talktoharnesses.application.command_processor import _ProcessorRunning

    processor._state = _ProcessorRunning()
    pump = asyncio.create_task(processor._event_pump(cid))
    await asyncio.sleep(0)
    await runtime.start(conversation_id=cid, owner_id="owner")
    newer = runtime.managed
    adapter._queue.put_nowait(None)

    await asyncio.wait_for(pump, timeout=5)

    assert runtime.managed is newer
    assert (await p.get_worker_snapshot(cid)).active_turn is not None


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
    processor._slot(cid).batcher = batcher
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
