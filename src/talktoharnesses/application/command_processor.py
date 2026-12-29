"""Provider-neutral durable command worker (explicit start/stop)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple
from uuid import UUID

from talktoharnesses.application._helpers import (
    public_failure_message,
    safe_publish,
    settle_command,
)
from talktoharnesses.application.conflict_retry import retry_on_conflict
from talktoharnesses.application.delta_batcher import DeltaBatcher
from talktoharnesses.application.event_dispatcher import (
    NO_ORIGIN,
    EventOrigin,
    dispatch_harness_event,
    mark_command_delivered,
    mark_command_delivery_started,
)
from talktoharnesses.application.faults import FaultCallback, FaultPoint, checkpoint
from talktoharnesses.application.interaction_broker import InteractionBroker
from talktoharnesses.application.model_calls import read_turn_model_calls
from talktoharnesses.application.observability import get_observability
from talktoharnesses.application.persistence import (
    TERMINAL_COMMAND_STATUSES,
    Persistence,
    WorkerFence,
)
from talktoharnesses.application.publisher import CommittedEventPublisher
from talktoharnesses.application.switch_executor import (
    SWITCH_COMMIT_ATTEMPTS as SWITCH_COMMIT_ATTEMPTS,
)
from talktoharnesses.application.switch_executor import (
    SwitchCommandExecutor,
)
from talktoharnesses.application.turn_endings import (
    TurnEnding,
    active_turn_outcome_unknown,
    answer_delivery_failed,
    answer_holds_active_turn,
    answer_outcome_unknown,
    delivery_outcome_unknown,
    refused_delivery,
    release_queued_submit,
)
from talktoharnesses.domain.enums import CommandKind, CommandStatus, ErrorCode
from talktoharnesses.domain.errors import (
    DomainError,
    delivery_refused,
    not_attempted,
    public_message,
    session_lost,
)
from talktoharnesses.domain.events import (
    ConversationEvent,
    HarnessEvent,
    InteractionRequestedPayload,
)
from talktoharnesses.domain.models import (
    AnswerInteractionPayload,
    Command,
    InteractionAnswer,
    PendingInteraction,
    SteerPayload,
    SubmitTurnPayload,
)
from talktoharnesses.domain.transitions import (
    ConversationState,
    apply_steer,
    fail_turn,
    start_turn,
)
from talktoharnesses.providers.adapter import (
    HarnessAdapter,
    HarnessInteractionRequest,
    HarnessSession,
    SplitStreamAdapter,
    SteerRequest,
    TurnRequest,
)
from talktoharnesses.runtime.manager import ManagedRuntime, RuntimeManager

logger = logging.getLogger(__name__)


class _Abandonment(NamedTuple):
    """Giving up on the active turn: its runtime is closed with
    ``close_reason``, then ``ending`` commits."""

    ending: TurnEnding
    close_reason: str


class _TurnUnobservable(Exception):
    """Ends the event pump from inside, and with it the active turn.

    The pump's own exit carries out ``abandonment`` once, as it does for a
    stream that ended (``CommandProcessor._event_pump``).
    """

    def __init__(self, abandonment: _Abandonment) -> None:
        super().__init__(abandonment.close_reason)
        self.abandonment = abandonment


# Transport failures and startup timeouts are usually transient (a split
# container restarting, a cold sandbox outliving the probe budget). They get a
# bounded number of lease-expiry retries before the turn fails for the client.
TRANSIENT_STARTUP_ERRORS = frozenset(
    {
        ErrorCode.PROTOCOL_ERROR,
        ErrorCode.RUNTIME_TIMEOUT,
    }
)
MAX_TRANSIENT_STARTUP_ATTEMPTS = 3


REPLACEMENT_START_RETRY_DELAYS = (1.0, 2.0)


_PendingHarnessInput = tuple[HarnessEvent, datetime, EventOrigin]


async def _finish_delivery_cleanup(cleanup: Coroutine[Any, Any, None]) -> None:
    """Keep cleanup owned by the command, including across repeated cancellation."""
    task = asyncio.create_task(cleanup)
    cancellation = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancellation = exc
    # Propagate cleanup failures (especially STALE_OWNER) through the command's
    # handler. The command retains its conversation lock and stays tracked by
    # stop/ownership-loss cleanup until retirement and settlement have finished.
    task.result()
    if cancellation is not None:
        raise cancellation


def _changed_commands(before: ConversationState, after: ConversationState) -> tuple[Command, ...]:
    """The commands a transition from ``before`` to ``after`` wrote.

    Commands stay in the state for the conversation's lifetime, so settling
    them all on each commit costs queries that grow with its history; the
    unchanged ones would only rewrite their rows with what is already there.
    """
    return tuple(
        command for command in after.commands.values() if command != before.commands.get(command.id)
    )


def _event_origin(managed: ManagedRuntime | None, state: ConversationState) -> EventOrigin:
    """Where the adapter's current event came from, relative to committed state."""
    adapter = managed.adapter if managed is not None else None
    if not isinstance(adapter, SplitStreamAdapter):
        return NO_ORIGIN
    seen_native, seen_offsets = adapter.export_seen()
    return EventOrigin(
        tuple(seen_native - state.seen_native_ids),
        tuple(seen_offsets - state.seen_stream_offsets),
        adapter.split_cursor(),
    )


_FenceState = Literal["unfenced", "lost"] | int


