"""Worker lease, fencing, heartbeat, and deterministic recovery (Phase 9 WP2)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from typing import Literal
from uuid import UUID

from talktoharnesses.application.command_processor import CommandProcessor
from talktoharnesses.application.faults import FaultCallback, FaultPoint, checkpoint
from talktoharnesses.application.handoff import render_handoff
from talktoharnesses.application.observability import (
    GAUGE_OWNED_CONVERSATIONS,
    GAUGE_WORKER_READY,
    SPAN_WORKER_RECOVERY,
    get_observability,
)
from talktoharnesses.application.persistence import ConversationOwnership, Persistence
from talktoharnesses.application.publisher import CommittedEventPublisher
from talktoharnesses.application.recovery import (
    RecoveryDecision,
    RecoveryDecisionKind,
    classify_conversation,
    settle_outcome_unknown,
)
from talktoharnesses.domain.enums import (
    ActivityStatus,
    CommandStatus,
    ErrorCode,
    ObservedDeliveryPhase,
    RecoveryAction,
    RecoveryReasonCode,
    RecoveryResultCode,
    RecoveryTrigger,
)
from talktoharnesses.domain.errors import DomainError, not_attempted
from talktoharnesses.domain.models import Command
from talktoharnesses.domain.transitions import (
    ConversationState,
)
from talktoharnesses.runtime.manager import RuntimeManager
from talktoharnesses.runtime.policy import RuntimePolicy
from talktoharnesses.runtime.split_sessions import Reattach

logger = logging.getLogger(__name__)

DatabaseSystem = Literal["sqlite", "postgresql"]


class _Recovered(Enum):
    """How far one pass got with the recovery of an owned conversation."""

    DONE = "done"
    # Going on may prepare the conversation's sandbox: that is for the pass
    # that runs once every turn still on its split is reattached to.
    NEEDS_SANDBOX = "needs_sandbox"
    # Nothing more can be done now (its sandbox is not ready, no runtime slot
    # is free, its turn was left on its split): a later recovery goes on.
    PARKED = "parked"


# What a pass comes to once the split session of the conversation's turn was
# tried: a session given up has its cursor cleared, so the conversation is
# decided again, which may take its sandbox.
_AFTER_REATTACH = {
    Reattach.ADOPTED: _Recovered.DONE,
    Reattach.GIVEN_UP: _Recovered.NEEDS_SANDBOX,
    Reattach.LEFT: _Recovered.PARKED,
}


@dataclass(frozen=True)
class _Waiting:
    """An owned conversation whose recovery is not done: the ownership it
    goes on under."""

    fence: int
    attempt_id: UUID | None


def _detect_database_system() -> DatabaseSystem:
    try:
        from django.db import connection

        if connection.vendor == "postgresql":
            return "postgresql"
    except Exception:
        pass
    return "sqlite"


class WorkerPhase(Enum):
    """Which recovery may run beside the heartbeat, and whether claims may run."""

    # Startup recovery has not finished; the heartbeat starts no takeover
    # recovery beside it.
    STARTING = "starting"
    # The heartbeat keeps one takeover recovery going.
    RUNNING = "running"
    # The worker lease was lost. Claims stay stopped until the takeover
    # recovery that follows taking the lease back has finished.
    LEASE_LOST = "lease_lost"


class WorkerCoordinator:
    """Sole owner of the worker lease, fences, heartbeat, and recovery scan."""

    def __init__(
        self,
        persistence: Persistence,
        runtime_manager: RuntimeManager,
        publisher: CommittedEventPublisher,
        command_processor: CommandProcessor,
        clock: Callable[[], datetime],
        policy: RuntimePolicy,
        *,
        database_system: DatabaseSystem | None = None,
        fault_callback: FaultCallback = None,
    ) -> None:
        self._persistence = persistence
        self._runtime = runtime_manager
        self._publisher = publisher
        self._processor = command_processor
        self._clock = clock
        self._policy = policy
        self._database_system: DatabaseSystem = database_system or _detect_database_system()
        self._fault_callback = fault_callback

        self._worker_id: str | None = None
        self._fences: dict[UUID, int] = {}
        self._attempt_ids: dict[UUID, UUID] = {}
        # Owned conversations whose recovery is not done: it waits for the
        # pass that may prepare their sandbox, or was parked for a later
        # recovery. Each may need a runtime, so each counts against capacity.
        self._waiting: dict[UUID, _Waiting] = {}
        # Handoffs whose turn is settled and whose session could not be
        # started yet: what is left of those conversations' recovery.
        self._handoffs: dict[UUID, RecoveryDecision] = {}
        self._heartbeat_task: asyncio.Task[None] | None = None
        # Takeover recovery runs beside the heartbeat, never on it.
        self._recovery_task: asyncio.Task[None] | None = None
        self._initial_recovery_complete = False
        self._draining = False
        self._heartbeat_healthy = False
        self._lease_healthy = False
        self._phase = WorkerPhase.STARTING

    @property
    def worker_id(self) -> str | None:
        return self._worker_id

    @property
    def owned_fences(self) -> dict[UUID, int]:
        return dict(self._fences)

    @property
    def initial_recovery_complete(self) -> bool:
        return self._initial_recovery_complete

    @property
    def draining(self) -> bool:
        return self._draining

    @property
    def heartbeat_healthy(self) -> bool:
        return self._heartbeat_healthy

    @property
    def claims_healthy(self) -> bool:
        return self._phase is not WorkerPhase.LEASE_LOST and self._processor.claim_loop_healthy

    @property
    def ready_for_work(self) -> bool:
        return (
            self._initial_recovery_complete
            and not self._draining
            and self._lease_healthy
            and self._heartbeat_healthy
            and self.claims_healthy
        )

    def readiness_snapshot(self) -> dict[str, bool]:
        return {
            "worker_lease": self._lease_healthy,
            "heartbeat": self._heartbeat_healthy,
            "recovery_complete": self._initial_recovery_complete,
            "draining": self._draining,
            "claims_healthy": self.claims_healthy,
            "ready_for_work": self.ready_for_work,
        }

    def require_ready_for_work(self) -> None:
        """Refuse a new command while this worker cannot claim it.

        Otherwise the command is accepted and waits, unclaimed, until the worker
        recovers. A lost lease is retried once per renewal interval, so that is
        when the caller should try again.
        """
        if not self.ready_for_work:
            raise DomainError(
                ErrorCode.WORKER_UNAVAILABLE,
                "command worker is not ready",
                details={
                    "readiness": self.readiness_snapshot(),
                    "retry_after_seconds": self._policy.lease_renewal_interval,
                },
            )

    async def acquire_and_heartbeat(self, worker_id: str) -> None:
        """Acquire the process worker lease and start the heartbeat loop."""
        await self._persistence.acquire_worker_lease(
            worker_id,
            lease_duration=self._policy.lease_duration,
        )
        if not self._fences:
            # Nothing here backs a lease yet: any held under this id belong to
            # a dead process that had the same id, and recovery claims them.
            expired = await self._persistence.expire_conversation_leases(worker_id)
            if expired:
                logger.warning(
                    "expired %d conversation leases left by a previous worker_id=%s",
                    expired,
                    worker_id,
                )
        self._worker_id = worker_id
        self._draining = False
        self._initial_recovery_complete = False
        self._lease_healthy = True
        self._heartbeat_healthy = True
        self._phase = WorkerPhase.STARTING
        self._processor.set_claims_enabled(False)
        self._processor.initialize_worker(worker_id)
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(),
                name=f"worker-heartbeat-{worker_id}",
            )

    async def run_initial_recovery(self) -> None:
        """Claim expired conversations and apply durable recovery decisions."""
        assert self._worker_id is not None
        obs = get_observability()
        started = time.perf_counter()
        already_owned = dict(self._fences)
        await self._recover_until_empty(trigger=RecoveryTrigger.STARTUP)
        # Also inspect conversations already owned (e.g. renewed after acquire),
        # unless a runtime serves them here.
        for conversation_id, fence in already_owned.items():
            if (
                self._fences.get(conversation_id) != fence
                or conversation_id in self._attempt_ids
                or conversation_id in self._waiting
                or self._runtime.get_runtime(conversation_id) is not None
            ):
                continue
            attempt = await self._persistence.get_open_recovery_attempt(
                conversation_id,
                self._worker_id,
                fence,
            )
            if attempt is not None:
                self._attempt_ids[conversation_id] = attempt.id
            waiting = _Waiting(fence, attempt.id if attempt else None)
            recovered = await self._recover_owned(
                conversation_id,
                fence,
                attempt_id=waiting.attempt_id,
                trigger=RecoveryTrigger.STARTUP,
            )
            if recovered is _Recovered.PARKED:
                self._waiting[conversation_id] = waiting
        # A lease lost meanwhile keeps its phase: that takeover resumes claims.
        if self._phase is WorkerPhase.STARTING:
            self._phase = WorkerPhase.RUNNING
        obs.record_startup_recovery_duration(
            time.perf_counter() - started,
            database_system=self._database_system,
        )
        obs.set_gauge_sample(GAUGE_OWNED_CONVERSATIONS, len(self._fences))
        obs.set_gauge_sample(GAUGE_WORKER_READY, 1.0 if self.ready_for_work else 0.0)

    async def begin_shutdown(self, deadline: float) -> None:
        """Mark draining, stop claims, and release undelivered command claims."""
        _ = deadline
        self._draining = True
        self._processor.begin_shutdown()
        if self._worker_id is not None:
            with contextlib.suppress(Exception):
                await self._persistence.mark_worker_draining(self._worker_id)
        await self._release_undelivered_claims()
        await self._terminalize_inflight_deliveries()

    async def _terminalize_inflight_deliveries(self) -> None:
        if self._worker_id is None:
            return
        for conversation_id, fence in list(self._fences.items()):
            try:
                if await self._runtime.split_sessions.continues(conversation_id):
                    # The harness runs in the split: the next process
                    # reattaches to the turn instead of finding it settled.
                    continue
                state = await self._persistence.get_worker_snapshot(conversation_id)
                candidates = sorted(
                    (
                        command
                        for command in state.commands.values()
                        if command.status
                        in {CommandStatus.DELIVERY_STARTED, CommandStatus.DELIVERED}
                        or (
                            command.status is CommandStatus.CLAIMED
                            and command.delivery_started_at is not None
                        )
                    ),
                    key=lambda command: (
                        0 if command.status is not CommandStatus.DELIVERED else 1,
                        command.created_at,
                    ),
                )
                if not candidates:
                    continue
                command = candidates[0]
                await self._apply_outcome_unknown(
                    state,
                    RecoveryDecision(
                        kind=RecoveryDecisionKind.OUTCOME_UNKNOWN,
                        action=RecoveryAction.OUTCOME_UNKNOWN,
                        reason_code=RecoveryReasonCode.DELIVERY_AMBIGUOUS,
                        observed_delivery_phase=(
                            ObservedDeliveryPhase.DELIVERED
                            if command.status is CommandStatus.DELIVERED
                            else ObservedDeliveryPhase.DELIVERY_STARTED
                        ),
                        command_id=command.id,
                        turn_id=(
                            state.active_turn.id
                            if state.active_turn is not None
                            and state.active_turn.command_id == command.id
                            else command.target_turn_id
                        ),
                    ),
                    fence=fence,
                    attempt_id=None,
                    trigger=RecoveryTrigger.SHUTDOWN,
                )
            except DomainError as exc:
                if exc.code is ErrorCode.STALE_OWNER:
                    await self._on_lost_lease(conversation_id)
                else:
                    logger.warning("shutdown_terminalization_failed code=%s", exc.code.value)
            except Exception:
                logger.warning(
                    "shutdown_terminalization_failed code=%s",
                    ErrorCode.INVALID_STATE.value,
                )

    async def finish_shutdown(self) -> None:
        """Stop heartbeat and release idle conversation/worker leases when clean."""
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await self._stop_recovery()
        self._heartbeat_healthy = False

        live = getattr(self._runtime, "_runtimes", {})
        cleanup_finished = len(live) == 0

        if cleanup_finished and self._worker_id is not None:
            for conversation_id, fence in list(self._fences.items()):
                with contextlib.suppress(Exception):
                    await self._persistence.release_conversation_lease(
                        conversation_id,
                        self._worker_id,
                        fence,
                    )
            self._forget_ownerships()
            with contextlib.suppress(Exception):
                await self._persistence.release_worker_lease(self._worker_id)
            self._lease_healthy = False

    async def _heartbeat_loop(self) -> None:
        """Renew this worker's leases every interval, taking a lost worker lease back.

        Recovery runs beside it (see :meth:`_ensure_recovery`), so a recovery
        longer than a lease never holds up the renewals that keep the leases
        it claims.
        """
        assert self._worker_id is not None
        interval = self._policy.lease_renewal_interval
        while True:
            try:
                if not self._lease_healthy and not self._draining:
                    # Raises while another worker holds the lease.
                    await self._persistence.acquire_worker_lease(
                        self._worker_id,
                        lease_duration=self._policy.lease_duration,
                    )
                    # Losing the lease let go of every runtime, so nothing here
                    # backs a conversation lease still held under this id
                    # (one claimed just before the loss outlives it). Renewing
                    # it would keep its turn from ever being recovered.
                    await self._persistence.expire_conversation_leases(self._worker_id)
                await self._persistence.renew_worker_lease(
                    self._worker_id,
                    lease_duration=self._policy.lease_duration,
                )
                self._lease_healthy = True
                self._heartbeat_healthy = True
                lost = await self._persistence.renew_owned_conversation_leases(
                    self._worker_id,
                    lease_duration=self._policy.lease_duration,
                )
                for item in lost:
                    await self._on_lost_lease(item.conversation_id)
                if not self._draining and self._phase is not WorkerPhase.STARTING:
                    self._ensure_recovery()
            except DomainError as exc:
                if exc.code is not ErrorCode.WORKER_LEASE_UNAVAILABLE:
                    logger.warning("worker heartbeat failed code=%s", exc.code.value)
                    self._heartbeat_healthy = False
                elif self._lease_healthy:
                    # Typically the host slept past the lease; keep retrying
                    # the acquisition instead of leaving the worker idle.
                    logger.error(
                        "worker lease lost worker_id=%s; claims stopped until it is reacquired",
                        self._worker_id,
                    )
                    await self._on_worker_lease_lost()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("worker heartbeat failed")
                self._heartbeat_healthy = False
            await asyncio.sleep(interval)

    def _ensure_recovery(self) -> None:
        """Start a takeover recovery unless one is still running."""
        if self._recovery_task is None or self._recovery_task.done():
            self._recovery_task = asyncio.create_task(
                self._recover_expired(),
                name=f"worker-recovery-{self._worker_id}",
            )

    async def _recover_expired(self) -> None:
        """Recover expired conversations; after a lost worker lease, then resume claims.

        A failed recovery is retried on the next heartbeat, and claims stopped
        by a lost lease stay stopped until one finishes. Losing the lease again
        cancels this task, so it never resumes claims without the lease.
        """
        try:
            await self._recover_until_empty(trigger=RecoveryTrigger.TAKEOVER)
        except Exception:
            logger.exception("takeover recovery failed")
            return
        if self._phase is not WorkerPhase.LEASE_LOST or self._draining:
            return
        # The lease was taken back and what expired meanwhile is recovered:
        # resume claims as startup does.
        self._phase = WorkerPhase.RUNNING
        self._processor.set_claims_enabled(True)
        logger.warning("worker lease reacquired worker_id=%s", self._worker_id)

    async def _stop_recovery(self) -> None:
        task, self._recovery_task = self._recovery_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _recover_until_empty(self, *, trigger: RecoveryTrigger) -> None:
        """Recover expired conversations until none remain or capacity is full.

        A split session waits only its detach grace for a proxy to reattach,
        and preparing a sandbox can take minutes (an image build) and replaces
        an outdated container. So every claimed conversation is first recovered
        as far as that goes without preparing a sandbox, all of a batch at
        once: turns still running on their split are reattached to, and
        whatever needs no runtime is settled. The remaining conversations wait
        and are recovered one by one once nothing is left to claim, or no
        capacity to claim more: each of them may need a runtime, so they count
        against capacity meanwhile. One that is parked then (its sandbox is
        not ready, say) keeps waiting, for the recovery the next heartbeat
        starts, and is tried once in each.

        A drain stops it without marking recovery complete.
        """
        assert self._worker_id is not None
        tried: set[UUID] = set()
        while not self._draining:
            claimable = True
            while not self._draining and (room := self._room_to_claim()) > 0:
                ownerships = await self._persistence.claim_expired_conversations(
                    self._worker_id,
                    room,
                    lease_duration=self._policy.lease_duration,
                    trigger=trigger.value,
                )
                if not ownerships:
                    claimable = False
                    break
                for ownership in ownerships:
                    self._remember_ownership(ownership)
                recovered = await asyncio.gather(
                    *(self._recover_without_sandbox(ownership, trigger) for ownership in ownerships)
                )
                for ownership, result in zip(ownerships, recovered, strict=True):
                    if result is not _Recovered.DONE:
                        self._waiting[ownership.conversation_id] = _Waiting(
                            ownership.fence, ownership.recovery_attempt_id
                        )
                    if result is _Recovered.PARKED:
                        tried.add(ownership.conversation_id)
            for conversation_id, waiting in list(self._waiting.items()):
                if self._draining:
                    return
                if conversation_id in tried or self._waiting.get(conversation_id) != waiting:
                    continue  # parked by this very recovery, or its lease was lost
                tried.add(conversation_id)
                recovered_now = await self._recover_owned(
                    conversation_id, waiting.fence, attempt_id=waiting.attempt_id, trigger=trigger
                )
                if recovered_now is _Recovered.DONE:
                    self._waiting.pop(conversation_id, None)
            if self._draining:
                return
            if not claimable:
                self._initial_recovery_complete = True
                return
            if self._room_to_claim() <= 0:
                # Conversations left to claim wait for a slot, as a new
                # command does. When parked conversations hold the slots, not
                # runtimes, that can last as long as the turns they wait
                # behind: the worker is ready for work meanwhile.
                if self._runtime_slots_used() < self._policy.max_runtimes:
                    self._initial_recovery_complete = True
                return

    def _remember_ownership(self, ownership: ConversationOwnership) -> None:
        self._fences[ownership.conversation_id] = ownership.fence
        self._processor.set_fence(ownership.conversation_id, ownership.fence)
        if ownership.recovery_attempt_id is not None:
            self._attempt_ids[ownership.conversation_id] = ownership.recovery_attempt_id

    def _forget_ownerships(self) -> None:
        self._fences.clear()
        self._attempt_ids.clear()
        self._waiting.clear()
        self._handoffs.clear()

    def _runtime_slots_used(self) -> int:
        live = getattr(self._runtime, "_runtimes", {})
        candidates = getattr(self._runtime, "_candidates", {})
        return len(live) + len(candidates)

    def _room_to_claim(self) -> int:
        """Runtime slots left for conversations still to claim; the ones whose
        recovery waits will each need one."""
        return max(0, self._policy.max_runtimes - self._runtime_slots_used() - len(self._waiting))

    async def _recover_without_sandbox(
        self, ownership: ConversationOwnership, trigger: RecoveryTrigger
    ) -> _Recovered:
        """Recover a conversation as far as that goes without preparing its
        sandbox: reattach to its turn, or apply a decision that needs no
        runtime. The first pass, which runs for a whole batch at once."""
        conversation_id, fence = ownership.conversation_id, ownership.fence
        attempt_id = ownership.recovery_attempt_id

        async def recover() -> _Recovered:
            state = await self._persistence.get_worker_snapshot(conversation_id)
            decision = self._classify_without_sandbox(state)
            if decision is None:
                return _Recovered.NEEDS_SANDBOX
            if decision.kind is RecoveryDecisionKind.REATTACH:
                return _AFTER_REATTACH[
                    await self._reattach(
                        state, decision, fence=fence, attempt_id=attempt_id, trigger=trigger
                    )
                ]
            await self._apply_decision(
                state, decision, fence=fence, attempt_id=attempt_id, trigger=trigger
            )
            return _Recovered.DONE

        return await self._pass(conversation_id, attempt_id, trigger, recover)

    async def _recover_owned(
        self,
        conversation_id: UUID,
        fence: int,
        *,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> _Recovered:
        """Recover one owned conversation, preparing its sandbox where its
        decision takes one; DONE, or PARKED for a later recovery to go on."""

        async def recover() -> _Recovered:
            state = await self._persistence.get_worker_snapshot(conversation_id)
            if self._runtime.get_runtime(conversation_id) is not None:
                self._handoffs.pop(conversation_id, None)
                decision = self._decision_beside_runtime(state)
            elif (handoff := self._handoffs.get(conversation_id)) is not None:
                decision = handoff
            else:
                decision = await self._classify(state)
                if decision.kind is RecoveryDecisionKind.REATTACH:
                    reattached = await self._reattach(
                        state, decision, fence=fence, attempt_id=attempt_id, trigger=trigger
                    )
                    if reattached is not Reattach.GIVEN_UP:
                        return _AFTER_REATTACH[reattached]
                    # The session is closed and its cursor cleared: decided
                    # again, as a conversation without a split session.
                    state = await self._persistence.get_worker_snapshot(conversation_id)
                    decision = await self._classify(state.model_copy(update={"split_stream": None}))
            state = await self._persistence.get_worker_snapshot(conversation_id)
            await self._apply_decision(
                state, decision, fence=fence, attempt_id=attempt_id, trigger=trigger
            )
            return _Recovered.DONE

        return await self._pass(conversation_id, attempt_id, trigger, recover)

    async def _pass(
        self,
        conversation_id: UUID,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
        recover: Callable[[], Awaitable[_Recovered]],
    ) -> _Recovered:
        """Run one pass of a conversation's recovery.

        What a pass that raises comes to is decided here, for every decision
        alike. A stale owner hands the conversation over. Any other start, or
        write, that was not attempted (:func:`not_attempted`) parks it:
        nothing was decided, so nothing is failed, rejected or settled on it.
        Everything else fails the recovery.
        """
        assert self._worker_id is not None
        obs = get_observability()
        with obs.start_span(
            SPAN_WORKER_RECOVERY,
            recovery_trigger=trigger,
            database_system=self._database_system,
            operation="recover_owned",
        ) as span:
            try:
                return await recover()
            except Exception as exc:
                if isinstance(exc, DomainError) and exc.code is ErrorCode.STALE_OWNER:
                    await self._on_lost_lease(conversation_id)
                    return _Recovered.DONE
                if isinstance(exc, DomainError) and not_attempted(exc):
                    logger.info(
                        "recovery_waits conversation=%s code=%s", conversation_id, exc.code.value
                    )
                    return _Recovered.PARKED
                logger.error(
                    "recovery_failed code=%s",
                    RecoveryReasonCode.WORKER_LOST.value,
                )
                obs.mark_span_error(span, ErrorCode.INVALID_STATE)
                obs.record_recovery(
                    trigger=trigger,
                    action=RecoveryAction.INVARIANT_FAILURE,
                    outcome=RecoveryResultCode.FAILED.value,
                    error_code=ErrorCode.INVALID_STATE,
                )
                if attempt_id is not None:
                    with contextlib.suppress(Exception):
                        await self._persistence.complete_recovery_attempt(
                            attempt_id,
                            result=RecoveryResultCode.FAILED.value,
                            reason_code=RecoveryReasonCode.WORKER_LOST.value,
                            completed_at=self._clock(),
                        )
                with contextlib.suppress(Exception):
                    await self._runtime.close(conversation_id, reason="recovery_failed")
                self._attempt_ids.pop(conversation_id, None)
                self._handoffs.pop(conversation_id, None)
                return _Recovered.DONE

    def _decision_beside_runtime(self, state: ConversationState) -> RecoveryDecision:
        """What is left to recover of a conversation that has a runtime again.

        A command started its session while its recovery waited, so recovery
        starts no second one. That session replaced the split session of a
        turn in flight (a split closes a binding's previous session before it
        starts another, and the committed cursor now names the new one), so
        the turn is settled as lost, not reattached to. Live work without a
        turn is the new session's.
        """
        decision = classify_conversation(
            state.model_copy(update={"split_stream": None}),
            now=self._clock(),
            supports_resume=True,
        )[0]
        if decision.kind is RecoveryDecisionKind.HANDOFF_FALLBACK and (
            state.active_turn is not None
            or any(a.status is ActivityStatus.RUNNING for a in state.activities.values())
        ):
            # What a handoff settles before it starts its session.
            return replace(
                decision,
                kind=RecoveryDecisionKind.OUTCOME_UNKNOWN,
                action=RecoveryAction.OUTCOME_UNKNOWN,
            )
        if decision.kind in {
            RecoveryDecisionKind.NATIVE_RESUME,
            RecoveryDecisionKind.HANDOFF_FALLBACK,
        }:
            return replace(
                decision,
                kind=RecoveryDecisionKind.NO_ACTION,
                action=RecoveryAction.NO_ACTION,
                reason_code=RecoveryReasonCode.NO_ACTION,
            )
        return decision

    def _decisions(self, state: ConversationState) -> tuple[RecoveryDecision, RecoveryDecision]:
        """The first recovery decision for ``state`` without and with resume support."""
        now = self._clock()
        unsupported, supported = (
            classify_conversation(state, now=now, supports_resume=supports_resume)[0]
            for supports_resume in (False, True)
        )
        return unsupported, supported

    async def _classify(self, state: ConversationState) -> RecoveryDecision:
        """The first recovery decision for ``state``.

        Probing prepares the conversation's sandbox, starting its containers
        when they are stopped, so it runs only when the answer can change the
        decision.
        """
        unsupported, supported = self._decisions(state)
        if unsupported == supported:
            return supported
        return supported if await self._probe_supports_resume(state) else unsupported

    def _classify_without_sandbox(self, state: ConversationState) -> RecoveryDecision | None:
        """The first recovery decision for ``state`` when neither making nor
        applying it prepares the conversation's sandbox, else None.

        A native resume and a handoff start a session, and a decision that
        depends on resume support needs the probe.
        """
        unsupported, supported = self._decisions(state)
        if unsupported != supported or supported.kind in {
            RecoveryDecisionKind.NATIVE_RESUME,
            RecoveryDecisionKind.HANDOFF_FALLBACK,
        }:
            return None
        return supported

    async def _probe_supports_resume(self, state: ConversationState) -> bool:
        if state.binding is None:
            return False
        try:
            launch = await self._runtime.prepare_launch_snapshot(state.binding.configuration)
        except DomainError as exc:
            if exc.code is not ErrorCode.SANDBOX_PREPARING:
                return False
            # The sandbox cannot answer yet: its image is being built, or it
            # is replaced once the sessions it still runs end. The session's
            # own launch says whether its harness resumes; reading "no" here
            # would abandon a native session that still resumes.
            recorded = state.binding.launch_snapshot
            return recorded is not None and bool(recorded.capabilities.supports_resume)
        except Exception:
            return False
        return bool(launch.capabilities.supports_resume)

    async def _record_decision(
        self,
        decision: RecoveryDecision,
        *,
        fence: int,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
        assert self._worker_id is not None
        if attempt_id is not None:
            await self._persistence.update_recovery_attempt(
                attempt_id,
                command_id=decision.command_id,
                turn_id=decision.turn_id,
                trigger=trigger.value,
                observed_delivery_phase=decision.observed_delivery_phase.value,
                action=decision.action.value,
                reason_code=decision.reason_code.value,
                worker_id=self._worker_id,
                fence=fence,
            )

    async def _apply_decision(
        self,
        state: ConversationState,
        decision: RecoveryDecision,
        *,
        fence: int,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
        """Apply any decision but a reattach, which :meth:`_reattach` tries."""
        kind = decision.kind
        assert kind is not RecoveryDecisionKind.REATTACH
        await self._record_decision(decision, fence=fence, attempt_id=attempt_id, trigger=trigger)
        if kind in {
            RecoveryDecisionKind.LEAVE_CLAIMABLE,
            RecoveryDecisionKind.RECLAIM,
            RecoveryDecisionKind.NO_ACTION,
        }:
            result = (
                RecoveryResultCode.SUCCESS.value
                if kind is RecoveryDecisionKind.RECLAIM
                else RecoveryResultCode.NO_ACTION.value
            )
            await self._complete_attempt(
                attempt_id,
                result=result,
                reason_code=decision.reason_code.value,
                trigger=trigger,
                action=decision.action,
            )
            return

        if kind in {
            RecoveryDecisionKind.OUTCOME_UNKNOWN,
            RecoveryDecisionKind.INVARIANT_FAILURE,
        }:
            await self._apply_outcome_unknown(
                state,
                decision,
                fence=fence,
                attempt_id=attempt_id,
                trigger=trigger,
            )
            return

        if kind is RecoveryDecisionKind.NATIVE_RESUME:
            ok = await self._apply_native_resume(
                state,
                decision,
                fence=fence,
                attempt_id=attempt_id,
                trigger=trigger,
            )
            if ok:
                return
            state = await self._persistence.get_worker_snapshot(state.conversation.id)

        # What is left is a handoff: the decision, or the fallback of a native
        # resume the harness rejected.
        await self._apply_handoff_fallback(
            state,
            decision,
            fence=fence,
            attempt_id=attempt_id,
            trigger=trigger,
        )

    async def _apply_outcome_unknown(
        self,
        state: ConversationState,
        decision: RecoveryDecision,
        *,
        fence: int,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
        assert self._worker_id is not None
        now = self._clock()
        reason = decision.reason_code
        settled = settle_outcome_unknown(state, decision, now=now, attempt_id=attempt_id)
        next_state = settled.state

        committed = await self._persistence.commit_recovery_batch(
            state.conversation.id,
            state.conversation.version,
            next_state,
            settled.events,
            settled.commands,
            interrupted_turn_id=settled.interrupted_turn_id,
            attempt_id=attempt_id,
            command_id=decision.command_id,
            turn_id=decision.turn_id,
            trigger=trigger.value,
            observed_delivery_phase=decision.observed_delivery_phase.value,
            action=decision.action.value,
            result=RecoveryResultCode.SUCCESS.value,
            reason_code=reason.value,
            completed_at=now,
            worker_id=self._worker_id,
            fence=fence,
        )

        await self._safe_publish(committed, state=next_state)
        get_observability().record_recovery(
            trigger=trigger,
            action=decision.action,
            outcome=RecoveryResultCode.SUCCESS.value,
        )

    async def _apply_native_resume(
        self,
        state: ConversationState,
        decision: RecoveryDecision,
        *,
        fence: int,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> bool:
        """Resume the conversation's native session; False when the harness
        rejected it, so the caller falls back to a handoff. A resume that was
        not attempted raises (see :meth:`_pass`)."""
        assert self._worker_id is not None
        binding = state.binding
        if binding is None or not binding.native_session_id:
            return False
        try:
            _, reason = await self._runtime.resume_for_recovery(
                state.conversation.id,
                state.conversation.owner_id,
                binding.configuration,
                binding.native_session_id,
                worker_id=self._worker_id,
                fence=fence,
                expected_binding_kind=binding.kind,
                previous_launch=binding.launch_snapshot,
            )
        except Exception as exc:
            if not_attempted(exc):
                raise
            logger.warning(
                "native_resume_failed conversation=%s", state.conversation.id, exc_info=True
            )
            return False
        await self._adopt_recovered_runtime(
            state.conversation.id, decision, reason, fence, attempt_id, trigger
        )
        return True

    async def _reattach(
        self,
        state: ConversationState,
        decision: RecoveryDecision,
        *,
        fence: int,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> Reattach:
        """Try to continue the turn in flight on the split session that
        outlived the conversation's previous owner."""
        assert self._worker_id is not None
        binding, cursor = state.binding, state.split_stream
        assert binding is not None and cursor is not None
        await self._record_decision(decision, fence=fence, attempt_id=attempt_id, trigger=trigger)
        reattached = await self._runtime.split_sessions.reattach(
            state.conversation.id,
            state.conversation.owner_id,
            binding.configuration,
            cursor,
            worker_id=self._worker_id,
            fence=fence,
        )
        if reattached is Reattach.ADOPTED:
            await self._adopt_recovered_runtime(
                state.conversation.id, decision, decision.reason_code, fence, attempt_id, trigger
            )
        return reattached

    async def _adopt_recovered_runtime(
        self,
        conversation_id: UUID,
        decision: RecoveryDecision,
        reason: RecoveryReasonCode,
        fence: int,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
        """Pump the runtime recovery installed and complete the attempt."""
        self._processor.set_fence(conversation_id, fence)
        self._processor.ensure_pump(conversation_id)
        await self._complete_attempt(
            attempt_id,
            result=RecoveryResultCode.SUCCESS.value,
            reason_code=reason.value,
            trigger=trigger,
            action=decision.action,
        )

    async def _apply_handoff_fallback(
        self,
        state: ConversationState,
        decision: RecoveryDecision,
        *,
        fence: int,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
        assert self._worker_id is not None
        # Terminalize unobservable work first when still live.
        if state.active_turn is not None or any(
            a.status is ActivityStatus.RUNNING for a in state.activities.values()
        ):
            await self._apply_outcome_unknown(
                state,
                RecoveryDecision(
                    kind=RecoveryDecisionKind.OUTCOME_UNKNOWN,
                    action=RecoveryAction.OUTCOME_UNKNOWN,
                    reason_code=RecoveryReasonCode.RECOVERY_FALLBACK,
                    observed_delivery_phase=decision.observed_delivery_phase,
                    command_id=decision.command_id,
                    turn_id=decision.turn_id,
                ),
                fence=fence,
                attempt_id=None,  # complete after fallback
                trigger=trigger,
            )
            state = await self._persistence.get_worker_snapshot(state.conversation.id)

        binding = state.binding
        if binding is None:
            await self._complete_attempt(
                attempt_id,
                result=RecoveryResultCode.FAILED.value,
                reason_code=RecoveryReasonCode.RECOVERY_FALLBACK.value,
                trigger=trigger,
                action=RecoveryAction.HANDOFF_FALLBACK,
            )
            return

        handoff = await self._persistence.read_retained_handoff(state.conversation.id)
        handoff_text = render_handoff(handoff)
        # Whatever was live is settled by now, so deciding again would find
        # nothing to do. A session start that is not attempted (its sandbox
        # is not ready) leaves the handoff as what the next pass goes on with.
        self._handoffs[state.conversation.id] = replace(
            decision,
            kind=RecoveryDecisionKind.HANDOFF_FALLBACK,
            action=RecoveryAction.HANDOFF_FALLBACK,
            reason_code=RecoveryReasonCode.RECOVERY_FALLBACK,
        )
        managed = await self._runtime.recovery_handoff_fallback(
            state.conversation.id,
            state.conversation.owner_id,
            binding.id,
            binding.configuration,
            handoff_text,
            worker_id=self._worker_id,
            fence=fence,
        )
        self._handoffs.pop(state.conversation.id, None)
        if managed is None:
            await self._complete_attempt(
                attempt_id,
                result=RecoveryResultCode.FAILED.value,
                reason_code=RecoveryReasonCode.RECOVERY_FALLBACK.value,
                trigger=trigger,
                action=RecoveryAction.HANDOFF_FALLBACK,
            )
            return

        # Commit session rotation under the fence, then promote when observation needed.
        state = await self._persistence.get_worker_snapshot(state.conversation.id)
        await self._persistence.commit_session_rotation(
            state.conversation.id,
            state.conversation.version,
            native_session_id=managed.session.native_session_id,
            session_model=managed.session.session_model,
            launch_snapshot=managed.launch,
            worker_id=self._worker_id,
            fence=fence,
        )
        await checkpoint(self._fault_callback, FaultPoint.AFTER_SESSION_ROTATION_COMMIT)
        needs_observation = (
            state.active_turn is not None
            or any(a.status is ActivityStatus.RUNNING for a in state.activities.values())
            or state.conversation.status.value in {"running", "waiting", "background_active"}
        )
        # After terminalization status may be idle; still promote if caller needed observation.
        # For idle recovery, close candidate while retaining durable resume identity.
        if needs_observation:
            await self._runtime.promote_candidate(state.conversation.id, binding.id)
            self._processor.set_fence(state.conversation.id, fence)
            self._processor.ensure_pump(state.conversation.id)
        else:
            await self._runtime.close_candidate(binding.id)
        await self._complete_attempt(
            attempt_id,
            result=RecoveryResultCode.SUCCESS.value,
            reason_code=RecoveryReasonCode.RECOVERY_FALLBACK.value,
            trigger=trigger,
            action=RecoveryAction.HANDOFF_FALLBACK,
        )

    async def _complete_attempt(
        self,
        attempt_id: UUID | None,
        *,
        result: str,
        reason_code: str,
        trigger: RecoveryTrigger,
        action: RecoveryAction,
    ) -> None:
        get_observability().record_recovery(
            trigger=trigger,
            action=action,
            outcome=result,
        )
        if attempt_id is None:
            return
        with contextlib.suppress(Exception):
            await self._persistence.complete_recovery_attempt(
                attempt_id,
                result=result,
                reason_code=reason_code,
                completed_at=self._clock(),
            )

    async def _release_undelivered_claims(self) -> None:
        if self._worker_id is None:
            return
        for conversation_id, fence in list(self._fences.items()):
            try:
                state = await self._persistence.get_worker_snapshot(conversation_id)
            except Exception:
                continue
            released: list[Command] = []
            commands = dict(state.commands)
            for command in state.commands.values():
                if (
                    command.status is CommandStatus.CLAIMED
                    and command.worker_id == self._worker_id
                    and command.delivery_started_at is None
                ):
                    updated = command.model_copy(
                        update={
                            "status": CommandStatus.ACCEPTED,
                            "worker_id": None,
                            "lease_expires_at": None,
                        }
                    )
                    commands[updated.id] = updated
                    released.append(updated)
            if not released:
                continue
            with contextlib.suppress(Exception):
                await self._persistence.commit_turn_batch(
                    conversation_id,
                    state.conversation.version,
                    state.model_copy(update={"commands": commands}),
                    (),
                    tuple(released),
                    worker_id=self._worker_id,
                    fence=fence,
                )

    async def _on_lost_lease(self, conversation_id: UUID) -> None:
        self._fences.pop(conversation_id, None)
        self._attempt_ids.pop(conversation_id, None)
        self._waiting.pop(conversation_id, None)
        self._handoffs.pop(conversation_id, None)
        # A turn in flight stays on its split for whoever holds the lease
        # next, this worker included; nothing is written without it.
        await self._processor.let_go(conversation_id, reason="lease_lost")

    async def _on_worker_lease_lost(self) -> None:
        """Stop everything this worker runs under the lease it no longer holds.

        Fences go first, so no pump or delivery writes, or reads a stream that
        is about to be let go. Turns in flight keep running on their splits:
        their runtimes are detached, not closed, and recovery reattaches to
        them once the lease is taken back (or another worker does). Every
        other runtime is closed.
        """
        self._lease_healthy = False
        self._heartbeat_healthy = False
        self._phase = WorkerPhase.LEASE_LOST
        self._initial_recovery_complete = False
        self._processor.set_claims_enabled(False)
        await self._stop_recovery()
        self._forget_ownerships()
        await self._processor.let_go_of_all()
        with contextlib.suppress(Exception):
            await self._runtime.split_sessions.detach_continuing()
        with contextlib.suppress(Exception):
            await self._runtime.close_all(deadline=time.monotonic() + self._policy.shutdown_budget)

    async def _safe_publish(
        self,
        events: object,
        *,
        state: ConversationState | None = None,
    ) -> None:
        if not events:
            return
        get_observability().observe_committed_events(events, state=state)  # type: ignore[arg-type]
        try:
            await self._publisher.publish(events)  # type: ignore[arg-type]
        except Exception:
            logger.exception("publisher failed after recovery commit")
