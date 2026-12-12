"""Provider-neutral durable command worker (explicit start/stop)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, NamedTuple, TypedDict
from uuid import UUID, uuid4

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
from talktoharnesses.application.handoff import HandoffMark, handoff_mark, render_handoff
from talktoharnesses.application.model_calls import read_turn_model_calls
from talktoharnesses.application.observability import get_observability
from talktoharnesses.application.persistence import (
    TERMINAL_COMMAND_STATUSES,
    Persistence,
)
from talktoharnesses.application.publisher import CommittedEventPublisher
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
)
from talktoharnesses.domain.events import (
    ConversationEvent,
    HarnessEvent,
    InteractionRequestedPayload,
)
from talktoharnesses.domain.models import (
    AnswerInteractionPayload,
    Command,
    ConversationHarnessBinding,
    InteractionAnswer,
    PendingInteraction,
    SteerPayload,
    SubmitTurnPayload,
    SwitchHarnessPayload,
)
from talktoharnesses.domain.transitions import (
    ConversationState,
    apply_steer,
    commit_switch,
    conversation_busy,
    fail_switch,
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
# Commits of a switch whose version moved for nothing that changes it.
SWITCH_COMMIT_ATTEMPTS = 3


def _startup_error_is_retryable(exc: BaseException, command: Command) -> bool:
    """Whether the command stays claimed and is delivered again.

    A start that was not attempted (preparation, ownership, contention) can
    recover without failing the turn. Other startup failures must reach
    clients instead of retrying indefinitely.
    """
    if not isinstance(exc, DomainError):
        return False
    if not_attempted(exc):
        return True
    return (
        exc.code in TRANSIENT_STARTUP_ERRORS and command.attempts < MAX_TRANSIENT_STARTUP_ATTEMPTS
    )


class _FenceCommitKwargs(TypedDict, total=False):
    worker_id: str
    fence: int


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


@dataclass(frozen=True, slots=True)
class _Unfenced:
    pass


@dataclass(frozen=True, slots=True)
class _Fenced:
    fence: int


@dataclass(frozen=True, slots=True)
class _FenceLost:
    pass


_FenceState = _Unfenced | _Fenced | _FenceLost
_UNFENCED = _Unfenced()
_FENCE_LOST = _FenceLost()


@dataclass(slots=True)
class _ConversationSlot:
    """Normalized per-conversation runtime state owned by ``CommandProcessor``."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    fence: _FenceState = _UNFENCED
    pump: asyncio.Task[None] | None = None
    batcher: DeltaBatcher | None = None
    command_tasks: dict[UUID, asyncio.Task[None]] = field(default_factory=dict)

    def set_fence(self, fence: int) -> None:
        self.fence = _Fenced(fence)

    def lose_fence(self) -> None:
        self.fence = _FENCE_LOST
        batcher, self.batcher = self.batcher, None
        if batcher is not None:
            batcher.abandon()

    @property
    def fence_lost(self) -> bool:
        return isinstance(self.fence, _FenceLost)

    def commit_kwargs(self, conversation_id: UUID, worker_id: str | None) -> _FenceCommitKwargs:
        match self.fence:
            case _FenceLost():
                # Never fall back to an unfenced write once ownership was lost:
                # another worker may own the conversation by now.
                raise DomainError(
                    ErrorCode.STALE_OWNER,
                    "conversation fence was lost",
                    details={"conversation_id": str(conversation_id)},
                )
            case _Fenced(fence=fence) if worker_id is not None:
                return {"worker_id": worker_id, "fence": fence}
            case _:
                return {}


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
        interaction_broker: object | None = None,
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

    @property
    def _running(self) -> bool:
        return not isinstance(self._state, _ProcessorStopped)

    @property
    def _draining(self) -> bool:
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
        if self._running:
            return
        self.initialize_worker(worker_id)
        claims = self._state.claims_enabled if isinstance(self._state, _ProcessorStopped) else True
        self._state = _ProcessorRunning(claims_enabled=claims)
        self._claim_task = asyncio.create_task(self._claim_loop(), name=f"claim-{worker_id}")

    def initialize_worker(self, worker_id: str) -> None:
        """Install ownership before recovery can create event pumps."""
        if self._running and self._worker_id != worker_id:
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
        return self._running and task is not None and not task.done()

    async def stop(self) -> None:
        self._state = _ProcessorStopped(claims_enabled=False)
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

    def set_claims_enabled(self, enabled: bool) -> None:
        match self._state:
            case _ProcessorStopped():
                self._state = _ProcessorStopped(claims_enabled=enabled)
            case _ProcessorRunning():
                self._state = _ProcessorRunning(claims_enabled=enabled)
            case _ProcessorDraining():
                pass

    def begin_shutdown(self) -> None:
        self._state = _ProcessorDraining()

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

    def ensure_pump(self, conversation_id: UUID) -> None:
        self._ensure_pump(conversation_id)

    def _fence_for(self, conversation_id: UUID) -> int | None:
        slot = self._slots.get(conversation_id)
        if slot is not None and isinstance(slot.fence, _Fenced):
            return slot.fence.fence
        return None

    def _fence_kwargs(self, conversation_id: UUID) -> _FenceCommitKwargs:
        slot = self._slots.get(conversation_id)
        if slot is None:
            return {}
        return slot.commit_kwargs(conversation_id, self._worker_id)

    def _lock_for(self, conversation_id: UUID) -> asyncio.Lock:
        return self._slot(conversation_id).lock

    async def _claim_loop(self) -> None:
        assert self._worker_id is not None
        wait = self._poll_interval
        while self._running:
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
            await self._quiesce_pump(conversation_id)
        await self.cancel_conversation_commands(conversation_id)
        with contextlib.suppress(Exception):
            await self._runtime.split_sessions.let_go(conversation_id, reason=reason)

    async def let_go_of_all(self) -> None:
        """Stop working on every conversation: the worker lost its lease. Every
        fence goes before anything else stops; the caller lets go of the runtimes."""
        conversations = [
            cid
            for cid, slot in list(self._slots.items())
            if isinstance(slot.fence, _Fenced)
            or slot.pump is not None
            or slot.batcher is not None
            or slot.command_tasks
        ]
        for conversation_id in conversations:
            self._lose_fence(conversation_id)
        for conversation_id in conversations:
            with contextlib.suppress(Exception):
                await self._quiesce_pump(conversation_id)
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
        if self._draining:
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
                self._ensure_pump(command.conversation_id)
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
                    **self._fence_kwargs(command.conversation_id),
                )
                get_observability().record_command(
                    kind=command.kind,
                    outcome=CommandStatus.OUTCOME_UNKNOWN.value,
                )
                self._ensure_pump(command.conversation_id)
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
            await self._execute_switch(command, state)
            return

        if await self._runtime.ensure_binding_current(command.conversation_id, state) is None:
            # A cold sandbox start can outlive the claim lease; keep it
            # renewed so the claim loop cannot hand this command out again.
            lease_task = self._spawn_lease_keepalive(command)
            try:
                await self._ensure_runtime(state)
            except Exception as exc:
                # Stop renewing before settling: a renew tick landing after
                # the settle commit fails with "lease not found" and cancels
                # this task between the durable write and the live publish.
                await self._cancel_lease_keepalive(lease_task)
                lease_task = None
                if _startup_error_is_retryable(exc, command):
                    raise
                logger.exception("runtime startup failed for command %s", command.id)
                error = (
                    exc
                    if isinstance(exc, DomainError)
                    else DomainError(ErrorCode.INVALID_STATE, "runtime startup failed")
                )
                await self._fail_undeliverable_command(command, error)
                return
            finally:
                await self._cancel_lease_keepalive(lease_task)
            state = await self._persistence.get_worker_snapshot(command.conversation_id)
            if command.id not in state.commands:
                commands = dict(state.commands)
                commands[command.id] = command
                state = state.model_copy(update={"commands": commands})

        managed = self._runtime.get_runtime(command.conversation_id)
        if managed is None:
            raise DomainError(ErrorCode.INVALID_STATE, "failed to obtain runtime")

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
                **self._fence_kwargs(command.conversation_id),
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
                **self._fence_kwargs(command.conversation_id),
            )
            await self._safe_publish(committed, state=result.state)
            state = result.state

        now = self._clock()
        state, started_cmd = mark_command_delivery_started(state, command.id, now=now)
        started_cmd = await self._persistence.update_command(
            started_cmd,
            lease_duration=self._lease_seconds if self._worker_id is not None else None,
            **self._fence_kwargs(command.conversation_id),
        )
        await checkpoint(self._fault_callback, FaultPoint.AFTER_DELIVERY_STARTED)
        if self._draining:
            return

        adapter = managed.adapter
        session = managed.session

        if command.kind == CommandKind.ANSWER_INTERACTION:
            await self._execute_answer_delivery(started_cmd, state, adapter, session)
            self._ensure_pump(command.conversation_id)
            return

        if command.kind == CommandKind.SUBMIT_TURN:
            assert isinstance(command.payload, SubmitTurnPayload)
            turn_id = (
                state.active_turn.id if state.active_turn is not None else command.target_turn_id
            )
            if turn_id is None:
                raise DomainError(ErrorCode.NO_ACTIVE_TURN, "submit has no target turn")
            try:
                await adapter.submit(
                    session,
                    TurnRequest(
                        turn_id=turn_id,
                        command_id=command.id,
                        prompt=queued_prompt or command.payload.prompt,
                        model=command.payload.model,
                    ),
                )
            except Exception as exc:
                await _finish_delivery_cleanup(self._fail_delivery(started_cmd, exc))
                raise
        elif command.kind == CommandKind.STEER:
            assert isinstance(command.payload, SteerPayload)
            turn_id = (
                state.active_turn.id if state.active_turn is not None else command.target_turn_id
            )
            if turn_id is None:
                raise DomainError(ErrorCode.NO_ACTIVE_TURN, "steer has no target turn")
            ok = await adapter.steer(
                session,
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
                await self._broker.cancel_open_for_interrupt(  # type: ignore[attr-defined]
                    command.conversation_id,
                    **self._fence_kwargs(command.conversation_id),
                )
            logger.info(
                "conversation %s: delivering interrupt command %s to adapter (active turn %s)",
                command.conversation_id,
                command.id,
                state.active_turn.id if state.active_turn is not None else None,
            )
            await adapter.interrupt(session)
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
                **self._fence_kwargs(command.conversation_id),
            )
            return

        await checkpoint(self._fault_callback, FaultPoint.AFTER_NATIVE_ACK)

        if self._draining:
            return

        now = self._clock()
        delivered_cmd = started_cmd.mark_delivered(now)
        await self._persistence.update_command(
            delivered_cmd,
            **self._fence_kwargs(command.conversation_id),
        )
        await checkpoint(self._fault_callback, FaultPoint.AFTER_DELIVERED)
        get_observability().record_command(
            kind=command.kind,
            outcome=CommandStatus.DELIVERED.value,
        )

        self._ensure_pump(command.conversation_id)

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

            if self._draining:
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
                    **self._fence_kwargs(command.conversation_id),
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
        turn goes on. Any other failure (a gateway 502 outlasting the adapter's
        retries, a split's internal error) may come after the harness got the
        delivery, so the turn it carries or that waits on it is abandoned: the
        pump stops, the runtime is retired and the turn ends outcome unknown.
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
            await self._quiesce_pump(conversation_id)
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
                + _public_failure_message(exc, ErrorCode.PROTOCOL_ERROR)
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
        return self._draining or (slot is not None and slot.fence_lost)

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
        released = queued.release_to_accepted(clear_delivery_started=True)
        commands = dict(result.state.commands)
        commands[released.id] = released
        next_state = result.state.model_copy(update={"commands": commands})
        committed = await self._persistence.commit_turn_batch(
            command.conversation_id,
            state.conversation.version,
            next_state,
            result.events,
            (released,),
            **self._fence_kwargs(command.conversation_id),
        )
        await self._safe_publish(committed, state=next_state)

    async def _execute_switch(self, command: Command, _state: ConversationState) -> None:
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
            lease_task = self._spawn_lease_keepalive(command)

            now = self._clock()
            state, started_cmd = mark_command_delivery_started(state, command.id, now=now)
            await self._persistence.update_command(
                started_cmd,
                **self._fence_kwargs(conversation_id),
            )
            await checkpoint(self._fault_callback, FaultPoint.AFTER_DELIVERY_STARTED)
            command = started_cmd
            if self._draining:
                return

            candidate = await self._runtime.start_candidate(
                conversation_id=conversation_id,
                owner_id=state.conversation.owner_id,
                binding_id=binding_id,
                configuration=configuration,
                **self._fence_kwargs(conversation_id),
            )
            seed_usage = await self._runtime.seed_candidate(
                candidate, render_handoff(prepared.handoff)
            )
            await checkpoint(self._fault_callback, FaultPoint.AFTER_NATIVE_ACK)

            if self._draining:
                await self._runtime.close_candidate(binding_id)
                return

            now = self._clock()
            # Update the durable command row only — keep prepared aggregate
            # version so commit_harness_switch still observes OCC conflicts.
            state, delivered_cmd = mark_command_delivered(state, command.id, now=now)
            await self._persistence.update_command(
                delivered_cmd,
                **self._fence_kwargs(conversation_id),
            )
            await checkpoint(self._fault_callback, FaultPoint.AFTER_DELIVERED)
            command = delivered_cmd
            get_observability().record_command(
                kind=command.kind,
                outcome=CommandStatus.DELIVERED.value,
            )

            await self._quiesce_pump(conversation_id)
            quiesced = True

            if lease_task is not None:
                await self._cancel_lease_keepalive(lease_task)
                lease_task = None
                assert self._worker_id is not None
                await self._persistence.renew_command_lease(
                    command.id,
                    self._worker_id,
                    lease_duration=self._lease_seconds,
                    fence=self._fence_for(conversation_id),
                )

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
                settled = self._settled(command, now=now)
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
                        **self._fence_kwargs(conversation_id),
                    )
                    break
                except DomainError as exc:
                    if (
                        exc.code is not ErrorCode.OPTIMISTIC_CONFLICT
                        or attempts == SWITCH_COMMIT_ATTEMPTS
                    ):
                        raise
                    state = await self._reprepare_switch(state, seeded_handoff, command, exc)
        except asyncio.CancelledError:
            # Closing the candidate is non-negotiable even during shutdown.
            await asyncio.shield(self._runtime.close_candidate(binding_id))
            if quiesced and self._running:
                self._ensure_pump(conversation_id)
            raise
        except Exception as exc:
            await self._cancel_lease_keepalive(lease_task)
            lease_task = None
            await self._runtime.close_candidate(binding_id)
            if quiesced:
                self._ensure_pump(conversation_id)
            await self._fail_switch(command, exc)
            return
        finally:
            await self._cancel_lease_keepalive(lease_task)

        await self._safe_publish(committed, state=result.state)
        previous = self._runtime.get_runtime(conversation_id)
        await self._runtime.promote_candidate(conversation_id, binding_id)
        if previous is not None:
            try:
                await self._runtime.close_replaced_runtime(previous)
            except Exception:
                logger.exception(
                    "failed to close replaced runtime conversation=%s",
                    conversation_id,
                )
        self._ensure_pump(conversation_id)

    async def _reprepare_switch(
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

    async def _fail_switch(self, command: Command, exc: BaseException) -> None:
        """Settle the switch command and publish only harness_switch_failed."""
        err = exc.code if isinstance(exc, DomainError) else ErrorCode.INVALID_STATE
        logger.warning("harness switch failed code=%s", err.value, exc_info=exc)
        code = err.value
        message = _public_failure_message(exc, ErrorCode.INVALID_STATE)
        get_observability().record_command(kind=command.kind, outcome="failed")

        async def _settle() -> tuple[Sequence[ConversationEvent], ConversationState]:
            # The outgoing runtime keeps committing until the pump is quiesced
            # (a silence warning, say), so the failure reruns from a fresh
            # snapshot. Left unsettled, the switch stays in flight and refuses
            # every turn and switch until the worker restarts.
            state = await self._persistence.get_worker_snapshot(command.conversation_id)
            now = self._clock()
            result = fail_switch(state, now=now, message=message, error_code=code)
            settled = self._settled(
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
                **self._fence_kwargs(command.conversation_id),
            )
            return committed, result.state

        committed, failed_state = await retry_on_conflict(_settle)
        await self._safe_publish(committed, state=failed_state)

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
        base_version = state.conversation.version
        now = self._clock()
        events: list[ConversationEvent] = []
        message = public_message(exc.code, details=exc.details)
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
                rows[turn_command.id] = self._settled(turn_command, now=now)
        settled = self._settled(state.commands.get(command.id, command), now=now)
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
            **self._fence_kwargs(command.conversation_id),
        )
        await self._safe_publish(committed, state=state)

    def _settled(self, command: Command, *, now: datetime) -> Command:
        delivered = command if command.delivered_at is not None else command.mark_delivered(now)
        return delivered.settle(now)

    async def _release_to_accepted(self, command: Command, state: ConversationState) -> None:
        """Return a claimed command to the accepted pool without executing it."""
        released = command.release_to_accepted(clear_delivery_started=True)
        commands = dict(state.commands)
        commands[released.id] = released
        await self._persistence.commit_turn_batch(
            command.conversation_id,
            state.conversation.version,
            state.model_copy(update={"commands": commands}),
            (),
            (released,),
            **self._fence_kwargs(command.conversation_id),
        )

    async def _quiesce_pump(self, conversation_id: UUID) -> None:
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
                **self._fence_kwargs(state.conversation.id),
            )
        else:
            await self._runtime.start(
                conversation_id=state.conversation.id,
                owner_id=state.conversation.owner_id,
                configuration=config,
                **self._fence_kwargs(state.conversation.id),
            )

    def _ensure_pump(self, conversation_id: UUID) -> None:
        if self._draining:
            return
        slot = self._slot(conversation_id)
        if slot.pump is not None and not slot.pump.done():
            return
        slot.pump = asyncio.create_task(
            self._event_pump(conversation_id),
            name=f"event-pump-{conversation_id}",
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
                        **self._fence_kwargs(conversation_id),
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
            if stale_runtime and self._running and not self._draining:
                await self._replace_stale_runtime(conversation_id)
            elif (
                abandonment is not None and self._running and not self._letting_go(conversation_id)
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
            self._ensure_pump(conversation_id)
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
                **self._fence_kwargs(conversation_id),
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
                    lambda: broker.accept_request(  # type: ignore[attr-defined]
                        conversation_id,
                        pending,
                        provider_correlation=provider_correlation,
                        **self._fence_kwargs(conversation_id),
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
                **self._fence_kwargs(conversation_id),
            )

        await retry_on_conflict(wake)
        self.wake()

    def _spawn_lease_keepalive(self, command: Command) -> asyncio.Task[None] | None:
        """Renew the command lease periodically while a long delivery step runs.

        A renewal failure cancels the calling task: the lease is lost, so
        continuing the delivery risks running alongside a new claimant.
        """
        if self._worker_id is None:
            return None
        worker_id = self._worker_id
        conversation_id = command.conversation_id
        parent_task = asyncio.current_task()

        async def renew_loop() -> None:
            while True:
                await self._persistence.renew_command_lease(
                    command.id,
                    worker_id,
                    lease_duration=self._lease_seconds,
                    fence=self._fence_for(conversation_id),
                )
                await asyncio.sleep(max(0.01, self._lease_seconds / 3))

        def stop_on_lost_lease(task: asyncio.Task[None]) -> None:
            if not task.cancelled() and task.exception() is not None and parent_task is not None:
                logger.warning("command lease renewal failed command=%s", command.id)
                parent_task.cancel()

        lease_task = asyncio.create_task(renew_loop(), name=f"lease-{command.id}")
        lease_task.add_done_callback(stop_on_lost_lease)
        return lease_task

    async def _cancel_lease_keepalive(self, lease_task: asyncio.Task[None] | None) -> None:
        if lease_task is None:
            return
        lease_task.cancel()
        await asyncio.gather(lease_task, return_exceptions=True)

    async def _safe_publish(
        self,
        events: Sequence[ConversationEvent],
        *,
        state: ConversationState | None = None,
    ) -> None:
        if not events:
            return
        get_observability().observe_committed_events(events, state=state)
        try:
            await self._publisher.publish(events)
            await checkpoint(self._fault_callback, FaultPoint.AFTER_PUBLICATION)
        except Exception:
            logger.exception("publisher failed after commit; events remain durable")


def _public_failure_message(exc: BaseException, default_code: ErrorCode) -> str:
    return public_message(
        exc.code if isinstance(exc, DomainError) else default_code,
        details=exc.details if isinstance(exc, DomainError) else None,
    )
