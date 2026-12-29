"""Runtime test doubles: a scripted harness adapter and seeded conversation state.

A regular module rather than the conftest, so every test imports the same
``FakeAdapter`` class the ``fake_adapter_factory`` fixture resets.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.domain import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessKind,
    InteractionAnswer,
    InteractionKind,
    new_conversation_state,
)
from talktoharnesses.domain.events import (
    AssistantMessageCompletedPayload,
    HarnessEvent,
    InteractionRequestedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnStartedPayload,
)
from talktoharnesses.domain.models import ApprovalRequestPayload, ConversationHarnessBinding
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.providers import (
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)

SeedReply = Literal["completed", "failed", "foreign_turn", "interaction", "silent", "hang"]


def make_state(
    *,
    now: datetime,
    workdir: Path,
    owner_id: str = "owner-1",
) -> ConversationState:
    conversation_id = uuid4()
    config = HarnessConfiguration(
        kind=HarnessKind.OPENCODE,
        working_directory=str(workdir),
        workspace_roots=(str(workdir),),
        model="m",
        mode="default",
    )
    binding = ConversationHarnessBinding(
        conversation_id=conversation_id,
        kind=HarnessKind.OPENCODE,
        configuration=config,
        native_session_id=None,
        created_at=now,
    )
    return new_conversation_state(
        owner_id=owner_id,
        now=now,
        binding=binding,
        conversation_id=conversation_id,
    )


class FakeAdapter:
    """Recording adapter; each factory call yields a distinct instance.

    SDK-managed shape: the manager no longer spawns processes locally, so the
    fake owns no subprocess (remote splits own spawn in production).
    """

    kind = HarnessKind.OPENCODE
    sdk_managed = True
    instances: list[FakeAdapter] = []

    def __init__(
        self,
        *,
        hang_start: bool = False,
        hang_interrupt: bool = False,
        hang_close: bool = False,
        start_delay: float = 0.0,
        seed_reply: SeedReply = "completed",
    ) -> None:
        self.hang_start = hang_start
        self.hang_interrupt = hang_interrupt
        self.hang_close = hang_close
        self.start_delay = start_delay
        self.seed_reply = seed_reply
        self.closed = False
        self.interrupt_calls = 0
        self.submissions: list[TurnRequest] = []
        self.resume_requests: list[ResumeSessionRequest] = []
        self.instance_id = uuid4()
        FakeAdapter.instances.append(self)

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        return HarnessCapabilities(kind=self.kind, version="test-1")

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        if self.hang_start:
            await asyncio.sleep(3600)
        if self.start_delay:
            await asyncio.sleep(self.start_delay)
        return HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=self.kind,
            native_session_id=f"native-{self.instance_id.hex[:8]}",
            model=request.configuration.model,
            mode=request.configuration.mode,
            session_model="session-model",
        )

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        self.resume_requests.append(request)
        if self.hang_start:
            await asyncio.sleep(3600)
        return HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=self.kind,
            native_session_id=request.native_session_id,
            session_model=request.session_model,
        )

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        self.submissions.append(request)

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        return False

    async def interrupt(self, session: HarnessSession) -> None:
        self.interrupt_calls += 1
        if self.hang_interrupt:
            await asyncio.sleep(3600)

    async def answer_interaction(
        self,
        session: HarnessSession,
        answer: InteractionAnswer,
    ) -> None:
        return None

    def events(self, session: HarnessSession) -> AsyncIterator[HarnessEvent]:
        async def _gen() -> AsyncIterator[HarnessEvent]:
            if not self.submissions:
                yield TurnStartedPayload(turn_id=uuid4())
                return
            for event in self._seed_events(self.submissions[-1].turn_id):
                yield event
            if self.seed_reply == "hang":
                await asyncio.sleep(3600)

        return _gen()

    def _seed_events(self, turn_id: UUID) -> tuple[HarnessEvent, ...]:
        """Reply script for one seeded turn; "silent" ends without a terminal."""
        if self.seed_reply == "completed":
            return (
                # Content must be drained and discarded, never materialized.
                AssistantMessageCompletedPayload(turn_id=turn_id, message_id=uuid4(), text="ack"),
                TurnCompletedPayload(turn_id=turn_id, terminal_reason="end_turn"),
            )
        if self.seed_reply == "failed":
            return (
                TurnFailedPayload(turn_id=turn_id, error_code="provider_error", message="boom"),
            )
        if self.seed_reply == "foreign_turn":
            return (TurnCompletedPayload(turn_id=uuid4(), terminal_reason="end_turn"),)
        if self.seed_reply == "interaction":
            return (
                InteractionRequestedPayload(
                    turn_id=turn_id,
                    interaction_id=uuid4(),
                    kind=InteractionKind.APPROVAL,
                    request=ApprovalRequestPayload(tool_name="bash"),
                ),
            )
        return ()

    async def close(self, session: HarnessSession) -> None:
        if self.hang_close:
            await asyncio.sleep(3600)
        self.closed = True


class FollowingAdapter(FakeAdapter):
    """Reply to seeding once, then record and hold the live subscription."""

    def __init__(self, kind: HarnessKind, *, seed_reply: SeedReply = "completed") -> None:
        super().__init__(seed_reply=seed_reply)
        self.kind = kind
        self.subscribed = asyncio.Event()
        self.sessions: list[HarnessSession] = []
        self.on_follow: Callable[[HarnessSession], None] = lambda session: None

    async def events(self, session: HarnessSession) -> AsyncIterator[HarnessEvent]:
        self.sessions.append(session)
        if len(self.sessions) == 1 and self.submissions:
            async for event in super().events(session):
                yield event
            return
        self.on_follow(session)
        self.subscribed.set()
        await asyncio.Future[None]()


class ResumingSdkAdapter(FakeAdapter):
    """SDK-managed adapter that advertises resume support."""

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        return HarnessCapabilities(kind=self.kind, version="test-1", supports_resume=True)


def conversation_id_of(persistence: MemoryPersistence) -> UUID:
    return next(iter(persistence.states))