@dataclass(slots=True)
class _ConversationSlot:
    """Normalized per-conversation runtime state owned by ``CommandProcessor``."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    fence: _FenceState = "unfenced"
    pump: asyncio.Task[None] | None = None
    batcher: DeltaBatcher | None = None
    command_tasks: dict[UUID, asyncio.Task[None]] = field(default_factory=dict)

    def set_fence(self, fence: int) -> None:
        self.fence = fence

    def lose_fence(self) -> None:
        self.fence = "lost"
        batcher, self.batcher = self.batcher, None
        if batcher is not None:
            batcher.abandon()

    @property
    def fence_lost(self) -> bool:
        return self.fence == "lost"

    def worker_fence(self, conversation_id: UUID, worker_id: str | None) -> WorkerFence | None:
        if self.fence == "lost":
            # Never fall back to an unfenced write once ownership was lost:
            # another worker may own the conversation by now.
            raise DomainError(
                ErrorCode.STALE_OWNER,
                "conversation fence was lost",
                details={"conversation_id": str(conversation_id)},
            )
        if isinstance(self.fence, int) and worker_id is not None:
            return WorkerFence(worker_id=worker_id, fence=self.fence)
        return None


@dataclass(frozen=True, slots=True)
class _ProcessorStopped:
    claims_enabled: bool = True


@dataclass(frozen=True, slots=True)
class _ProcessorRunning:
    claims_enabled: bool = True


@dataclass(frozen=True, slots=True)
class _ProcessorDraining:
    pass


_ProcessorState = _ProcessorStopped | _ProcessorRunning | _ProcessorDraining


class CommandProcessor:
    """Claim loop + per-conversation delivery and event pump.

    Owner must call :meth:`start` / :meth:`stop` explicitly. Never started from
    Django ``AppConfig.ready()``.
    """

    def __init__(
        self,
        persistence: Persistence,
        publisher: CommittedEventPublisher,
        runtime_manager: RuntimeManager,
        *,
        claim_limit: int = 8,
        lease_seconds: float = 30.0,
        poll_interval: float = 0.05,
        idle_poll_interval: float = 0.25,
        clock: Callable[[], datetime] | None = None,
        interaction_broker: InteractionBroker | None = None,
        fault_callback: FaultCallback = None,
    ) -> None:
        self._persistence = persistence
        self._publisher = publisher
        self._runtime = runtime_manager
        self._claim_limit = claim_limit
        self._lease_seconds = lease_seconds
        self._poll_interval = poll_interval
        # Empty claims double the wait up to this. Commands accepted in this
        # process wake the loop at once; only another worker's commands, or an
        # expired lease, wait for a poll.
        self._idle_poll_interval = max(poll_interval, idle_poll_interval)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._broker = interaction_broker
        self._fault_callback = fault_callback

        self._worker_id: str | None = None
        self._state: _ProcessorState = _ProcessorStopped(claims_enabled=True)
        self._slots: dict[UUID, _ConversationSlot] = {}
        self._claim_task: asyncio.Task[None] | None = None
        # Set when a command was accepted in this process (see ``wake``).
        self._claim_wake = asyncio.Event()
        # Reads of ended turns' model calls (``_read_model_calls``), so stop()
        # can cancel them. Each is also on its runtime's ``model_call_reads``,
        # which closing that runtime waits for; a runtime can close while the
        # processor runs, and the processor can stop with runtimes still open.
        self._model_call_reads: set[asyncio.Task[None]] = set()
        self._switch_executor = SwitchCommandExecutor(
            self,
            persistence=persistence,
            publisher=publisher,
            runtime_manager=runtime_manager,
            clock=self._clock,
            fault_callback=fault_callback,
        )

    @property
    def is_running(self) -> bool:
        return not isinstance(self._state, _ProcessorStopped)

    @property
    def is_draining(self) -> bool:
        return isinstance(self._state, _ProcessorDraining)

    @property
    def _claims_enabled(self) -> bool:
        return not isinstance(self._state, _ProcessorDraining) and self._state.claims_enabled

    @property
    def active_pumps(self) -> dict[UUID, asyncio.Task[None]]:
        return {cid: slot.pump for cid, slot in self._slots.items() if slot.pump is not None}

    @property
    def active_batchers(self) -> dict[UUID, DeltaBatcher]:
        return {cid: slot.batcher for cid, slot in self._slots.items() if slot.batcher is not None}

    @property
    def active_command_tasks(self) -> dict[UUID, asyncio.Task[None]]:
        return {
            command_id: task
            for slot in self._slots.values()
            for command_id, task in slot.command_tasks.items()
        }

    def _slot(self, conversation_id: UUID) -> _ConversationSlot:
        slot = self._slots.get(conversation_id)
        if slot is None:
            slot = _ConversationSlot()
            self._slots[conversation_id] = slot
        return slot

    async def start(self, worker_id: str) -> None:
        if not isinstance(self._state, _ProcessorStopped):
            return
        claims_enabled = self._state.claims_enabled
        self.initialize_worker(worker_id)
        self._state = _ProcessorRunning(claims_enabled=claims_enabled)
        self._claim_task = asyncio.create_task(self._claim_loop(), name=f"claim-{worker_id}")

    def initialize_worker(self, worker_id: str) -> None:
        """Install ownership before recovery can create event pumps."""
        if self.is_running and self._worker_id != worker_id:
            raise DomainError(ErrorCode.INVALID_STATE, "command worker already started")
        self._worker_id = worker_id

    def wake(self) -> None:
        """Have the claim loop look for commands now, not at its next poll.

        For whoever commits a command in this worker's process. The poll stays
        what finds the commands other processes accept.
        """
        self._claim_wake.set()

    @property
    def claim_loop_healthy(self) -> bool:
        task = self._claim_task
        return self.is_running and task is not None and not task.done()

    async def stop(self) -> None:
        if isinstance(self._state, _ProcessorRunning):
            self._state = _ProcessorDraining()
        elif isinstance(self._state, _ProcessorStopped):
            self._state = _ProcessorStopped(claims_enabled=False)
        try:
            if self._claim_task is not None:
                self._claim_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._claim_task
                self._claim_task = None
            cmd_tasks = [
                task for slot in self._slots.values() for task in list(slot.command_tasks.values())
            ]
            for task in cmd_tasks:
                task.cancel()
            if cmd_tasks:
                await asyncio.gather(*cmd_tasks, return_exceptions=True)
            pumps = [slot.pump for slot in self._slots.values() if slot.pump is not None]
            for task in pumps:
                task.cancel()
            if pumps:
                await asyncio.gather(*pumps, return_exceptions=True)
            batchers = [slot.batcher for slot in self._slots.values() if slot.batcher is not None]
            for slot in self._slots.values():
                slot.command_tasks.clear()
                slot.pump = None
                slot.batcher = None
            for batcher in batchers:
                with contextlib.suppress(Exception):
                    await batcher.close()
            reads = list(self._model_call_reads)
            for task in reads:
                task.cancel()
            if reads:
                await asyncio.gather(*reads, return_exceptions=True)
        finally:
            self._state = _ProcessorStopped(claims_enabled=False)

    def set_claims_enabled(self, enabled: bool) -> None:
        match self._state:
            case _ProcessorStopped():
                self._state = _ProcessorStopped(claims_enabled=enabled)
            case _ProcessorRunning():
                self._state = _ProcessorRunning(claims_enabled=enabled)
            case _ProcessorDraining():
                pass

    def begin_shutdown(self) -> None:
        match self._state:
            case _ProcessorRunning():
                self._state = _ProcessorDraining()
            case _ProcessorStopped():
                self._state = _ProcessorStopped(claims_enabled=False)
            case _ProcessorDraining():
                pass

    def set_fence(self, conversation_id: UUID, fence: int) -> None:
        self._slot(conversation_id).set_fence(fence)

    def _lose_fence(self, conversation_id: UUID) -> None:
        """From here on nothing is written for the conversation.

        Its pending delta batch is dropped at once, unwritten: whoever
        reattaches replays those frames from the committed cursor. The drop
        never waits, so this is safe to call from the batch's own flush and
        from the pump itself.
        """
        self._slot(conversation_id).lose_fence()

    async def adopt_candidate(self, conversation_id: UUID, binding_id: UUID) -> None:
        """Install the committed runtime and follow its events immediately.

        A split starts its detach grace when a subscriber leaves, as after a
        seeding turn. Follow even candidates that needed no seeding.
        """
        await self._runtime.promote_candidate(conversation_id, binding_id)
        self.ensure_pump(conversation_id)

    def ensure_pump(self, conversation_id: UUID) -> None:
        if self.is_draining:
            return
        slot = self._slot(conversation_id)
        if slot.pump is not None and not slot.pump.done():
            return
        slot.pump = asyncio.create_task(
            self._event_pump(conversation_id),
            name=f"event-pump-{conversation_id}",
        )

    def worker_fence(self, conversation_id: UUID) -> WorkerFence | None:
        slot = self._slots.get(conversation_id)
        if slot is None:
            return None
        return slot.worker_fence(conversation_id, self._worker_id)

    def _lock_for(self, conversation_id: UUID) -> asyncio.Lock:
        return self._slot(conversation_id).lock

    async def _claim_loop(self) -> None:
        assert self._worker_id is not None
        wait = self._poll_interval
        while self.is_running:
            claimed_any = False
            try:
                if self._claims_enabled:
                    claimed = await self._persistence.claim_commands(
                        self._worker_id,
                        self._claim_limit,
                        lease_duration=self._lease_seconds,
                    )
                    claimed_any = bool(claimed)
                    for claimed_command in claimed:
                        command = claimed_command.command
                        slot = self._slot(command.conversation_id)
                        existing = slot.command_tasks.get(command.id)
                        if existing is not None and not existing.done():
                            # The claim query re-claims expired-lease commands;
                            # when the lease lapsed under our own still-running
                            # delivery (e.g. a slow sandbox cold start), a
                            # second task would redeliver the same command.
                            logger.warning(
                                "re-claimed own in-flight command %s; skipping duplicate task",
                                command.id,
                            )
                            continue
                        slot.set_fence(claimed_command.fence)
                        await checkpoint(self._fault_callback, FaultPoint.AFTER_CLAIM_COMMIT)
                        task = asyncio.create_task(
                            self._handle_command(command),
                            name=f"cmd-{command.id}",
                        )
                        slot.command_tasks[command.id] = task
                        task.add_done_callback(
                            lambda done, cid=command.conversation_id, command_id=command.id: (
                                self._forget_command_task(cid, command_id)
                                if self._slot(cid).command_tasks.get(command_id) is done
                                else None
                            )
                        )
            except Exception:
                logger.exception("command claim failed")
            wait = self._poll_interval if claimed_any else min(wait * 2, self._idle_poll_interval)
            # Cleared only after the wait: a wake that arrives while a claim
            # is running makes the next claim follow at once.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._claim_wake.wait(), timeout=wait)
            if self._claim_wake.is_set():
                # Work was announced: poll briskly again.
                wait = self._poll_interval
            self._claim_wake.clear()

    async def _handle_command(self, command: Command) -> None:
        async with self._lock_for(command.conversation_id):
            try:
                await self._execute_command(command)
            except DomainError as exc:
                if exc.code is ErrorCode.STALE_OWNER:
                    await self.let_go(command.conversation_id, reason="stale_owner")
                    return
                logger.exception(
                    "command execution failed conversation=%s command=%s",
                    command.conversation_id,
                    command.id,
                )
            except Exception:
                logger.exception(
                    "command execution failed conversation=%s command=%s",
                    command.conversation_id,
                    command.id,
                )

    def _forget_command_task(self, conversation_id: UUID, command_id: UUID) -> None:
        slot = self._slots.get(conversation_id)
        if slot is not None:
            slot.command_tasks.pop(command_id, None)

    async def let_go(self, conversation_id: UUID, *, reason: str) -> None:
        """Stop working on a conversation this worker no longer owns, fence
        first. Whoever owns it now reattaches to a turn in flight, so its
        runtime is let go of, not closed."""
        self._lose_fence(conversation_id)
        with contextlib.suppress(Exception):
            await self.quiesce_pump(conversation_id)
        await self.cancel_conversation_commands(conversation_id)
        with contextlib.suppress(Exception):
            await self._runtime.split_sessions.let_go(conversation_id, reason=reason)

    async def let_go_of_all(self) -> None:
        """Stop working on every conversation: the worker lost its lease. Every
        fence goes before anything else stops; the caller lets go of the runtimes."""
        conversations = [
            cid
            for cid, slot in list(self._slots.items())
            if isinstance(slot.fence, int)
            or slot.pump is not None
            or slot.batcher is not None
            or slot.command_tasks
        ]
        for conversation_id in conversations:
            self._lose_fence(conversation_id)
        for conversation_id in conversations:
            with contextlib.suppress(Exception):
                await self.quiesce_pump(conversation_id)
            await self.cancel_conversation_commands(conversation_id)

    async def cancel_conversation_commands(self, conversation_id: UUID) -> None:
        """Stop every other in-flight delivery for a conversation we no longer own.

        A sibling task could otherwise observe a shutdown error from the closed
        runtime and settle its command after the fence is gone.
        """
        slot = self._slots.get(conversation_id)
        if slot is None:
            return
        current = asyncio.current_task()
        doomed = [
            task
            for task in list(slot.command_tasks.values())
            if task is not current and not task.done()
        ]
        for task in doomed:
            task.cancel()
        if doomed:
            await asyncio.gather(*doomed, return_exceptions=True)

    async def _execute_command(self, command: Command) -> None:
        if self.is_draining:
            return
        state = await self._persistence.get_worker_snapshot(command.conversation_id)
        now = self._clock()

        # Guard against duplicate delivery: the durable row (overlaid onto the
        # snapshot) may show another delivery of this command already made it
        # to, or past, the adapter call. Re-submitting risks a duplicate
        # native turn, which under ACP cancels the in-flight one.
        durable = state.commands.get(command.id)
        if durable is not None:
            if durable.status in TERMINAL_COMMAND_STATUSES:
                logger.info(
                    "skipping already-resolved command %s (status=%s)",
                    command.id,
                    durable.status.value,
                )
                return
            if durable.status is CommandStatus.DELIVERED:
                logger.warning(
                    "command %s already delivered; not redelivering",
                    command.id,
                )
                self.ensure_pump(command.conversation_id)
                return
            if durable.delivery_started_at is not None:
                # A previous delivery reached the adapter call and its outcome
                # is unknown; fence the command rather than guess.
                logger.warning(
                    "command %s has an ambiguous prior delivery; marking outcome unknown",
                    command.id,
                )
                unknown = durable.mark_outcome_unknown()
                await self._persistence.update_command(
                    unknown,
                    lease=self.worker_fence(command.conversation_id),
                )
                get_observability().record_command(
                    kind=command.kind,
                    outcome=CommandStatus.OUTCOME_UNKNOWN.value,
                )
                self.ensure_pump(command.conversation_id)
                return

        # The aggregate command projection predates this worker's durable claim.
        # Carry the claimed row forward so later projection writes retain its
        # owner, lease, and attempt metadata. The overlaid row copy, when
        # present, is at least as fresh as the claim-time copy.
        if command.id not in state.commands:
            commands = dict(state.commands)
            commands[command.id] = command
            state = state.model_copy(update={"commands": commands})

        # Switching replaces the binding, so it must never resume the old one first.
        if command.kind == CommandKind.SWITCH_HARNESS:
            await self._switch_executor.execute(command)
            return

        managed = await self._runtime.ensure_binding_current(command.conversation_id, state)
        if managed is None:
            if self._letting_go(command.conversation_id):
                return
            try:
                managed = await self._start_runtime(command, state)
            except Exception as exc:
                if isinstance(exc, DomainError) and exc.code is ErrorCode.STALE_OWNER:
                    raise
                if self._letting_go(command.conversation_id):
                    return
                if not_attempted(exc) or (
                    isinstance(exc, DomainError)
                    and exc.code in TRANSIENT_STARTUP_ERRORS
                    and command.attempts < MAX_TRANSIENT_STARTUP_ATTEMPTS
                ):
                    raise
                await self._settle_startup_failure(command, exc)
                return
            if self._letting_go(command.conversation_id):
                return
            if managed is None:
                raise DomainError(ErrorCode.INVALID_STATE, "failed to obtain runtime")
            state = await self._persistence.get_worker_snapshot(command.conversation_id)
            if command.id not in state.commands:
                commands = dict(state.commands)
                commands[command.id] = command
                state = state.model_copy(update={"commands": commands})

        # Queued next-turn SUBMIT must wait until the active turn finishes.
        if (
            command.kind == CommandKind.SUBMIT_TURN
            and state.active_turn is not None
            and state.active_turn.command_id != command.id
        ):
            logger.info(
                "deferring submit until active turn finishes conversation=%s command=%s",
                command.conversation_id,
                command.id,
            )
            await self._persistence.commit_turn_batch(
                command.conversation_id,
                state.conversation.version,
                state,
                (),
                (command,),
                lease_duration=self._lease_seconds if self._worker_id is not None else None,
                lease=self.worker_fence(command.conversation_id),
            )
            return

        queued_prompt: str | None = None
        if (
            command.kind == CommandKind.SUBMIT_TURN
            and state.active_turn is None
            and state.queued_turn is not None
        ):
            queued_prompt = state.queued_user_text
            result = start_turn(state, now=now)
            committed = await self._persistence.commit_turn_batch(
                command.conversation_id,
                state.conversation.version,
                result.state,
                result.events,
                _changed_commands(state, result.state),
                lease=self.worker_fence(command.conversation_id),
            )
            await self._safe_publish(committed, state=result.state)
            state = result.state

        now = self._clock()
        state, started_cmd = mark_command_delivery_started(state, command.id, now=now)
        started_cmd = await self._persistence.update_command(
            started_cmd,
            lease_duration=self._lease_seconds if self._worker_id is not None else None,
            lease=self.worker_fence(command.conversation_id),
        )
        await checkpoint(self._fault_callback, FaultPoint.AFTER_DELIVERY_STARTED)
        if self.is_draining:
            return

        if command.kind == CommandKind.ANSWER_INTERACTION:
            await self._execute_answer_delivery(
                started_cmd, state, managed.adapter, managed.session
            )
            self.ensure_pump(command.conversation_id)
            return

        if command.kind == CommandKind.SUBMIT_TURN:
            assert isinstance(command.payload, SubmitTurnPayload)
            turn_id = (
                state.active_turn.id if state.active_turn is not None else command.target_turn_id
            )
            if turn_id is None:
                raise DomainError(ErrorCode.NO_ACTIVE_TURN, "submit has no target turn")
            request = TurnRequest(
                turn_id=turn_id,
                command_id=command.id,
                prompt=queued_prompt if queued_prompt is not None else command.payload.prompt,
                model=command.payload.model,
            )
            if not await self._execute_submit_delivery(started_cmd, managed, request):
                return
        elif command.kind == CommandKind.STEER:
            assert isinstance(command.payload, SteerPayload)
            turn_id = (
                state.active_turn.id if state.active_turn is not None else command.target_turn_id
            )
            if turn_id is None:
                raise DomainError(ErrorCode.NO_ACTIVE_TURN, "steer has no target turn")
            ok = await managed.adapter.steer(
                managed.session,
                SteerRequest(
                    turn_id=turn_id,
                    command_id=command.id,
                    prompt=command.payload.prompt,
                ),
            )
            if not ok:
                logger.info("steer unsupported for command %s; queueing prompt", command.id)
                await self._fallback_failed_steer(started_cmd)
                return
        elif command.kind == CommandKind.INTERRUPT:
            slot = self._slots.get(command.conversation_id)
            batcher = slot.batcher if slot is not None else None
            if batcher is not None:
                await batcher.flush()
            if self._broker is not None:
                await self._broker.cancel_open_for_interrupt(
                    command.conversation_id,
                    lease=self.worker_fence(command.conversation_id),
                )
            logger.info(
                "conversation %s: delivering interrupt command %s to adapter (active turn %s)",
                command.conversation_id,
                command.id,
                state.active_turn.id if state.active_turn is not None else None,
            )
            await managed.adapter.interrupt(managed.session)
            logger.info(
                "conversation %s: interrupt command %s acknowledged by adapter",
                command.conversation_id,
                command.id,
            )
        else:
            logger.warning("command kind %s not executable by worker", command.kind)
            settled = started_cmd.settle(self._clock())
            await self._persistence.update_command(
                settled,
                lease=self.worker_fence(command.conversation_id),
            )
            return

        await checkpoint(self._fault_callback, FaultPoint.AFTER_NATIVE_ACK)

        if self.is_draining:
            return

        now = self._clock()
        delivered_cmd = started_cmd.mark_delivered(now)
        await self._persistence.update_command(
            delivered_cmd,
            lease=self.worker_fence(command.conversation_id),
        )
        await checkpoint(self._fault_callback, FaultPoint.AFTER_DELIVERED)
        get_observability().record_command(
            kind=command.kind,
            outcome=CommandStatus.DELIVERED.value,
        )

        self.ensure_pump(command.conversation_id)

    async def _start_runtime(
        self, command: Command, state: ConversationState
    ) -> ManagedRuntime | None:
        lease_task = self.spawn_lease_keepalive(command)
        try:
            await self._ensure_runtime(state)
            return self._runtime.get_runtime(command.conversation_id)
        finally:
            # A renew after settlement can cancel the command before publication.
            await self.cancel_lease_keepalive(lease_task)

    async def _settle_startup_failure(self, command: Command, exc: Exception) -> None:
        if isinstance(exc, DomainError) and exc.code is ErrorCode.STALE_OWNER:
            raise exc
        if self._letting_go(command.conversation_id):
            return
        logger.error("runtime startup failed for command %s", command.id, exc_info=exc)
        error = (
            exc
            if isinstance(exc, DomainError)
            else DomainError(ErrorCode.INVALID_STATE, "runtime startup failed")
        )
        await self._fail_undeliverable_command(command, error)

    async def _start_replacement_runtime(self, command: Command) -> ManagedRuntime | None:
        """Retry under the same claim since the delivery marker prevents reclaim."""
        conversation_id = command.conversation_id
        for delay in (*REPLACEMENT_START_RETRY_DELAYS, None):
            if self._letting_go(conversation_id):
                return None
            try:
                state = await self._persistence.get_worker_snapshot(conversation_id)
            except Exception as exc:
                # The marked command cannot be reclaimed. Settle using a fresh read.
                await self._settle_startup_failure(command, exc)
                return None
            if self._letting_go(conversation_id):
                return None
            try:
                managed = await self._start_runtime(command, state)
                if managed is None:
                    raise DomainError(ErrorCode.INVALID_STATE, "failed to obtain runtime")
                return managed
            except Exception as exc:
                if isinstance(exc, DomainError) and exc.code is ErrorCode.STALE_OWNER:
                    raise
                if self._letting_go(conversation_id):
                    return None
                if delay is None or not (
                    not_attempted(exc)
                    or (isinstance(exc, DomainError) and exc.code in TRANSIENT_STARTUP_ERRORS)
                ):
                    await self._settle_startup_failure(command, exc)
                    return None
            await asyncio.sleep(delay)
        return None

    async def _execute_submit_delivery(
        self, command: Command, managed: ManagedRuntime, request: TurnRequest
    ) -> bool:
        """Send the turn, replacing a lost split session at most once."""
        conversation_id = command.conversation_id
        try:
            await managed.adapter.submit(managed.session, request)
            return True
        except Exception as exc:
            if not session_lost(exc):
                await _finish_delivery_cleanup(self._fail_delivery(command, exc))
                raise

        if self._letting_go(conversation_id):
            return False
        logger.warning(
            "split session lost; resuming it for command=%s conversation=%s",
            command.id,
            conversation_id,
        )
        await self.quiesce_pump(conversation_id)
        if self._letting_go(conversation_id):
            return False
        try:
            await self._runtime.close_replaced_runtime(managed, reason="split_session_lost")
        except Exception as exc:
            if isinstance(exc, DomainError) and exc.code is ErrorCode.STALE_OWNER:
                raise
            # Runtime teardown frees the slot even when the lifecycle write fails.
            logger.exception("failed to retire lost runtime conversation=%s", conversation_id)
        resumed = await self._start_replacement_runtime(command)
        if resumed is None or self._letting_go(conversation_id):
            return False

        try:
            await resumed.adapter.submit(resumed.session, request)
        except Exception as exc:
            await _finish_delivery_cleanup(self._fail_delivery(command, exc))
            raise
        return True

    async def _execute_answer_delivery(
        self,
        command: Command,
        state: ConversationState,
        adapter: HarnessAdapter,
        session: HarnessSession,
    ) -> None:
        assert isinstance(command.payload, AnswerInteractionPayload)
        try:
            answer = state.answers.get(command.payload.interaction_id)
            if answer is None:
                answer = InteractionAnswer(
                    interaction_id=command.payload.interaction_id,
                    submitted_at=self._clock(),
                )
        except BaseException:
            await _finish_delivery_cleanup(self._mark_answer_outcome_unknown(command))
            raise

        try:
            await adapter.answer_interaction(session, answer)
        except BaseException as exc:
            if isinstance(exc, Exception):
                await _finish_delivery_cleanup(self._fail_delivery(command, exc))
            else:
                await _finish_delivery_cleanup(self._mark_answer_outcome_unknown(command))
            raise

        try:
            await checkpoint(self._fault_callback, FaultPoint.AFTER_NATIVE_ACK)

            if self.is_draining:
                return

            # The provider has the answer now. The turn's next events (the
            # approved tool starting) commit concurrently, so settling rebases
            # on a fresh snapshot instead of reporting a delivered answer's
            # outcome as unknown.
            async def _settle() -> None:
                now = self._clock()
                latest = await self._persistence.get_worker_snapshot(command.conversation_id)
                if command.id in latest.commands:
                    _, delivered = mark_command_delivered(latest, command.id, now=now)
                else:
                    delivered = command.mark_delivered(now)
                settled = delivered.settle(now)
                commands = dict(latest.commands)
                commands[settled.id] = settled
                settled_state = latest.model_copy(update={"commands": commands})
                await self._persistence.commit_turn_batch(
                    command.conversation_id,
                    latest.conversation.version,
                    settled_state,
                    (),
                    (settled,),
                    lease=self.worker_fence(command.conversation_id),
                )

            await retry_on_conflict(_settle)
            await checkpoint(self._fault_callback, FaultPoint.AFTER_DELIVERED)
        except BaseException:
            await _finish_delivery_cleanup(self._mark_answer_outcome_unknown(command))
            raise

    async def _fail_delivery(self, command: Command, exc: Exception) -> None:
        """Settle a turn's or an answer's delivery that raised ``exc`` (which
        the caller raises again for the command's handler to log).

        After a refusal (:func:`delivery_refused`) the runtime stays: a turn
        fails with the split's code, an answer is left outcome unknown and its
        turn goes on. Other delivery failures can leave the outcome unknown.
        A second lost session uses the same settlement so clients can resubmit.
        The pump stops and the runtime is retired when abandoning the turn.
        A worker letting the conversation go leaves that to recovery.
        """
        conversation_id = command.conversation_id
        refused = delivery_refused(exc)
        logger.warning(
            "delivery failed command=%s kind=%s refused=%s",
            command.id,
            command.kind.value,
            refused,
        )
        settlement = await self._delivery_settlement(command, exc, now=self._clock())
        if not isinstance(settlement, _Abandonment):
            await self._commit_turn_ending(conversation_id, settlement)
        elif self._letting_go(conversation_id):
            logger.warning(
                "delivery failed while the conversation is let go; left for recovery command=%s",
                command.id,
            )
            return
        else:
            await self.quiesce_pump(conversation_id)
            await self._end_unobservable_turn(conversation_id, settlement)
        get_observability().record_command(
            kind=command.kind,
            outcome="failed" if refused else CommandStatus.OUTCOME_UNKNOWN.value,
        )

    async def _delivery_settlement(
        self, command: Command, exc: Exception, *, now: datetime
    ) -> TurnEnding | _Abandonment:
        """What settles ``command`` after its delivery raised ``exc``: an ending
        to commit, or the turn to abandon (:meth:`_fail_delivery`)."""
        if command.kind is not CommandKind.ANSWER_INTERACTION:
            if delivery_refused(exc):
                return refused_delivery(command.id, exc, now=now)
            return _Abandonment(
                delivery_outcome_unknown(command.id, now=now), close_reason="delivery_ambiguous"
            )
        if delivery_refused(exc):
            return answer_outcome_unknown(command)
        ending = answer_delivery_failed(
            command,
            now=now,
            message=(
                "the answer to an approval or question may not have reached the harness: "
                + public_failure_message(exc, ErrorCode.PROTOCOL_ERROR)
            ),
        )
        snapshot = await self._persistence.get_worker_snapshot(command.conversation_id)
        if answer_holds_active_turn(snapshot, command):
            return _Abandonment(ending, close_reason="answer_delivery_failed")
        return ending

    def _letting_go(self, conversation_id: UUID) -> bool:
        """Whether the worker hands the conversation over (draining, or its fence
        lost), leaving its runtime and turn to whoever owns it next."""
        slot = self._slots.get(conversation_id)
        return self.is_draining or (slot is not None and slot.fence_lost)

    async def _mark_answer_outcome_unknown(self, command: Command) -> None:
        await self._commit_turn_ending(command.conversation_id, answer_outcome_unknown(command))

    async def _fallback_failed_steer(self, command: Command) -> None:
        """Queue the steer prompt and release the command for later submit."""
        assert isinstance(command.payload, SteerPayload)
        state = await self._persistence.get_worker_snapshot(command.conversation_id)
        now = self._clock()
        current = state.commands.get(command.id, command)
        result = apply_steer(
            state,
            prompt=command.payload.prompt,
            idempotency_key=command.idempotency_key,
            now=now,
            command=current,
            steer_succeeded=False,
        )
        queued = result.command or current
        released = queued.release_to_accepted()
        commands = dict(result.state.commands)
        commands[released.id] = released
        next_state = result.state.model_copy(update={"commands": commands})
        committed = await self._persistence.commit_turn_batch(
            command.conversation_id,
            state.conversation.version,
            next_state,
            result.events,
            (released,),
            lease=self.worker_fence(command.conversation_id),
        )
        await self._safe_publish(committed, state=next_state)

    async def _fail_undeliverable_command(self, command: Command, exc: DomainError) -> None:
        """Settle a command whose runtime can never start.

        Left CLAIMED, the command would be reclaimed after every lease expiry
        and retried forever against the same permanent sandbox failure; the
        session-failure event is already persisted by the runtime manager, so
        only the command and the turns that depended on the runtime still need
        resolving. Without a runtime the active turn can never progress, so it
        fails alongside any queued turn this command carried; a non-turn
        command (interrupt, steer) therefore still produces a client-visible
        outcome instead of leaving the turn RUNNING or WAITING forever.
        """
        state = await self._persistence.get_worker_snapshot(command.conversation_id)
        if self._letting_go(command.conversation_id):
            return
        base_version = state.conversation.version
        now = self._clock()
        events: list[ConversationEvent] = []
        message = public_failure_message(exc, ErrorCode.INVALID_STATE)
        doomed = [
            turn
            for turn in (state.active_turn, state.queued_turn)
            if turn is not None and (turn is state.active_turn or turn.command_id == command.id)
        ]
        rows: dict[UUID, Command] = {}
        for turn in doomed:
            result = fail_turn(
                state,
                now=now,
                turn_id=turn.id,
                error_code=exc.code.value,
                message=message,
            )
            state = result.state
            events.extend(result.events)
            turn_command = (
                state.commands.get(turn.command_id) if turn.command_id is not None else None
            )
            if turn_command is not None and turn_command.id != command.id:
                rows[turn_command.id] = settle_command(turn_command, now=now)
        settled = settle_command(state.commands.get(command.id, command), now=now)
        rows[settled.id] = settled
        commands = dict(state.commands)
        commands.update(rows)
        state = state.model_copy(update={"commands": commands})
        get_observability().record_command(kind=command.kind, outcome="failed")
        committed = await self._persistence.commit_turn_batch(
            command.conversation_id,
            base_version,
            state,
            tuple(events),
            tuple(rows.values()),
            lease=self.worker_fence(command.conversation_id),
        )
        await self._safe_publish(committed, state=state)

    async def quiesce_pump(self, conversation_id: UUID) -> None:
        """Stop the current event pump and flush its pending delta batch.

        The pump itself may ask (it lets go of a conversation whose write was
        refused): it ends on its own then.
        """
        slot = self._slots.get(conversation_id)
        if slot is None:
            return
        pump, slot.pump = slot.pump, None
        if pump is not None and not pump.done() and pump is not asyncio.current_task():
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pump
        batcher, slot.batcher = slot.batcher, None
        if batcher is not None:
            with contextlib.suppress(Exception):
                await batcher.close()

    async def _ensure_runtime(self, state: ConversationState) -> None:
        if state.binding is None:
            raise DomainError(ErrorCode.INVALID_STATE, "conversation has no binding")
        config = state.binding.configuration
        native = state.binding.native_session_id
        if native and not state.binding.requires_session_recreation:
            await self._runtime.resume(
                conversation_id=state.conversation.id,
                owner_id=state.conversation.owner_id,
                configuration=config,
                native_session_id=native,
                lease=self.worker_fence(state.conversation.id),
            )
        else:
            await self._runtime.start(
                conversation_id=state.conversation.id,
                owner_id=state.conversation.owner_id,
                configuration=config,
                lease=self.worker_fence(state.conversation.id),
            )

    async def _event_pump(self, conversation_id: UUID) -> None:
        managed = self._runtime.get_runtime(conversation_id)
        if managed is None:
            return

        pending_inputs: dict[UUID, _PendingHarnessInput] = {}
        stale_runtime = False

        async def flush(
            base_version: int,
            state: ConversationState,
            events: Sequence[ConversationEvent],
            commands: Sequence[Command],
        ) -> Sequence[ConversationEvent]:
            nonlocal stale_runtime
            pending_events = tuple(events)
            source_inputs: list[_PendingHarnessInput] | None = None

            def forget_pending_inputs() -> None:
                for pending_event in pending_events:
                    pending_inputs.pop(pending_event.event_id, None)

            while True:
                try:
                    committed = await self._persistence.commit_turn_batch(
                        conversation_id,
                        base_version,
                        state,
                        events,
                        commands,
                        lease=self.worker_fence(conversation_id),
                    )
                    break
                except DomainError as exc:
                    if exc.code is ErrorCode.STALE_OWNER:
                        await self.let_go(conversation_id, reason="stale_owner")
                        raise
                    if exc.code is not ErrorCode.OPTIMISTIC_CONFLICT:
                        raise
                    if source_inputs is None:
                        source_inputs = []
                        previous: _PendingHarnessInput | None = None
                        for pending_event in pending_events:
                            source = pending_inputs[pending_event.event_id]
                            if source is not previous:
                                source_inputs.append(source)
                                previous = source
                    state = await self._persistence.get_worker_snapshot(conversation_id)
                    if not self._runtime_matches_binding(managed, state):
                        stale_runtime = True
                        forget_pending_inputs()
                        await self._close_stale_runtime(conversation_id, managed)
                        return ()
                    base_version = state.conversation.version
                    rebased_events: list[ConversationEvent] = []
                    rebased_commands: list[Command] = []
                    for source_event, now, origin in source_inputs:
                        result = dispatch_harness_event(state, source_event, now=now, origin=origin)
                        state = result.state
                        rebased_events.extend(result.events)
                        rebased_commands.extend(result.commands)
                    events = rebased_events
                    commands = rebased_commands
            forget_pending_inputs()
            batcher.note_committed_state(state)
            await checkpoint(self._fault_callback, FaultPoint.AFTER_EVENT_COMMIT)
            await self._safe_publish(committed, state=state)
            return committed

        batcher = DeltaBatcher(conversation_id=conversation_id, flush=flush)
        slot = self._slot(conversation_id)
        slot.batcher = batcher

        if isinstance(managed.adapter, SplitStreamAdapter):
            snapshot = await self._persistence.get_worker_snapshot(conversation_id)
            managed.adapter.import_seen(snapshot.seen_native_ids, snapshot.seen_stream_offsets)

        # How the turn ends once the pump stopped reading: set when the stream
        # ended or failed, or an event made the turn unobservable.
        abandonment: _Abandonment | None = None
        try:
            async for event in managed.adapter.events(managed.session):
                if not await self._on_harness_event(
                    conversation_id,
                    event,
                    batcher,
                    managed_runtime=managed,
                    pending_inputs=pending_inputs,
                ):
                    stale_runtime = True
                    break
            else:
                abandonment = self._stream_ended()
        except asyncio.CancelledError:
            raise
        except _TurnUnobservable as error:
            abandonment = error.abandonment
        except Exception:
            abandonment = self._stream_ended()
            if slot.fence_lost:
                # A write found the conversation owned by someone else; the
                # runtime was let go where that was noticed.
                logger.info("event pump stopped for %s: its fence was lost", conversation_id)
            else:
                logger.exception("event pump failed for %s", conversation_id)
        finally:
            with contextlib.suppress(Exception):
                if slot.fence_lost:
                    batcher.abandon()
                elif stale_runtime:
                    await batcher.discard()
                else:
                    await batcher.flush()
            current_task = asyncio.current_task()
            if slot.pump is current_task:
                slot.pump = None
            if slot.batcher is batcher:
                slot.batcher = None
            if stale_runtime and self.is_running and not self.is_draining:
                await self._replace_stale_runtime(conversation_id)
            elif (
                abandonment is not None
                and self.is_running
                and not self._letting_go(conversation_id)
            ):
                await self._end_turn_of_ended_pump(conversation_id, managed, abandonment)

    def _stream_ended(self) -> _Abandonment:
        return _Abandonment(
            active_turn_outcome_unknown(
                now=self._clock(),
                delivery_phase="event_stream",
                message="provider event stream ended before the turn completed",
            ),
            close_reason="event_stream_closed",
        )

    async def _replace_stale_runtime(self, conversation_id: UUID) -> None:
        """Bring the runtime back in line with the conversation's binding after
        its pump found it stale, and pump the runtime that serves it."""
        try:
            snapshot = await self._persistence.get_worker_snapshot(conversation_id)
            current = await self._runtime.ensure_binding_current(conversation_id, snapshot)
            if current is None:
                await self._ensure_runtime(snapshot)
            self.ensure_pump(conversation_id)
        except Exception:
            logger.exception("failed to replace stale runtime for %s", conversation_id)

    async def _end_turn_of_ended_pump(
        self, conversation_id: UUID, managed: ManagedRuntime, abandonment: _Abandonment
    ) -> None:
        """Carry out ``abandonment`` for a pump that stopped reading ``managed``,
        unless a newer runtime, with its own pump and turn, replaced it."""
        try:
            async with self._lock_for(conversation_id):
                current = self._runtime.get_runtime(conversation_id)
                if current is not None and current is not managed:
                    logger.info("event pump of a replaced runtime ended for %s", conversation_id)
                    return
                await self._end_unobservable_turn(conversation_id, abandonment)
        except Exception:
            logger.exception("failed to terminalize ended event stream for %s", conversation_id)

    async def _end_unobservable_turn(
        self, conversation_id: UUID, abandonment: _Abandonment
    ) -> None:
        """Retire the runtime of a turn nothing can observe any more, then end it.

        The native session closes before the commit can release a queued
        submit onto it. A failed close still ends the turn.
        """
        try:
            await self._runtime.close(conversation_id, reason=abandonment.close_reason)
        except Exception:
            logger.exception("runtime close failed conversation=%s", conversation_id)
        await self._commit_turn_ending(conversation_id, abandonment.ending)

    async def _commit_turn_ending(self, conversation_id: UUID, ending: TurnEnding) -> None:
        """Commit ``ending`` on the latest snapshot together with the release
        of a deferred queued submit, which the claim loop is woken for."""

        async def commit() -> (
            tuple[ConversationState, Sequence[ConversationEvent], Command | None] | None
        ):
            state = await self._persistence.get_worker_snapshot(conversation_id)
            result = ending(state)
            if result is None:
                return None
            next_state, events = result
            next_state, released = release_queued_submit(next_state)
            committed = await self._persistence.commit_turn_batch(
                conversation_id,
                state.conversation.version,
                next_state,
                events,
                _changed_commands(state, next_state),
                lease=self.worker_fence(conversation_id),
            )
            return next_state, committed, released

        result = await retry_on_conflict(commit)
        if result is not None:
            state, committed, released = result
            await self._safe_publish(committed, state=state)
            if released is not None:
                self.wake()

    async def _on_harness_event(
        self,
        conversation_id: UUID,
        event: HarnessEvent | HarnessInteractionRequest,
        batcher: DeltaBatcher,
        *,
        managed_runtime: ManagedRuntime | None = None,
        pending_inputs: dict[UUID, _PendingHarnessInput] | None = None,
    ) -> bool:
        async with self._lock_for(conversation_id):
            # Chain from pending batcher state when present so version stays coherent.
            # One snapshot per batch, not per event: the batcher keeps the base
            # version of its first add, and flush reloads, re-checks the binding,
            # and rebases on an optimistic conflict, so a concurrent commit is
            # caught there.
            state = batcher.state
            if state is None:
                state = await self._persistence.get_worker_snapshot(conversation_id)
            base_version = state.conversation.version

            # A stale runtime must never recreate history for a replaced binding.
            managed = managed_runtime or self._runtime.get_runtime(conversation_id)
            if managed is not None and not self._runtime_matches_binding(managed, state):
                await self._close_stale_runtime(conversation_id, managed)
                return False

            # Interaction requests force-flush through the broker (not the 50ms window).
            if isinstance(event, (HarnessInteractionRequest, InteractionRequestedPayload)):
                if self._broker is None:
                    raise DomainError(
                        ErrorCode.PERSISTENCE_REQUIRED,
                        "interaction broker is required",
                    )
                await batcher.flush()
                payload = event.payload if isinstance(event, HarnessInteractionRequest) else event
                pending = PendingInteraction(
                    id=payload.interaction_id,
                    conversation_id=conversation_id,
                    turn_id=payload.turn_id,
                    kind=payload.kind,
                    request=payload.request,
                    created_at=self._clock(),
                )
                provider_correlation = (
                    event.provider_correlation
                    if isinstance(event, HarnessInteractionRequest)
                    else None
                )
                broker = self._broker
                # accept_request reloads and rebases the same request.
                await retry_on_conflict(
                    lambda: broker.accept_request(
                        conversation_id,
                        pending,
                        provider_correlation=provider_correlation,
                        lease=self.worker_fence(conversation_id),
                    )
                )
                return True

            now = self._clock()
            active_turn_id = state.active_turn.id if state.active_turn is not None else None
            try:
                origin = _event_origin(managed, state)
                result = dispatch_harness_event(state, event, now=now, origin=origin)
            except DomainError as exc:
                logger.warning("dispatch failed code=%s", exc.code.value)
                raise _TurnUnobservable(
                    _Abandonment(
                        active_turn_outcome_unknown(
                            now=now,
                            delivery_phase="event_dispatch",
                            message=public_message(exc.code),
                        ),
                        close_reason="protocol_error",
                    )
                ) from exc

            if pending_inputs is not None:
                source = (event, now, origin)
                for pending_event in result.events:
                    pending_inputs[pending_event.event_id] = source
            await batcher.add(
                base_version=base_version,
                state=result.state,
                events=result.events,
                commands=result.commands,
                force=result.terminal,
            )
            if result.terminal:
                if managed is not None and active_turn_id is not None:
                    # The turn's terminal events are committed and published:
                    # reading its model calls delays nothing a client sees.
                    self._read_model_calls(conversation_id, managed, active_turn_id)
                await self._wake_queued_submit(conversation_id, state=batcher.last_committed_state)
            return True

    def _read_model_calls(
        self, conversation_id: UUID, managed: ManagedRuntime, turn_id: UUID
    ) -> None:
        """Read an ended turn's model calls from its adapter and store them, in
        the background (``application.model_calls``)."""

        async def read_and_store() -> None:
            report = await read_turn_model_calls(managed.adapter, managed.session, turn_id)
            try:
                await self._persistence.record_turn_model_calls(
                    conversation_id, turn_id, report, now=self._clock()
                )
            except Exception:
                logger.warning("model calls of turn %s not stored", turn_id, exc_info=True)

        task = asyncio.create_task(read_and_store(), name=f"model-calls-{turn_id}")
        for reads in (self._model_call_reads, managed.model_call_reads):
            reads.add(task)
            task.add_done_callback(reads.discard)

    @staticmethod
    def _runtime_matches_binding(
        managed: ManagedRuntime,
        state: ConversationState,
    ) -> bool:
        binding = state.binding
        return bool(
            binding is not None
            and not binding.requires_session_recreation
            and managed.session.binding_id == binding.id
            and managed.session.native_session_id == binding.native_session_id
        )

    async def _close_stale_runtime(
        self,
        conversation_id: UUID,
        managed: ManagedRuntime,
    ) -> None:
        logger.warning(
            "discarding event from stale binding conversation=%s binding=%s",
            conversation_id,
            managed.session.binding_id,
        )
        await self._runtime.close_replaced_runtime(managed, reason="stale_binding")

    async def _wake_queued_submit(
        self,
        conversation_id: UUID,
        *,
        state: ConversationState | None = None,
    ) -> None:
        """Re-accept a deferred queued submit so claim can start the next turn."""
        if state is not None and (state.active_turn is not None or state.queued_turn is None):
            return

        async def wake() -> None:
            latest = await self._persistence.get_worker_snapshot(conversation_id)
            next_state, released = release_queued_submit(latest)
            if released is None:
                return
            await self._persistence.commit_turn_batch(
                conversation_id,
                latest.conversation.version,
                next_state,
                (),
                (released,),
                lease=self.worker_fence(conversation_id),
            )

        await retry_on_conflict(wake)
        self.wake()

    def spawn_lease_keepalive(self, command: Command) -> asyncio.Task[None] | None:
        """Renew the command lease periodically while a long delivery step runs.

        A renewal failure cancels the calling task: the lease is lost, so
        continuing the delivery risks running alongside a new claimant.
        """
        if self._worker_id is None:
            return None
        parent_task = asyncio.current_task()

        async def renew_loop() -> None:
            while True:
                await self.renew_command_lease(command)
                await asyncio.sleep(max(0.01, self._lease_seconds / 3))

        def stop_on_lost_lease(task: asyncio.Task[None]) -> None:
            if not task.cancelled() and task.exception() is not None and parent_task is not None:
                logger.warning("command lease renewal failed command=%s", command.id)
                parent_task.cancel()

        lease_task = asyncio.create_task(renew_loop(), name=f"lease-{command.id}")
        lease_task.add_done_callback(stop_on_lost_lease)
        return lease_task

    async def cancel_lease_keepalive(self, lease_task: asyncio.Task[None] | None) -> None:
        if lease_task is None:
            return
        lease_task.cancel()
        await asyncio.gather(lease_task, return_exceptions=True)

    async def renew_command_lease(self, command: Command) -> None:
        """Renew the durable command lease once under the current worker and fence."""
        if self._worker_id is None:
            return
        lease = self.worker_fence(command.conversation_id)
        await self._persistence.renew_command_lease(
            command.id,
            self._worker_id,
            lease_duration=self._lease_seconds,
            fence=lease.fence if lease is not None else None,
        )

    async def _safe_publish(
        self,
        events: Sequence[ConversationEvent],
        *,
        state: ConversationState | None = None,
    ) -> None:
        await safe_publish(
            self._publisher,
            events,
            state=state,
            fault_callback=self._fault_callback,
        )
