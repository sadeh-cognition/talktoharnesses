"""Common doubles and state builders for command processor tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.domain import (
    CommandStatus,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessKind,
    append_events,
    new_conversation_state,
)
from talktoharnesses.domain.events import (
    HarnessEvent,
    ProviderWarningPayload,
    TurnCompletedPayload,
)
from talktoharnesses.domain.models import (
    Command,
    ConversationHarnessBinding,
    SplitStreamCursor,
)
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.providers.adapter import HarnessSession, SteerRequest, TurnRequest


class Adapter:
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


class Runtime:
    def __init__(self, persistence: MemoryPersistence, adapter: Adapter) -> None:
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


class HangingRuntime:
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


def bound_state(*, steer: bool = False):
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


def claimed_command(command: Command, now: datetime, *, attempts: int = 1) -> Command:
    return command.model_copy(
        update={
            "status": CommandStatus.CLAIMED,
            "worker_id": "worker-1",
            "attempts": attempts,
            "lease_expires_at": now + timedelta(seconds=30),
        }
    )
