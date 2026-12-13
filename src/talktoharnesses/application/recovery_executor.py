"""Recovery action executor extracted from WorkerCoordinator."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from talktoharnesses.application._helpers import safe_publish
from talktoharnesses.application.command_processor import CommandProcessor
from talktoharnesses.application.faults import FaultCallback, FaultPoint, checkpoint
from talktoharnesses.application.handoff import render_handoff
from talktoharnesses.application.observability import get_observability
from talktoharnesses.application.persistence import Persistence
from talktoharnesses.application.persistence_types import WorkerFence
from talktoharnesses.application.publisher import CommittedEventPublisher
from talktoharnesses.application.recovery import (
    RecoveryDecision,
    RecoveryDecisionKind,
    settle_outcome_unknown,
)
from talktoharnesses.domain.enums import (
    ActivityStatus,
    RecoveryAction,
    RecoveryReasonCode,
    RecoveryResultCode,
    RecoveryTrigger,
)
from talktoharnesses.domain.errors import not_attempted
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.runtime.manager import RuntimeManager
from talktoharnesses.runtime.split_sessions import Reattach

logger = logging.getLogger(__name__)


class RecoveryExecutor:
    """Executes classified ``RecoveryDecision`` outcomes under a coordinator's fence."""

    def __init__(
        self,
        *,
        persistence: Persistence,
        runtime_manager: RuntimeManager,
        publisher: CommittedEventPublisher,
        command_processor: CommandProcessor,
        clock: Callable[[], datetime],
        fault_callback: FaultCallback = None,
    ) -> None:
        self._persistence = persistence
        self._runtime = runtime_manager
        self._publisher = publisher
        self._processor = command_processor
        self._clock = clock
        self._fault_callback = fault_callback
        self._pending_handoffs: dict[UUID, RecoveryDecision] = {}

    def pending_handoff(self, conversation_id: UUID) -> RecoveryDecision | None:
        """Return a deferred handoff decision parked when the sandbox was not ready."""
        return self._pending_handoffs.get(conversation_id)

    def clear_pending_handoff(self, conversation_id: UUID) -> None:
        """Drop any deferred handoff decision recorded for ``conversation_id``."""
        self._pending_handoffs.pop(conversation_id, None)

    def clear_all_pending_handoffs(self) -> None:
        """Drop all deferred handoff decisions (e.g. on worker lease loss or shutdown)."""
        self._pending_handoffs.clear()

    async def record_decision(
        self,
        decision: RecoveryDecision,
        *,
        lease: WorkerFence,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
        if attempt_id is not None:
            await self._persistence.update_recovery_attempt(
                attempt_id,
                command_id=decision.command_id,
                turn_id=decision.turn_id,
                trigger=trigger.value,
                observed_delivery_phase=decision.observed_delivery_phase.value,
                action=decision.action.value,
                reason_code=decision.reason_code.value,
                worker_id=lease.worker_id,
                fence=lease.fence,
            )

    async def apply_decision(
        self,
        state: ConversationState,
        decision: RecoveryDecision,
        *,
        lease: WorkerFence,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
        """Apply any concrete decision other than a reattach (handled by ``reattach``)."""
        await self.record_decision(decision, lease=lease, attempt_id=attempt_id, trigger=trigger)
        match decision.kind:
            case RecoveryDecisionKind.NO_ACTION | RecoveryDecisionKind.LEAVE_CLAIMABLE:
                await self.complete_attempt(
                    attempt_id,
                    result=RecoveryResultCode.NO_ACTION.value,
                    reason_code=decision.reason_code.value,
                    trigger=trigger,
                    action=decision.action,
                )
            case RecoveryDecisionKind.RECLAIM:
                await self.complete_attempt(
                    attempt_id,
                    result=RecoveryResultCode.SUCCESS.value,
                    reason_code=decision.reason_code.value,
                    trigger=trigger,
                    action=decision.action,
                )
            case RecoveryDecisionKind.OUTCOME_UNKNOWN | RecoveryDecisionKind.INVARIANT_FAILURE:
                await self.apply_outcome_unknown(
                    state,
                    decision,
                    lease=lease,
                    attempt_id=attempt_id,
                    trigger=trigger,
                )
            case RecoveryDecisionKind.NATIVE_RESUME:
                ok = await self.apply_native_resume(
                    state,
                    decision,
                    lease=lease,
                    attempt_id=attempt_id,
                    trigger=trigger,
                )
                if ok:
                    return
                state = await self._persistence.get_worker_snapshot(state.conversation.id)
                await self.apply_handoff_fallback(
                    state,
                    RecoveryDecision(
                        kind=RecoveryDecisionKind.HANDOFF_FALLBACK,
                        action=RecoveryAction.HANDOFF_FALLBACK,
                        reason_code=RecoveryReasonCode.RECOVERY_FALLBACK,
                        observed_delivery_phase=decision.observed_delivery_phase,
                        command_id=decision.command_id,
                        turn_id=decision.turn_id,
                    ),
                    lease=lease,
                    attempt_id=attempt_id,
                    trigger=trigger,
                )
            case RecoveryDecisionKind.HANDOFF_FALLBACK:
                await self.apply_handoff_fallback(
                    state,
                    decision,
                    lease=lease,
                    attempt_id=attempt_id,
                    trigger=trigger,
                )
            case RecoveryDecisionKind.REATTACH:  # pragma: no cover - dispatched via reattach
                raise AssertionError("REATTACH decision must be dispatched via reattach")

    async def apply_outcome_unknown(
        self,
        state: ConversationState,
        decision: RecoveryDecision,
        *,
        lease: WorkerFence,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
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
            worker_id=lease.worker_id,
            fence=lease.fence,
        )

        await safe_publish(
            self._publisher,
            committed,
            state=next_state,
            context="recovery commit",
        )
        get_observability().record_recovery(
            trigger=trigger,
            action=decision.action,
            outcome=RecoveryResultCode.SUCCESS.value,
        )

    async def apply_native_resume(
        self,
        state: ConversationState,
        decision: RecoveryDecision,
        *,
        lease: WorkerFence,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> bool:
        """Resume the conversation's native session; False when the harness
        rejected it, so the caller falls back to a handoff. A resume that was
        not attempted raises."""
        binding = state.binding
        if binding is None or not binding.native_session_id:
            return False
        try:
            _, reason = await self._runtime.resume_for_recovery(
                state.conversation.id,
                state.conversation.owner_id,
                binding.configuration,
                binding.native_session_id,
                worker_id=lease.worker_id,
                fence=lease.fence,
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
        await self.adopt_recovered_runtime(
            state.conversation.id, decision, reason, lease, attempt_id, trigger
        )
        return True

    async def reattach(
        self,
        state: ConversationState,
        decision: RecoveryDecision,
        *,
        lease: WorkerFence,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> Reattach:
        """Try to continue the turn in flight on the split session that
        outlived the conversation's previous owner."""
        target = decision.reattach_target
        assert target is not None
        await self.record_decision(decision, lease=lease, attempt_id=attempt_id, trigger=trigger)
        reattached = await self._runtime.split_sessions.reattach(
            state.conversation.id,
            state.conversation.owner_id,
            target.binding.configuration,
            target.cursor,
            worker_id=lease.worker_id,
            fence=lease.fence,
        )
        if reattached is Reattach.ADOPTED:
            await self.adopt_recovered_runtime(
                state.conversation.id, decision, decision.reason_code, lease, attempt_id, trigger
            )
        return reattached

    async def adopt_recovered_runtime(
        self,
        conversation_id: UUID,
        decision: RecoveryDecision,
        reason: RecoveryReasonCode,
        lease: WorkerFence,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
        """Pump the runtime recovery installed and complete the attempt."""
        self._processor.set_fence(conversation_id, lease.fence)
        self._processor.ensure_pump(conversation_id)
        await self.complete_attempt(
            attempt_id,
            result=RecoveryResultCode.SUCCESS.value,
            reason_code=reason.value,
            trigger=trigger,
            action=decision.action,
        )

    async def apply_handoff_fallback(
        self,
        state: ConversationState,
        decision: RecoveryDecision,
        *,
        lease: WorkerFence,
        attempt_id: UUID | None,
        trigger: RecoveryTrigger,
    ) -> None:
        conversation_id = state.conversation.id
        # Terminalize unobservable work first when still live.
        if state.active_turn is not None or any(
            a.status is ActivityStatus.RUNNING for a in state.activities.values()
        ):
            await self.apply_outcome_unknown(
                state,
                RecoveryDecision(
                    kind=RecoveryDecisionKind.OUTCOME_UNKNOWN,
                    action=RecoveryAction.OUTCOME_UNKNOWN,
                    reason_code=RecoveryReasonCode.RECOVERY_FALLBACK,
                    observed_delivery_phase=decision.observed_delivery_phase,
                    command_id=decision.command_id,
                    turn_id=decision.turn_id,
                ),
                lease=lease,
                attempt_id=None,  # complete after fallback
                trigger=trigger,
            )
            state = await self._persistence.get_worker_snapshot(conversation_id)

        binding = state.binding
        if binding is None:
            await self.complete_attempt(
                attempt_id,
                result=RecoveryResultCode.FAILED.value,
                reason_code=RecoveryReasonCode.RECOVERY_FALLBACK.value,
                trigger=trigger,
                action=RecoveryAction.HANDOFF_FALLBACK,
            )
            return

        handoff = await self._persistence.read_retained_handoff(conversation_id)
        handoff_text = render_handoff(handoff)
        # Whatever was live is settled by now, so deciding again would find
        # nothing to do. A session start that is not attempted (its sandbox
        # is not ready) leaves the handoff as what the next pass goes on with.
        self._pending_handoffs[conversation_id] = decision
        fallback = await self._runtime.recovery_handoff_fallback(
            conversation_id,
            state.conversation.owner_id,
            binding.id,
            binding.configuration,
            handoff_text,
            worker_id=lease.worker_id,
            fence=lease.fence,
        )
        self._pending_handoffs.pop(conversation_id, None)
        if fallback is None:
            await self.complete_attempt(
                attempt_id,
                result=RecoveryResultCode.FAILED.value,
                reason_code=RecoveryReasonCode.RECOVERY_FALLBACK.value,
                trigger=trigger,
                action=RecoveryAction.HANDOFF_FALLBACK,
            )
            return
        managed, seed_usage = fallback

        # Commit session rotation under the fence, then promote when observation needed.
        state = await self._persistence.get_worker_snapshot(conversation_id)
        await self._persistence.commit_session_rotation(
            conversation_id,
            state.conversation.version,
            native_session_id=managed.session.native_session_id,
            session_model=managed.session.session_model,
            launch_snapshot=managed.launch,
            session_usage=seed_usage,
            worker_id=lease.worker_id,
            fence=lease.fence,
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
            await self._runtime.promote_candidate(conversation_id, binding.id)
            self._processor.set_fence(conversation_id, lease.fence)
            self._processor.ensure_pump(conversation_id)
        else:
            await self._runtime.close_candidate(binding.id)
        await self.complete_attempt(
            attempt_id,
            result=RecoveryResultCode.SUCCESS.value,
            reason_code=RecoveryReasonCode.RECOVERY_FALLBACK.value,
            trigger=trigger,
            action=RecoveryAction.HANDOFF_FALLBACK,
        )

    async def complete_attempt(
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
