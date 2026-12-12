"""Pure durable-state recovery classifier (Phase 9), and what settling a
conversation's unobservable work commits.

Adapters and repositories must not reimplement this table. The coordinator and
tests share these results.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from talktoharnesses.domain.enums import (
    CommandKind,
    CommandStatus,
    ObservedDeliveryPhase,
    RecoveryAction,
    RecoveryReasonCode,
    TurnStatus,
)
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import (
    Command,
    ConversationHarnessBinding,
    SplitStreamCursor,
)
from talktoharnesses.domain.transitions import (
    ConversationState,
    fail_running_activities,
    fail_switch,
    has_live_work,
    mark_outcome_unknown,
)


class RecoveryDecisionKind(StrEnum):
    LEAVE_CLAIMABLE = "leave_claimable"
    RECLAIM = "reclaim"
    OUTCOME_UNKNOWN = "outcome_unknown"
    NATIVE_RESUME = "native_resume"
    REATTACH = "reattach"
    HANDOFF_FALLBACK = "handoff_fallback"
    INVARIANT_FAILURE = "invariant_failure"
    NO_ACTION = "no_action"


@dataclass(frozen=True, slots=True)
class RecoveryDecision:
    """Classifier output for one command (or conversation with no command)."""

    kind: RecoveryDecisionKind
    action: RecoveryAction
    reason_code: RecoveryReasonCode
    observed_delivery_phase: ObservedDeliveryPhase
    command_id: UUID | None = None
    turn_id: UUID | None = None


_STATUS_TO_PHASE: dict[CommandStatus, ObservedDeliveryPhase] = {
    CommandStatus.ACCEPTED: ObservedDeliveryPhase.ACCEPTED,
    CommandStatus.CLAIMED: ObservedDeliveryPhase.CLAIMED,
    CommandStatus.DELIVERY_STARTED: ObservedDeliveryPhase.DELIVERY_STARTED,
    CommandStatus.DELIVERED: ObservedDeliveryPhase.DELIVERED,
    CommandStatus.SETTLED: ObservedDeliveryPhase.SETTLED,
    CommandStatus.COALESCED: ObservedDeliveryPhase.COALESCED,
    CommandStatus.OUTCOME_UNKNOWN: ObservedDeliveryPhase.OUTCOME_UNKNOWN,
}


def _phase_for(command: Command) -> ObservedDeliveryPhase:
    return _STATUS_TO_PHASE.get(command.status, ObservedDeliveryPhase.NONE)


@dataclass(frozen=True, slots=True)
class NoActionPlan:
    observed_delivery_phase: ObservedDeliveryPhase
    command_id: UUID | None = None
    turn_id: UUID | None = None
    leave_claimable: bool = False

    @property
    def action(self) -> RecoveryAction:
        return RecoveryAction.NO_ACTION

    @property
    def reason_code(self) -> RecoveryReasonCode:
        return RecoveryReasonCode.NO_ACTION

    @property
    def needs_sandbox(self) -> bool:
        return False

    def to_decision(self) -> RecoveryDecision:
        return RecoveryDecision(
            kind=(
                RecoveryDecisionKind.LEAVE_CLAIMABLE
                if self.leave_claimable
                else RecoveryDecisionKind.NO_ACTION
            ),
            action=self.action,
            reason_code=self.reason_code,
            observed_delivery_phase=self.observed_delivery_phase,
            command_id=self.command_id,
            turn_id=self.turn_id,
        )


@dataclass(frozen=True, slots=True)
class ReclaimPlan:
    observed_delivery_phase: ObservedDeliveryPhase
    command_id: UUID | None = None
    turn_id: UUID | None = None

    @property
    def action(self) -> RecoveryAction:
        return RecoveryAction.RECLAIM

    @property
    def reason_code(self) -> RecoveryReasonCode:
        return RecoveryReasonCode.WORKER_LOST

    @property
    def needs_sandbox(self) -> bool:
        return False

    def to_decision(self) -> RecoveryDecision:
        return RecoveryDecision(
            kind=RecoveryDecisionKind.RECLAIM,
            action=self.action,
            reason_code=self.reason_code,
            observed_delivery_phase=self.observed_delivery_phase,
            command_id=self.command_id,
            turn_id=self.turn_id,
        )


@dataclass(frozen=True, slots=True)
class OutcomeUnknownPlan:
    reason_code: RecoveryReasonCode
    observed_delivery_phase: ObservedDeliveryPhase
    command_id: UUID | None = None
    turn_id: UUID | None = None
    invariant_failure: bool = False

    @property
    def action(self) -> RecoveryAction:
        return (
            RecoveryAction.INVARIANT_FAILURE
            if self.invariant_failure
            else RecoveryAction.OUTCOME_UNKNOWN
        )

    @property
    def needs_sandbox(self) -> bool:
        return False

    def to_decision(self) -> RecoveryDecision:
        return RecoveryDecision(
            kind=(
                RecoveryDecisionKind.INVARIANT_FAILURE
                if self.invariant_failure
                else RecoveryDecisionKind.OUTCOME_UNKNOWN
            ),
            action=self.action,
            reason_code=self.reason_code,
            observed_delivery_phase=self.observed_delivery_phase,
            command_id=self.command_id,
            turn_id=self.turn_id,
        )


@dataclass(frozen=True, slots=True)
class ReattachPlan:
    binding: ConversationHarnessBinding
    cursor: SplitStreamCursor
    observed_delivery_phase: ObservedDeliveryPhase
    command_id: UUID | None = None
    turn_id: UUID | None = None

    @property
    def action(self) -> RecoveryAction:
        return RecoveryAction.REATTACH

    @property
    def reason_code(self) -> RecoveryReasonCode:
        return RecoveryReasonCode.SESSION_REATTACHED

    @property
    def needs_sandbox(self) -> bool:
        return False

    def to_decision(self) -> RecoveryDecision:
        return RecoveryDecision(
            kind=RecoveryDecisionKind.REATTACH,
            action=self.action,
            reason_code=self.reason_code,
            observed_delivery_phase=self.observed_delivery_phase,
            command_id=self.command_id,
            turn_id=self.turn_id,
        )


@dataclass(frozen=True, slots=True)
class NativeResumePlan:
    observed_delivery_phase: ObservedDeliveryPhase
    command_id: UUID | None = None
    turn_id: UUID | None = None

    @property
    def action(self) -> RecoveryAction:
        return RecoveryAction.NATIVE_RESUME

    @property
    def reason_code(self) -> RecoveryReasonCode:
        return RecoveryReasonCode.UNCHANGED_LAUNCH

    @property
    def needs_sandbox(self) -> bool:
        return True

    def to_decision(self) -> RecoveryDecision:
        return RecoveryDecision(
            kind=RecoveryDecisionKind.NATIVE_RESUME,
            action=self.action,
            reason_code=self.reason_code,
            observed_delivery_phase=self.observed_delivery_phase,
            command_id=self.command_id,
            turn_id=self.turn_id,
        )


@dataclass(frozen=True, slots=True)
class HandoffFallbackPlan:
    observed_delivery_phase: ObservedDeliveryPhase
    command_id: UUID | None = None
    turn_id: UUID | None = None

    @property
    def action(self) -> RecoveryAction:
        return RecoveryAction.HANDOFF_FALLBACK

    @property
    def reason_code(self) -> RecoveryReasonCode:
        return RecoveryReasonCode.RECOVERY_FALLBACK

    @property
    def needs_sandbox(self) -> bool:
        return True

    def to_decision(self) -> RecoveryDecision:
        return RecoveryDecision(
            kind=RecoveryDecisionKind.HANDOFF_FALLBACK,
            action=self.action,
            reason_code=self.reason_code,
            observed_delivery_phase=self.observed_delivery_phase,
            command_id=self.command_id,
            turn_id=self.turn_id,
        )


ConcreteRecoveryPlan = (
    NoActionPlan
    | ReclaimPlan
    | OutcomeUnknownPlan
    | ReattachPlan
    | NativeResumePlan
    | HandoffFallbackPlan
)


@dataclass(frozen=True, slots=True)
class NeedsResumeProbePlan:
    """The concrete recovery plan depends on whether the harness supports resume."""

    if_supported: ConcreteRecoveryPlan
    if_unsupported: ConcreteRecoveryPlan

    def resolve(self, *, supports_resume: bool) -> ConcreteRecoveryPlan:
        return self.if_supported if supports_resume else self.if_unsupported


RecoveryPlan = ConcreteRecoveryPlan | NeedsResumeProbePlan


def _reattach_target(
    state: ConversationState,
) -> tuple[ConversationHarnessBinding, SplitStreamCursor] | None:
    cursor = state.split_stream
    binding = state.binding
    if cursor is not None and binding is not None and cursor.binding_id == binding.id:
        return binding, cursor
    return None


def _binding_can_resume(state: ConversationState) -> bool:
    binding = state.binding
    return (
        binding is not None
        and bool(binding.native_session_id)
        and not binding.requires_session_recreation
    )


def _plan_live_work(
    state: ConversationState,
    *,
    phase: ObservedDeliveryPhase,
    command_id: UUID | None,
    turn_id: UUID | None,
) -> RecoveryPlan:
    if turn_needs_interrupt_messages(state, turn_id):
        target = _reattach_target(state)
        if target is not None:
            binding, cursor = target
            return ReattachPlan(
                binding=binding,
                cursor=cursor,
                observed_delivery_phase=phase,
                command_id=command_id,
                turn_id=turn_id,
            )
        fallback = HandoffFallbackPlan(
            observed_delivery_phase=phase,
            command_id=command_id,
            turn_id=turn_id,
        )
        if _binding_can_resume(state):
            return NeedsResumeProbePlan(
                if_supported=OutcomeUnknownPlan(
                    reason_code=RecoveryReasonCode.TURN_LOST_ON_RESTART,
                    observed_delivery_phase=phase,
                    command_id=command_id,
                    turn_id=turn_id,
                ),
                if_unsupported=fallback,
            )
        return fallback
    fallback = HandoffFallbackPlan(
        observed_delivery_phase=phase,
        command_id=command_id,
        turn_id=turn_id,
    )
    if _binding_can_resume(state):
        return NeedsResumeProbePlan(
            if_supported=NativeResumePlan(
                observed_delivery_phase=phase,
                command_id=command_id,
                turn_id=turn_id,
            ),
            if_unsupported=fallback,
        )
    return fallback


def _plan_command(
    command: Command,
    state: ConversationState,
    *,
    now: datetime,
) -> RecoveryPlan:
    phase = _phase_for(command)
    turn_id = turn_of_command(command, state)

    if command.is_terminal():
        return NoActionPlan(
            observed_delivery_phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )
    if command.status is CommandStatus.ACCEPTED:
        return NoActionPlan(
            observed_delivery_phase=phase,
            command_id=command.id,
            turn_id=turn_id,
            leave_claimable=True,
        )
    if (
        command.status is CommandStatus.CLAIMED
        and command.delivery_started_at is None
        and (command.lease_expires_at is None or command.lease_expires_at < now)
    ):
        return ReclaimPlan(
            observed_delivery_phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )
    if command.is_ambiguous_delivery():
        return OutcomeUnknownPlan(
            reason_code=RecoveryReasonCode.DELIVERY_AMBIGUOUS,
            observed_delivery_phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )
    if command.status is CommandStatus.DELIVERED:
        if not has_live_work(state):
            return OutcomeUnknownPlan(
                reason_code=RecoveryReasonCode.INVARIANT_FAILURE,
                observed_delivery_phase=phase,
                command_id=command.id,
                turn_id=turn_id,
                invariant_failure=True,
            )
        return _plan_live_work(
            state,
            phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )
    if command.status is CommandStatus.CLAIMED:
        return NoActionPlan(
            observed_delivery_phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )
    return OutcomeUnknownPlan(
        reason_code=RecoveryReasonCode.INVARIANT_FAILURE,
        observed_delivery_phase=phase,
        command_id=command.id,
        turn_id=turn_id,
        invariant_failure=True,
    )


def plan_conversation(state: ConversationState, *, now: datetime) -> RecoveryPlan:
    """Compute the primary recovery plan for ``state`` in one pass.

    Returns a ``NeedsResumeProbePlan`` only when knowing ``supports_resume``
    actually changes the outcome; callers avoid double classification.
    """
    interesting = [
        c
        for c in state.commands.values()
        if c.status not in {CommandStatus.SETTLED, CommandStatus.COALESCED}
        or c.status is CommandStatus.OUTCOME_UNKNOWN
    ]
    interesting.sort(
        key=lambda c: (
            0
            if c.is_ambiguous_delivery()
            else 1
            if state.active_turn is not None and state.active_turn.command_id == c.id
            else 2
            if c.status is CommandStatus.DELIVERED
            else 3,
            c.created_at,
        )
    )
    if interesting:
        return _plan_command(interesting[0], state, now=now)
    if has_live_work(state):
        return _plan_live_work(
            state,
            phase=ObservedDeliveryPhase.NONE,
            command_id=None,
            turn_id=state.active_turn.id if state.active_turn else None,
        )
    return NoActionPlan(observed_delivery_phase=ObservedDeliveryPhase.NONE)


def turn_of_command(command: Command, state: ConversationState) -> UUID | None:
    if state.active_turn is not None and state.active_turn.command_id == command.id:
        return state.active_turn.id
    return command.target_turn_id


def delivery_ambiguous(command: Command, state: ConversationState) -> RecoveryDecision:
    """Settle ``command`` as outcome unknown: its delivery started, and nothing
    can tell whether the harness holds it (see :func:`settle_outcome_unknown`)."""
    return RecoveryDecision(
        kind=RecoveryDecisionKind.OUTCOME_UNKNOWN,
        action=RecoveryAction.OUTCOME_UNKNOWN,
        reason_code=RecoveryReasonCode.DELIVERY_AMBIGUOUS,
        observed_delivery_phase=(
            ObservedDeliveryPhase.DELIVERED
            if command.status is CommandStatus.DELIVERED
            else ObservedDeliveryPhase.DELIVERY_STARTED
        ),
        command_id=command.id,
        turn_id=turn_of_command(command, state),
    )


def classify_command(
    command: Command,
    state: ConversationState,
    *,
    now: datetime,
    supports_resume: bool,
) -> RecoveryDecision:
    """Classify recovery for one durable command against conversation state."""
    plan = _plan_command(command, state, now=now)
    concrete = (
        plan.resolve(supports_resume=supports_resume)
        if isinstance(plan, NeedsResumeProbePlan)
        else plan
    )
    return concrete.to_decision()


def classify_conversation(
    state: ConversationState,
    *,
    now: datetime,
    supports_resume: bool,
) -> tuple[RecoveryDecision, ...]:
    """Classify every non-terminal or in-flight command plus live-work fallback."""
    decisions: list[RecoveryDecision] = []
    interesting = [
        c
        for c in state.commands.values()
        if c.status not in {CommandStatus.SETTLED, CommandStatus.COALESCED}
        or c.status is CommandStatus.OUTCOME_UNKNOWN
    ]
    # Ambiguous secondary commands terminalize the whole conversation before
    # a delivered root command is allowed to resume it.
    interesting.sort(
        key=lambda c: (
            0
            if c.is_ambiguous_delivery()
            else 1
            if state.active_turn is not None and state.active_turn.command_id == c.id
            else 2
            if c.status is CommandStatus.DELIVERED
            else 3,
            c.created_at,
        )
    )
    seen: set[UUID] = set()
    for command in interesting:
        if command.id in seen:
            continue
        seen.add(command.id)
        decisions.append(classify_command(command, state, now=now, supports_resume=supports_resume))

    if not decisions:
        plan = plan_conversation(state, now=now)
        concrete = (
            plan.resolve(supports_resume=supports_resume)
            if isinstance(plan, NeedsResumeProbePlan)
            else plan
        )
        decisions.append(concrete.to_decision())
    return tuple(decisions)


def turn_continues_on_split(state: ConversationState, *, now: datetime) -> bool:
    """Whether recovery would reattach to the conversation's split session.

    A proxy shutting down leaves such a turn running on its split instead of
    settling it, and the process that starts next reattaches. Reattaching never
    depends on resume support, so no probe is needed to tell.
    """
    return isinstance(plan_conversation(state, now=now), ReattachPlan)


def is_switch_command(command: Command | None) -> bool:
    return command is not None and command.kind is CommandKind.SWITCH_HARNESS


def turn_needs_interrupt_messages(state: ConversationState, turn_id: UUID | None) -> bool:
    """True when an active/waiting turn may have incomplete assistant messages."""
    if turn_id is None:
        return False
    turn = state.active_turn
    if turn is None or turn.id != turn_id:
        return False
    return turn.status in {TurnStatus.RUNNING, TurnStatus.WAITING, TurnStatus.QUEUED}


@dataclass(frozen=True, slots=True)
class OutcomeUnknownBatch:
    """What settling a conversation's unobservable work commits."""

    state: ConversationState
    events: tuple[ConversationEvent, ...]
    commands: tuple[Command, ...]
    interrupted_turn_id: UUID | None


