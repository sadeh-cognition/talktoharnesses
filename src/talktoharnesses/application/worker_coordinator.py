"""Worker lease, fencing, heartbeat, and deterministic recovery (Phase 9 WP2)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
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
    ConcreteRecoveryPlan,
    HandoffFallbackPlan,
    NativeResumePlan,
    NeedsResumeProbePlan,
    NoActionPlan,
    OutcomeUnknownPlan,
    ReattachPlan,
    ReclaimPlan,
    RecoveryDecision,
    delivery_ambiguous,
    plan_conversation,
    settle_outcome_unknown,
)
from talktoharnesses.domain.enums import (
    ActivityStatus,
    CommandStatus,
    ErrorCode,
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


@dataclass(frozen=True, slots=True)
class _Waiting:
    """An owned conversation whose recovery is not done: the ownership it
    goes on under."""

    fence: int
    attempt_id: UUID | None


@dataclass(slots=True)
class _OwnedConversation:
    """Single normalized ownership & recovery slot for one conversation."""

    fence: int
    attempt_id: UUID | None = None
    waiting: bool = False
    pending_handoff: HandoffFallbackPlan | None = None

    def waiting_token(self) -> _Waiting:
        return _Waiting(self.fence, self.attempt_id)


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


@dataclass(frozen=True, slots=True)
class _WorkerLifecycle:
    """Explicit lifecycle state machine for ``WorkerCoordinator``."""

    phase: WorkerPhase = WorkerPhase.STARTING
    initial_recovery_complete: bool = False
    draining: bool = False
    lease_healthy: bool = False
    heartbeat_healthy: bool = False

    def started(self) -> _WorkerLifecycle:
        return _WorkerLifecycle(
            phase=WorkerPhase.STARTING,
            initial_recovery_complete=False,
            draining=False,
            lease_healthy=True,
            heartbeat_healthy=True,
        )

    def initial_recovery_finished(self) -> _WorkerLifecycle:
        return _WorkerLifecycle(
            phase=WorkerPhase.RUNNING if self.phase is WorkerPhase.STARTING else self.phase,
            initial_recovery_complete=self.initial_recovery_complete,
            draining=self.draining,
            lease_healthy=self.lease_healthy,
            heartbeat_healthy=self.heartbeat_healthy,
        )

    def mark_recovery_complete(self) -> _WorkerLifecycle:
        return _WorkerLifecycle(
            phase=self.phase,
            initial_recovery_complete=True,
            draining=self.draining,
            lease_healthy=self.lease_healthy,
            heartbeat_healthy=self.heartbeat_healthy,
        )

    def heartbeat_ok(self) -> _WorkerLifecycle:
        return _WorkerLifecycle(
            phase=self.phase,
            initial_recovery_complete=self.initial_recovery_complete,
            draining=self.draining,
            lease_healthy=True,
            heartbeat_healthy=True,
        )

    def heartbeat_failed(self) -> _WorkerLifecycle:
        return _WorkerLifecycle(
            phase=self.phase,
            initial_recovery_complete=self.initial_recovery_complete,
            draining=self.draining,
            lease_healthy=self.lease_healthy,
            heartbeat_healthy=False,
        )

    def lease_lost(self) -> _WorkerLifecycle:
        return _WorkerLifecycle(
            phase=WorkerPhase.LEASE_LOST,
            initial_recovery_complete=False,
            draining=self.draining,
            lease_healthy=False,
            heartbeat_healthy=False,
        )

    def takeover_completed(self) -> _WorkerLifecycle:
        return _WorkerLifecycle(
            phase=WorkerPhase.RUNNING,
            initial_recovery_complete=self.initial_recovery_complete,
            draining=self.draining,
            lease_healthy=self.lease_healthy,
            heartbeat_healthy=self.heartbeat_healthy,
        )

    def begin_drain(self) -> _WorkerLifecycle:
        return _WorkerLifecycle(
            phase=self.phase,
            initial_recovery_complete=self.initial_recovery_complete,
            draining=True,
            lease_healthy=self.lease_healthy,
            heartbeat_healthy=self.heartbeat_healthy,
        )

    def shutdown_finished(self, *, released_lease: bool) -> _WorkerLifecycle:
        return _WorkerLifecycle(
            phase=self.phase,
            initial_recovery_complete=self.initial_recovery_complete,
            draining=self.draining,
            lease_healthy=False if released_lease else self.lease_healthy,
            heartbeat_healthy=False,
        )

    def claims_healthy(self, *, processor_healthy: bool) -> bool:
        return self.phase is not WorkerPhase.LEASE_LOST and processor_healthy

    def ready_for_work(self, *, processor_healthy: bool) -> bool:
        return (
            self.initial_recovery_complete
            and not self.draining
            and self.lease_healthy
            and self.heartbeat_healthy
            and self.claims_healthy(processor_healthy=processor_healthy)
        )

    def readiness_snapshot(self, *, processor_healthy: bool) -> dict[str, bool]:
        claims_ok = self.claims_healthy(processor_healthy=processor_healthy)
        return {
            "worker_lease": self.lease_healthy,
            "heartbeat": self.heartbeat_healthy,
            "recovery_complete": self.initial_recovery_complete,
            "draining": self.draining,
            "claims_healthy": claims_ok,
            "ready_for_work": self.ready_for_work(processor_healthy=processor_healthy),
        }


def _detect_database_system() -> DatabaseSystem:
    try:
        from django.db import connection

        if connection.vendor == "postgresql":
            return "postgresql"
    except Exception:
        pass
    return "sqlite"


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
        self._owned: dict[UUID, _OwnedConversation] = {}
        self._heartbeat_task: asyncio.Task[None] | None = None
        # Takeover recovery runs beside the heartbeat, never on it.
        self._recovery_task: asyncio.Task[None] | None = None
        self._lifecycle = _WorkerLifecycle()

    @property
    def worker_id(self) -> str | None:
        return self._worker_id

    @property
    def owned_fences(self) -> dict[UUID, int]:
        return {cid: slot.fence for cid, slot in self._owned.items()}

    @property
    def waiting_conversations(self) -> dict[UUID, _Waiting]:
        return {cid: slot.waiting_token() for cid, slot in self._owned.items() if slot.waiting}

    @property
    def initial_recovery_complete(self) -> bool:
        return self._lifecycle.initial_recovery_complete

    @property
    def draining(self) -> bool:
        return self._lifecycle.draining

    @property
    def heartbeat_healthy(self) -> bool:
        return self._lifecycle.heartbeat_healthy

    @property
    def claims_healthy(self) -> bool:
        return self._lifecycle.claims_healthy(processor_healthy=self._processor.claim_loop_healthy)

    @property
    def ready_for_work(self) -> bool:
        return self._lifecycle.ready_for_work(processor_healthy=self._processor.claim_loop_healthy)

    def readiness_snapshot(self) -> dict[str, bool]:
        return self._lifecycle.readiness_snapshot(
            processor_healthy=self._processor.claim_loop_healthy
        )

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
        if not self._owned:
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
        self._lifecycle = self._lifecycle.started()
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
        already_owned = self.owned_fences
        await self._recover_until_empty(trigger=RecoveryTrigger.STARTUP)
        # Also inspect conversations already owned (e.g. renewed after acquire),
        # unless a runtime serves them here.
        for conversation_id, fence in already_owned.items():
            slot = self._owned.get(conversation_id)
            if (
                slot is None
                or slot.fence != fence
                or slot.attempt_id is not None
                or slot.waiting
                or self._runtime.get_runtime(conversation_id) is not None
            ):
                continue
            attempt = await self._persistence.get_open_recovery_attempt(
                conversation_id,
                self._worker_id,
                fence,
            )
            if attempt is not None:
                slot.attempt_id = attempt.id
            recovered = await self._recover_owned(
                conversation_id,
                fence,
                attempt_id=slot.attempt_id,
                trigger=RecoveryTrigger.STARTUP,
            )
            if recovered is _Recovered.PARKED and conversation_id in self._owned:
                self._owned[conversation_id].waiting = True
        # A lease lost meanwhile keeps its phase: that takeover resumes claims.
        self._lifecycle = self._lifecycle.initial_recovery_finished()
        obs.record_startup_recovery_duration(
            time.perf_counter() - started,
            database_system=self._database_system,
        )
        obs.set_gauge_sample(GAUGE_OWNED_CONVERSATIONS, len(self._owned))
        obs.set_gauge_sample(GAUGE_WORKER_READY, 1.0 if self.ready_for_work else 0.0)

    async def begin_shutdown(self, deadline: float) -> None:
        """Mark draining, stop claims, and release undelivered command claims."""
        _ = deadline
        self._lifecycle = self._lifecycle.begin_drain()
        self._processor.begin_shutdown()
        if self._worker_id is not None:
            with contextlib.suppress(Exception):
                await self._persistence.mark_worker_draining(self._worker_id)
        await self._release_undelivered_claims()
        await self._terminalize_inflight_deliveries()

    async def _active_fenced_conversations(self) -> list[tuple[UUID, int]]:
        """Fenced conversations currently holding a claimed or in-flight command."""
        if self._worker_id is None or not self._owned:
            return []
        try:
            active_ids = await self._persistence.list_conversations_with_active_commands(
                list(self._owned)
            )
        except Exception:
            active_ids = set(self._owned)
        return [
            (conversation_id, slot.fence)
            for conversation_id, slot in list(self._owned.items())
            if conversation_id in active_ids
        ]

    async def _terminalize_inflight_deliveries(self) -> None:
        for conversation_id, fence in await self._active_fenced_conversations():
            try:
                state = await self._persistence.get_worker_snapshot(conversation_id)
                if await self._runtime.split_sessions.continues(conversation_id, state=state):
                    # The harness runs in the split: the next process
                    # reattaches to the turn instead of finding it settled.
                    continue
                candidates = sorted(
                    (
                        command
                        for command in state.commands.values()
                        if command.is_ambiguous_delivery()
                        or command.status is CommandStatus.DELIVERED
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
                    delivery_ambiguous(command, state),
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

        live = getattr(self._runtime, "_runtimes", {})
        cleanup_finished = len(live) == 0

        released_lease = False
        if cleanup_finished and self._worker_id is not None:
            if self._owned:
                with contextlib.suppress(Exception):
                    await self._persistence.release_conversation_leases(
                        self.owned_fences,
                        self._worker_id,
                    )
            self._forget_ownerships()
            with contextlib.suppress(Exception):
                await self._persistence.release_worker_lease(self._worker_id)
            released_lease = True
        self._lifecycle = self._lifecycle.shutdown_finished(released_lease=released_lease)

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
                if not self._lifecycle.lease_healthy and not self._lifecycle.draining:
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
                self._lifecycle = self._lifecycle.heartbeat_ok()
                lost = await self._persistence.renew_owned_conversation_leases(
                    self._worker_id,
                    lease_duration=self._policy.lease_duration,
                )
                for item in lost:
                    await self._on_lost_lease(item.conversation_id)
                if (
                    not self._lifecycle.draining
                    and self._lifecycle.phase is not WorkerPhase.STARTING
                ):
                    self._ensure_recovery()
            except DomainError as exc:
                if exc.code is not ErrorCode.WORKER_LEASE_UNAVAILABLE:
                    logger.warning("worker heartbeat failed code=%s", exc.code.value)
                    self._lifecycle = self._lifecycle.heartbeat_failed()
                elif self._lifecycle.lease_healthy:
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
                self._lifecycle = self._lifecycle.heartbeat_failed()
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
        if self._lifecycle.phase is not WorkerPhase.LEASE_LOST or self._lifecycle.draining:
            return
        # The lease was taken back and what expired meanwhile is recovered:
        # resume claims as startup does.
        self._lifecycle = self._lifecycle.takeover_completed()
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
        while not self._lifecycle.draining:
            claimable = True
            while not self._lifecycle.draining and (room := self._room_to_claim()) > 0:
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
                    slot = self._owned.get(ownership.conversation_id)
                    if result is not _Recovered.DONE and slot is not None:
                        slot.waiting = True
                    if result is _Recovered.PARKED:
                        tried.add(ownership.conversation_id)
            waiting_snapshot = [
                (cid, slot.waiting_token()) for cid, slot in self._owned.items() if slot.waiting
            ]
            for conversation_id, waiting in waiting_snapshot:
                if self._lifecycle.draining:
                    return
                current_slot = self._owned.get(conversation_id)
                if (
                    conversation_id in tried
                    or current_slot is None
                    or not current_slot.waiting
                    or current_slot.waiting_token() != waiting
                ):
                    continue  # parked by this very recovery, or its lease was lost
                tried.add(conversation_id)
                recovered_now = await self._recover_owned(
                    conversation_id, waiting.fence, attempt_id=waiting.attempt_id, trigger=trigger
                )
                if recovered_now is _Recovered.DONE:
                    slot = self._owned.get(conversation_id)
                    if slot is not None:
                        slot.waiting = False
            if self._lifecycle.draining:
                return
            if not claimable:
                self._lifecycle = self._lifecycle.mark_recovery_complete()
                return
            if self._room_to_claim() <= 0:
                # Conversations left to claim wait for a slot, as a new
                # command does. When parked conversations hold the slots, not
                # runtimes, that can last as long as the turns they wait
                # behind: the worker is ready for work meanwhile.
                if self._runtime_slots_used() < self._policy.max_runtimes:
                    self._lifecycle = self._lifecycle.mark_recovery_complete()
                return

    def _remember_ownership(self, ownership: ConversationOwnership) -> None:
        self._owned[ownership.conversation_id] = _OwnedConversation(
            fence=ownership.fence,
            attempt_id=ownership.recovery_attempt_id,
        )
        self._processor.set_fence(ownership.conversation_id, ownership.fence)

    def _forget_ownerships(self) -> None:
        self._owned.clear()

    def _runtime_slots_used(self) -> int:
        live = getattr(self._runtime, "_runtimes", {})
        candidates = getattr(self._runtime, "_candidates", {})
        return len(live) + len(candidates)

    def _waiting_count(self) -> int:
        return sum(1 for slot in self._owned.values() if slot.waiting)

    def _room_to_claim(self) -> int:
        """Runtime slots left for conversations still to claim; the ones whose
        recovery waits will each need one."""
        return max(
            0, self._policy.max_runtimes - self._runtime_slots_used() - self._waiting_count()
        )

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
            plan = plan_conversation(state, now=self._clock())
            if isinstance(plan, NeedsResumeProbePlan) or plan.needs_sandbox:
                return _Recovered.NEEDS_SANDBOX
            if isinstance(plan, ReattachPlan):
                return _AFTER_REATTACH[
                    await self._reattach(
                        state, plan, fence=fence, attempt_id=attempt_id, trigger=trigger
                    )
                ]
            await self._apply_plan(state, plan, fence=fence, attempt_id=attempt_id, trigger=trigger)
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
            probed = False
            slot = self._owned.get(conversation_id)
            plan: ConcreteRecoveryPlan
            if self._runtime.get_runtime(conversation_id) is not None:
                if slot is not None:
                    slot.pending_handoff = None
                plan = self._plan_beside_runtime(state)
            elif slot is not None and slot.pending_handoff is not None:
                plan = slot.pending_handoff
            else:
                plan, probed = await self._resolve_plan(state)
                if isinstance(plan, ReattachPlan):
                    reattached = await self._reattach(
                        state, plan, fence=fence, attempt_id=attempt_id, trigger=trigger
                    )
                    if reattached is not Reattach.GIVEN_UP:
                        return _AFTER_REATTACH[reattached]
                    # The session is closed and its cursor cleared: decided
                    # again, as a conversation without a split session.
                    state = await self._persistence.get_worker_snapshot(conversation_id)
                    plan, probed = await self._resolve_plan(
                        state.model_copy(update={"split_stream": None})
                    )
            if probed:
                state = await self._persistence.get_worker_snapshot(conversation_id)
            await self._apply_plan(state, plan, fence=fence, attempt_id=attempt_id, trigger=trigger)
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
                slot = self._owned.get(conversation_id)
                if slot is not None:
                    slot.attempt_id = None
                    slot.pending_handoff = None
                return _Recovered.DONE

    def _plan_beside_runtime(self, state: ConversationState) -> ConcreteRecoveryPlan:
        """What is left to recover of a conversation that has a runtime again."""
        raw = plan_conversation(
            state.model_copy(update={"split_stream": None}),
            now=self._clock(),
        )
        plan = raw.resolve(supports_resume=True) if isinstance(raw, NeedsResumeProbePlan) else raw
        if isinstance(plan, HandoffFallbackPlan) and (
            state.active_turn is not None
            or any(a.status is ActivityStatus.RUNNING for a in state.activities.values())
        ):
            return OutcomeUnknownPlan(
                reason_code=plan.reason_code,
                observed_delivery_phase=plan.observed_delivery_phase,
                command_id=plan.command_id,
                turn_id=plan.turn_id,
            )
        if isinstance(plan, (NativeResumePlan, HandoffFallbackPlan)):
            return NoActionPlan(
                observed_delivery_phase=plan.observed_delivery_phase,
                command_id=plan.command_id,
                turn_id=plan.turn_id,
            )
        return plan

    async def _resolve_plan(self, state: ConversationState) -> tuple[ConcreteRecoveryPlan, bool]:
        """Resolve ``plan_conversation`` in one pass, probing only on ``NeedsResumeProbePlan``."""
        plan = plan_conversation(state, now=self._clock())
        if isinstance(plan, NeedsResumeProbePlan):
            return plan.resolve(supports_resume=await self._probe_supports_resume(state)), True
        return plan, False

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

    async def _apply_plan(
        self,
        state: ConversationState,
        plan: ConcreteRecoveryPlan,
        *,
        fence: int,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
        """Apply any concrete plan other than a reattach (handled by ``_reattach``)."""
        decision = plan.to_decision()
        await self._record_decision(decision, fence=fence, attempt_id=attempt_id, trigger=trigger)
        match plan:
            case NoActionPlan():
                await self._complete_attempt(
                    attempt_id,
                    result=RecoveryResultCode.NO_ACTION.value,
                    reason_code=plan.reason_code.value,
                    trigger=trigger,
                    action=plan.action,
                )
            case ReclaimPlan():
                await self._complete_attempt(
                    attempt_id,
                    result=RecoveryResultCode.SUCCESS.value,
                    reason_code=plan.reason_code.value,
                    trigger=trigger,
                    action=plan.action,
                )
            case OutcomeUnknownPlan():
                await self._apply_outcome_unknown(
                    state,
                    decision,
                    fence=fence,
                    attempt_id=attempt_id,
                    trigger=trigger,
                )
            case NativeResumePlan():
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
                await self._apply_handoff_fallback(
                    state,
                    HandoffFallbackPlan(
                        observed_delivery_phase=plan.observed_delivery_phase,
                        command_id=plan.command_id,
                        turn_id=plan.turn_id,
                    ),
                    fence=fence,
                    attempt_id=attempt_id,
                    trigger=trigger,
                )
            case HandoffFallbackPlan():
                await self._apply_handoff_fallback(
                    state,
                    plan,
                    fence=fence,
                    attempt_id=attempt_id,
                    trigger=trigger,
                )
            case ReattachPlan():  # pragma: no cover - dispatched via _reattach
                raise AssertionError("ReattachPlan must be dispatched via _reattach")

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
        plan: ReattachPlan,
        *,
        fence: int,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> Reattach:
        """Try to continue the turn in flight on the split session that
        outlived the conversation's previous owner."""
        assert self._worker_id is not None
        decision = plan.to_decision()
        await self._record_decision(decision, fence=fence, attempt_id=attempt_id, trigger=trigger)
        reattached = await self._runtime.split_sessions.reattach(
            state.conversation.id,
            state.conversation.owner_id,
            plan.binding.configuration,
            plan.cursor,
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
        plan: HandoffFallbackPlan,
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
                OutcomeUnknownPlan(
                    reason_code=RecoveryReasonCode.RECOVERY_FALLBACK,
                    observed_delivery_phase=plan.observed_delivery_phase,
                    command_id=plan.command_id,
                    turn_id=plan.turn_id,
                ).to_decision(),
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
        slot = self._owned.get(state.conversation.id)
        if slot is not None:
            slot.pending_handoff = plan
        fallback = await self._runtime.recovery_handoff_fallback(
            state.conversation.id,
            state.conversation.owner_id,
            binding.id,
            binding.configuration,
            handoff_text,
            worker_id=self._worker_id,
            fence=fence,
        )
        if slot is not None:
            slot.pending_handoff = None
        if fallback is None:
            await self._complete_attempt(
                attempt_id,
                result=RecoveryResultCode.FAILED.value,
                reason_code=RecoveryReasonCode.RECOVERY_FALLBACK.value,
                trigger=trigger,
                action=RecoveryAction.HANDOFF_FALLBACK,
            )
            return
        managed, seed_usage = fallback

        # Commit session rotation under the fence, then promote when observation needed.
        state = await self._persistence.get_worker_snapshot(state.conversation.id)
        await self._persistence.commit_session_rotation(
            state.conversation.id,
            state.conversation.version,
            native_session_id=managed.session.native_session_id,
            session_model=managed.session.session_model,
            launch_snapshot=managed.launch,
            session_usage=seed_usage,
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
        for conversation_id, fence in await self._active_fenced_conversations():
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
                    updated = command.release_to_accepted()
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
        self._owned.pop(conversation_id, None)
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
        self._lifecycle = self._lifecycle.lease_lost()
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
