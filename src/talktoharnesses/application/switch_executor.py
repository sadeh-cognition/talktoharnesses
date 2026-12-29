"""Durable harness-switch command executor extracted from CommandProcessor."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID, uuid4

from talktoharnesses.application._helpers import (
    public_failure_message,
    safe_publish,
    settle_command,
)
from talktoharnesses.application.conflict_retry import retry_on_conflict
from talktoharnesses.application.event_dispatcher import (
    mark_command_delivered,
    mark_command_delivery_started,
)
from talktoharnesses.application.faults import FaultCallback, FaultPoint, checkpoint
from talktoharnesses.application.handoff import HandoffMark, handoff_mark, render_handoff
from talktoharnesses.application.observability import get_observability
from talktoharnesses.application.persistence import Persistence, WorkerFence
from talktoharnesses.application.publisher import CommittedEventPublisher
from talktoharnesses.domain.enums import CommandStatus, ErrorCode
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import (
    Command,
    ConversationHarnessBinding,
    SwitchHarnessPayload,
)
from talktoharnesses.domain.transitions import (
    ConversationState,
    commit_switch,
    conversation_busy,
    fail_switch,
)
from talktoharnesses.runtime.manager import RuntimeManager

logger = logging.getLogger(__name__)

# Retries of commit_harness_switch when the outgoing runtime commits an
# indifferent event (such as a silence warning) while the candidate is seeded.
SWITCH_COMMIT_ATTEMPTS = 3

# What committing events moves, which a switch does not decide on: the version
# and event sequence, and the outgoing session's dedupe state, which the
# switch resets anyway.
_SWITCH_INDIFFERENT: Any = {
    "conversation": {"version", "next_event_sequence", "updated_at"},
    "seen_native_ids": True,
    "seen_stream_offsets": True,
    "split_stream": True,
}


def _switch_basis(state: ConversationState) -> dict[str, Any]:
    """What a switch decided on in ``state``."""
    return state.model_dump(exclude=_SWITCH_INDIFFERENT)


class _SwitchHost(Protocol):
    @property
    def is_running(self) -> bool: ...

    @property
    def is_draining(self) -> bool: ...

    def worker_fence(self, conversation_id: UUID) -> WorkerFence | None: ...

    def spawn_lease_keepalive(self, command: Command) -> asyncio.Task[None] | None: ...

    async def cancel_lease_keepalive(self, lease_task: asyncio.Task[None] | None) -> None: ...

    async def renew_command_lease(self, command: Command) -> None: ...

    async def quiesce_pump(self, conversation_id: UUID) -> None: ...

    def ensure_pump(self, conversation_id: UUID) -> None: ...

    async def adopt_candidate(self, conversation_id: UUID, binding_id: UUID) -> None: ...


class SwitchCommandExecutor:
    """Executes durable harness-switch commands: candidate first, commit under OCC, promote."""

    def __init__(
        self,
        host: _SwitchHost,
        *,
        persistence: Persistence,
        publisher: CommittedEventPublisher,
        runtime_manager: RuntimeManager,
        clock: Callable[[], datetime],
        fault_callback: FaultCallback,
    ) -> None:
        self._host = host
        self._persistence = persistence
        self._publisher = publisher
        self._runtime = runtime_manager
        self._clock = clock
        self._fault_callback = fault_callback

    async def execute(self, command: Command) -> None:
        """Durable harness switch: candidate first, current binding until commit."""
        assert isinstance(command.payload, SwitchHarnessPayload)
        conversation_id = command.conversation_id
        prepared = await self._persistence.prepare_harness_switch(conversation_id)
        state = prepared.state
        commands = dict(state.commands)
        commands[command.id] = command
        state = state.model_copy(update={"commands": commands})
        if state.binding is None:
            raise DomainError(ErrorCode.INVALID_STATE, "conversation has no binding")
        seeded_handoff = handoff_mark(prepared.handoff)
        if conversation_busy(state):
            logger.info(
                "deferring switch until conversation is idle conversation=%s command=%s",
                conversation_id,
                command.id,
            )
            await self._release_to_accepted(command, state)
            return

        switch_payload = command.payload
        configuration = switch_payload.configuration
        harness_instance_id = switch_payload.harness_instance_id
        binding_id = uuid4()
        quiesced = False
        lease_task: asyncio.Task[None] | None = None

        try:
            lease_task = self._host.spawn_lease_keepalive(command)

            now = self._clock()
            state, started_cmd = mark_command_delivery_started(state, command.id, now=now)
            await self._persistence.update_command(
                started_cmd,
                lease=self._host.worker_fence(conversation_id),
            )
            await checkpoint(self._fault_callback, FaultPoint.AFTER_DELIVERY_STARTED)
            command = started_cmd
            if self._host.is_draining:
                return

            candidate = await self._runtime.start_candidate(
                conversation_id=conversation_id,
                owner_id=state.conversation.owner_id,
                binding_id=binding_id,
                configuration=configuration,
                lease=self._host.worker_fence(conversation_id),
            )
            seed_usage = await self._runtime.seed_candidate(
                candidate, render_handoff(prepared.handoff)
            )
            await checkpoint(self._fault_callback, FaultPoint.AFTER_NATIVE_ACK)

            if self._host.is_draining:
                await self._runtime.close_candidate(binding_id)
                return

            now = self._clock()
            # Update the durable command row only — keep prepared aggregate
            # version so commit_harness_switch still observes OCC conflicts.
            state, delivered_cmd = mark_command_delivered(state, command.id, now=now)
            await self._persistence.update_command(
                delivered_cmd,
                lease=self._host.worker_fence(conversation_id),
            )
            await checkpoint(self._fault_callback, FaultPoint.AFTER_DELIVERED)
            command = delivered_cmd
            get_observability().record_command(
                kind=command.kind,
                outcome=CommandStatus.DELIVERED.value,
            )

            await self._host.quiesce_pump(conversation_id)
            quiesced = True

            if lease_task is not None:
                await self._host.cancel_lease_keepalive(lease_task)
                lease_task = None
                await self._host.renew_command_lease(command)

            attempts = 0
            while True:
                attempts += 1
                now = self._clock()
                result = commit_switch(
                    state,
                    new_binding=ConversationHarnessBinding(
                        id=binding_id,
                        conversation_id=conversation_id,
                        kind=configuration.kind,
                        configuration=configuration,
                        harness_instance_id=harness_instance_id,
                        native_session_id=candidate.session.native_session_id,
                        session_model=candidate.session.session_model,
                        session_usage=seed_usage,
                        launch_snapshot=candidate.launch,
                        created_at=now,
                    ),
                    now=now,
                )
                settled = settle_command(command, now=now)
                commands = dict(result.state.commands)
                commands[settled.id] = settled
                try:
                    committed = await self._persistence.commit_harness_switch(
                        conversation_id,
                        state.conversation.version,
                        result.state.model_copy(
                            update={
                                "commands": commands,
                                # The new native session starts with an empty dedupe set.
                                "seen_native_ids": frozenset(),
                                "seen_stream_offsets": frozenset(),
                            }
                        ),
                        result.events,
                        command=settled,
                        process=candidate.process_record,
                        launch_history_entry=candidate.launch,
                        lease=self._host.worker_fence(conversation_id),
                    )
                    break
                except DomainError as exc:
                    if (
                        exc.code is not ErrorCode.OPTIMISTIC_CONFLICT
                        or attempts == SWITCH_COMMIT_ATTEMPTS
                    ):
                        raise
                    state = await self._reprepare(state, seeded_handoff, command, exc)
        except asyncio.CancelledError:
            # Closing the candidate is non-negotiable even during shutdown.
            await asyncio.shield(self._runtime.close_candidate(binding_id))
            if quiesced and self._host.is_running:
                self._host.ensure_pump(conversation_id)
            raise
        except Exception as exc:
            await self._host.cancel_lease_keepalive(lease_task)
            lease_task = None
            await self._runtime.close_candidate(binding_id)
            if isinstance(exc, DomainError) and exc.code is ErrorCode.STALE_OWNER:
                raise
            if quiesced:
                self._host.ensure_pump(conversation_id)
            await self._fail(command, exc)
            return
        finally:
            await self._host.cancel_lease_keepalive(lease_task)

        await safe_publish(
            self._publisher,
            committed,
            state=result.state,
            fault_callback=self._fault_callback,
        )
        previous = self._runtime.get_runtime(conversation_id)
        await self._host.adopt_candidate(conversation_id, binding_id)
        if previous is not None:
            try:
                await self._runtime.close_replaced_runtime(previous)
            except Exception:
                logger.exception(
                    "failed to close replaced runtime conversation=%s",
                    conversation_id,
                )

    async def _release_to_accepted(self, command: Command, state: ConversationState) -> None:
        """Return a claimed command to the accepted pool without executing it."""
        released = command.release_to_accepted()
        commands = dict(state.commands)
        commands[released.id] = released
        await self._persistence.commit_turn_batch(
            command.conversation_id,
            state.conversation.version,
            state.model_copy(update={"commands": commands}),
            (),
            (released,),
            lease=self._host.worker_fence(command.conversation_id),
        )

    async def _reprepare(
        self,
        prepared: ConversationState,
        seeded_handoff: HandoffMark,
        command: Command,
        conflict: DomainError,
    ) -> ConversationState:
        """The switch's state at the conversation's current version, or ``conflict``.

        The outgoing runtime can commit while the candidate is seeded (a
        silence warning, say), which moves the version but not what the
        switch decided on. The switch goes on only if nothing else changed and
        the retained handoff it seeded is still the conversation's.
        """
        fresh = await self._persistence.get_worker_snapshot(command.conversation_id)
        commands = dict(fresh.commands)
        commands[command.id] = command
        fresh = fresh.model_copy(update={"commands": commands})
        if _switch_basis(fresh) != _switch_basis(prepared):
            raise conflict
        handoff = await self._persistence.read_retained_handoff_mark(command.conversation_id)
        if handoff != seeded_handoff:
            raise conflict
        return fresh

    async def _fail(self, command: Command, exc: BaseException) -> None:
        """Settle the switch command and publish only harness_switch_failed."""
        err = exc.code if isinstance(exc, DomainError) else ErrorCode.INVALID_STATE
        logger.warning("harness switch failed code=%s", err.value, exc_info=exc)
        code = err.value
        message = public_failure_message(exc, ErrorCode.INVALID_STATE)
        get_observability().record_command(kind=command.kind, outcome="failed")

        async def _settle() -> tuple[Sequence[ConversationEvent], ConversationState]:
            # The outgoing runtime keeps committing until the pump is quiesced
            # (a silence warning, say), so the failure reruns from a fresh
            # snapshot. Left unsettled, the switch stays in flight and refuses
            # every turn and switch until the worker restarts.
            state = await self._persistence.get_worker_snapshot(command.conversation_id)
            now = self._clock()
            result = fail_switch(state, now=now, message=message, error_code=code)
            settled = settle_command(
                state.commands.get(command.id, command),
                now=now,
            )
            commands = dict(result.state.commands)
            commands[settled.id] = settled
            committed = await self._persistence.commit_harness_switch_failure(
                command.conversation_id,
                state.conversation.version,
                result.state.model_copy(update={"commands": commands}),
                result.events,
                command=settled,
                lease=self._host.worker_fence(command.conversation_id),
            )
            return committed, result.state

        committed, failed_state = await retry_on_conflict(_settle)
        await safe_publish(
            self._publisher,
            committed,
            state=failed_state,
            fault_callback=self._fault_callback,
        )