def settle_outcome_unknown(
    state: ConversationState,
    decision: RecoveryDecision,
    *,
    now: datetime,
    attempt_id: UUID | None,
) -> OutcomeUnknownBatch:
    """Settle what ``decision`` found unobservable: a switch in flight fails,
    and otherwise the active turn, the running activities and every delivery
    whose native outcome is unknown end as outcome unknown."""
    command = state.commands.get(decision.command_id) if decision.command_id is not None else None
    reason = decision.reason_code
    events = ()
    commands: list[Command] = []
    next_state = state
    interrupted_turn_id: UUID | None = None

    if is_switch_command(command):
        assert command is not None
        failed = fail_switch(
            state,
            now=now,
            message=reason.value,
            error_code=reason.value,
        )
        marked = command.mark_outcome_unknown(recovery_attempt_id=attempt_id)
        cmds = dict(failed.state.commands)
        cmds[marked.id] = marked
        next_state = failed.state.model_copy(update={"commands": cmds})
        events = failed.events
        commands = [marked]
    else:
        if state.active_turn is not None:
            ou = mark_outcome_unknown(
                state,
                now=now,
                delivery_phase=decision.observed_delivery_phase.value,
                message=reason.value,
            )
            next_state = ou.state
            events = ou.events
        activities = fail_running_activities(next_state, now=now, summary="worker_lost")
        next_state = activities.state
        events = tuple(events) + activities.events

        if command is not None:
            marked = next_state.commands.get(command.id, command).mark_outcome_unknown(
                recovery_attempt_id=attempt_id
            )
            cmds = dict(next_state.commands)
            cmds[marked.id] = marked
            next_state = next_state.model_copy(update={"commands": cmds})
            commands.append(marked)

        # A conversation-level ambiguous transition fences every delivery
        # whose native outcome is unknown, including the delivered root.
        for current in next_state.commands.values():
            if current.is_ambiguous_delivery() and current.id not in {item.id for item in commands}:
                marked = current.mark_outcome_unknown(recovery_attempt_id=attempt_id)
                commands.append(marked)
                updated_commands = dict(next_state.commands)
                updated_commands[marked.id] = marked
                next_state = next_state.model_copy(update={"commands": updated_commands})

        # Collect any other commands flipped by mark_outcome_unknown and stamp
        # their recovery attempt id.
        for cmd in next_state.commands.values():
            if cmd.status is CommandStatus.OUTCOME_UNKNOWN and cmd.id not in {
                c.id for c in commands
            }:
                stamped = cmd.mark_outcome_unknown(recovery_attempt_id=attempt_id)
                commands.append(stamped)
                updated_commands = dict(next_state.commands)
                updated_commands[stamped.id] = stamped
                next_state = next_state.model_copy(update={"commands": updated_commands})

        interrupted_turn_id = (
            decision.turn_id
            if (
                turn_needs_interrupt_messages(state, decision.turn_id)
                and decision.turn_id is not None
            )
            else None
        )
    return OutcomeUnknownBatch(next_state, tuple(events), tuple(commands), interrupted_turn_id)
