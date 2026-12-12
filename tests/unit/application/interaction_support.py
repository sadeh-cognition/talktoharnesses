"""Shared interaction adapter, runtime, publisher, and running-turn seed."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.domain import (
    ApprovalDecision,
    CommandApprovalAction,
    CommandStatus,
    HarnessConfiguration,
    HarnessKind,
    InteractionKind,
    new_conversation_state,
    start_turn,
    submit_turn,
)
from talktoharnesses.domain.events import (
    ConversationEvent,
    InteractionRequestedPayload,
    TurnCompletedPayload,
)
from talktoharnesses.domain.models import (
    ApprovalRequestPayload,
    ConversationHarnessBinding,
    InteractionAnswer,
)
from talktoharnesses.providers.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
)


def _now() -> datetime:
    return datetime(2026, 8, 8, 14, 0, 0, tzinfo=UTC)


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
        self.managed = SimpleNamespace(
            adapter=self.adapter, session=session, model_call_reads=set()
        )
        return session

    async def resume(self, **kwargs: Any) -> HarnessSession:
        return await self.start(**kwargs)

    async def close(self, conversation_id: UUID, *, reason: str) -> None:
        state = await self.persistence.get_worker_snapshot(conversation_id)
        if state.queued_turn is not None and state.queued_turn.command_id in state.commands:
            self.queued_status_at_close = state.commands[state.queued_turn.command_id].status
        self.managed = None

    async def close_replaced_runtime(self, managed: Any, *, reason: str) -> None:
        if self.managed is managed:
            self.managed = None


async def _seed_running(p: MemoryPersistence, *, worker_id: str = "w1") -> tuple[UUID, UUID]:
    """A conversation whose turn runs under ``worker_id``, which owns it: a
    command's claim never takes over a conversation with a delivery in flight."""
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
    from talktoharnesses.application.persistence import ConversationLease

    p.ownership[state.conversation.id] = ConversationLease(
        worker_id, 1, datetime.now(UTC) + timedelta(hours=1)
    )
    return state.conversation.id, running.state.active_turn.id
