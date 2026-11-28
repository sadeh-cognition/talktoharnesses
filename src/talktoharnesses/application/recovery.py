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
    ActivityStatus,
    CommandKind,
    CommandStatus,
    ConversationStatus,
    ObservedDeliveryPhase,
    RecoveryAction,
    RecoveryReasonCode,
    TurnStatus,
)
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import Command
from talktoharnesses.domain.transitions import (
    ConversationState,
    fail_running_activities,
    fail_switch,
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


def _phase_for(command: Command) -> ObservedDeliveryPhase:
    status = command.status
    if status is CommandStatus.ACCEPTED:
        return ObservedDeliveryPhase.ACCEPTED
    if status is CommandStatus.CLAIMED:
        return ObservedDeliveryPhase.CLAIMED
    if status is CommandStatus.DELIVERY_STARTED:
        return ObservedDeliveryPhase.DELIVERY_STARTED
    if status is CommandStatus.DELIVERED:
        return ObservedDeliveryPhase.DELIVERED
    if status is CommandStatus.SETTLED:
        return ObservedDeliveryPhase.SETTLED
    if status is CommandStatus.COALESCED:
        return ObservedDeliveryPhase.COALESCED
    if status is CommandStatus.OUTCOME_UNKNOWN:
        return ObservedDeliveryPhase.OUTCOME_UNKNOWN
    return ObservedDeliveryPhase.NONE


def _has_live_work(state: ConversationState) -> bool:
    if state.active_turn is not None:
        return True
    if state.queued_turn is not None:
        return True
    if any(a.status is ActivityStatus.RUNNING for a in state.activities.values()):
        return True
    return state.conversation.status in {
        ConversationStatus.RUNNING,
        ConversationStatus.WAITING,
        ConversationStatus.BACKGROUND_ACTIVE,
    }


def _resumable_native(state: ConversationState, *, supports_resume: bool) -> bool:
    binding = state.binding
    if binding is None:
        return False
    if not supports_resume:
        return False
    if not binding.native_session_id:
        return False
    return not binding.requires_session_recreation


def _reattachable(state: ConversationState) -> bool:
    """A split cursor for the current binding exists, so the turn may still run."""
    cursor = state.split_stream
    binding = state.binding
    return cursor is not None and binding is not None and cursor.binding_id == binding.id


def _continue_live_work(
    state: ConversationState,
    *,
    supports_resume: bool,
    phase: ObservedDeliveryPhase,
    command_id: UUID | None,
    turn_id: UUID | None,
) -> RecoveryDecision:
    """How recovery continues the live work a lost worker left behind.

    A turn in flight survives only on the split session that outlived the
    proxy: a native resume opens a fresh split session, which never runs it,
    so without a reattach the turn is settled as lost.
    """

    def decide(
        kind: RecoveryDecisionKind, action: RecoveryAction, reason: RecoveryReasonCode
    ) -> RecoveryDecision:
        return RecoveryDecision(
            kind=kind,
            action=action,
            reason_code=reason,
            observed_delivery_phase=phase,
            command_id=command_id,
            turn_id=turn_id,
        )

    resumable = _resumable_native(state, supports_resume=supports_resume)
    if turn_needs_interrupt_messages(state, turn_id):
        if _reattachable(state):
            return decide(
                RecoveryDecisionKind.REATTACH,
                RecoveryAction.REATTACH,
                RecoveryReasonCode.SESSION_REATTACHED,
            )
        if resumable:
            return decide(
                RecoveryDecisionKind.OUTCOME_UNKNOWN,
                RecoveryAction.OUTCOME_UNKNOWN,
                RecoveryReasonCode.TURN_LOST_ON_RESTART,
            )
    elif resumable:
        return decide(
            RecoveryDecisionKind.NATIVE_RESUME,
            RecoveryAction.NATIVE_RESUME,
            RecoveryReasonCode.UNCHANGED_LAUNCH,
        )
    return decide(
        RecoveryDecisionKind.HANDOFF_FALLBACK,
        RecoveryAction.HANDOFF_FALLBACK,
        RecoveryReasonCode.RECOVERY_FALLBACK,
    )


def _ambiguous_delivery(command: Command) -> bool:
    if command.status is CommandStatus.DELIVERY_STARTED:
        return True
    return command.status is CommandStatus.CLAIMED and command.delivery_started_at is not None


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
    phase = _phase_for(command)
    turn_id = turn_of_command(command, state)

    if command.status in {
        CommandStatus.SETTLED,
        CommandStatus.COALESCED,
        CommandStatus.OUTCOME_UNKNOWN,
    }:
        return RecoveryDecision(
            kind=RecoveryDecisionKind.NO_ACTION,
            action=RecoveryAction.NO_ACTION,
            reason_code=RecoveryReasonCode.NO_ACTION,
            observed_delivery_phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )

    if command.status is CommandStatus.ACCEPTED:
        return RecoveryDecision(
            kind=RecoveryDecisionKind.LEAVE_CLAIMABLE,
            action=RecoveryAction.NO_ACTION,
            reason_code=RecoveryReasonCode.NO_ACTION,
            observed_delivery_phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )

    if (
        command.status is CommandStatus.CLAIMED
        and command.delivery_started_at is None
        and (command.lease_expires_at is None or command.lease_expires_at < now)
    ):
        return RecoveryDecision(
            kind=RecoveryDecisionKind.RECLAIM,
            action=RecoveryAction.RECLAIM,
            reason_code=RecoveryReasonCode.WORKER_LOST,
            observed_delivery_phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )

    if _ambiguous_delivery(command):
        return RecoveryDecision(
            kind=RecoveryDecisionKind.OUTCOME_UNKNOWN,
            action=RecoveryAction.OUTCOME_UNKNOWN,
            reason_code=RecoveryReasonCode.DELIVERY_AMBIGUOUS,
            observed_delivery_phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )

    if command.status is CommandStatus.DELIVERED:
        live = _has_live_work(state)
        if not live:
            return RecoveryDecision(
                kind=RecoveryDecisionKind.INVARIANT_FAILURE,
                action=RecoveryAction.INVARIANT_FAILURE,
                reason_code=RecoveryReasonCode.INVARIANT_FAILURE,
                observed_delivery_phase=phase,
                command_id=command.id,
                turn_id=turn_id,
            )
        return _continue_live_work(
            state,
            supports_resume=supports_resume,
            phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )

    # Non-expired claimed without delivery marker: still owned; leave alone.
    if command.status is CommandStatus.CLAIMED:
        return RecoveryDecision(
            kind=RecoveryDecisionKind.NO_ACTION,
            action=RecoveryAction.NO_ACTION,
            reason_code=RecoveryReasonCode.NO_ACTION,
            observed_delivery_phase=phase,
            command_id=command.id,
            turn_id=turn_id,
        )

    return RecoveryDecision(
        kind=RecoveryDecisionKind.INVARIANT_FAILURE,
        action=RecoveryAction.INVARIANT_FAILURE,
        reason_code=RecoveryReasonCode.INVARIANT_FAILURE,
        observed_delivery_phase=phase,
        command_id=command.id,
        turn_id=turn_id,
    )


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
        if c.status
        not in {
            CommandStatus.SETTLED,
            CommandStatus.COALESCED,
        }
        or (
            c.status is CommandStatus.OUTCOME_UNKNOWN
            # still report no_action when inspected
        )
    ]
    # Ambiguous secondary commands terminalize the whole conversation before
    # a delivered root command is allowed to resume it.
    interesting.sort(
        key=lambda c: (
            0
            if _ambiguous_delivery(c)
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

    if not decisions and _has_live_work(state):
        # Live conversation without a claimable command still needs inspection.
        decisions.append(
            _continue_live_work(
                state,
                supports_resume=supports_resume,
                phase=ObservedDeliveryPhase.NONE,
                command_id=None,
                turn_id=state.active_turn.id if state.active_turn else None,
            )
        )
    elif not decisions:
        decisions.append(
            RecoveryDecision(
                kind=RecoveryDecisionKind.NO_ACTION,
                action=RecoveryAction.NO_ACTION,
                reason_code=RecoveryReasonCode.NO_ACTION,
                observed_delivery_phase=ObservedDeliveryPhase.NONE,
            )
        )
    return tuple(decisions)


def turn_continues_on_split(state: ConversationState, *, now: datetime) -> bool:
    """Whether recovery would reattach to the conversation's split session.

    A proxy shutting down leaves such a turn running on its split instead of
    settling it, and the process that starts next reattaches. Reattaching never
    depends on resume support, so no probe is needed to tell.
    """
    return (
        classify_conversation(state, now=now, supports_resume=True)[0].kind
        is RecoveryDecisionKind.REATTACH
    )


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
        marked = command.model_copy(
            update={
                "status": CommandStatus.OUTCOME_UNKNOWN,
                "recovery_attempt_id": attempt_id,
                "worker_id": None,
                "lease_expires_at": None,
            }
        )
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
            marked = next_state.commands.get(command.id, command).model_copy(
                update={
                    "status": CommandStatus.OUTCOME_UNKNOWN,
                    "recovery_attempt_id": attempt_id,
                    "worker_id": None,
                    "lease_expires_at": None,
                }
            )
            cmds = dict(next_state.commands)
            cmds[marked.id] = marked
            next_state = next_state.model_copy(update={"commands": cmds})
            commands.append(marked)

        # A conversation-level ambiguous transition fences every delivery
        # whose native outcome is unknown, including the delivered root.
        for current in next_state.commands.values():
            if (
                current.status is CommandStatus.DELIVERY_STARTED
                or (
                    current.status is CommandStatus.CLAIMED
                    and current.delivery_started_at is not None
                )
            ) and current.id not in {item.id for item in commands}:
                marked = current.model_copy(
                    update={
                        "status": CommandStatus.OUTCOME_UNKNOWN,
                        "recovery_attempt_id": attempt_id,
                        "worker_id": None,
                        "lease_expires_at": None,
                    }
                )
                commands.append(marked)
                updated_commands = dict(next_state.commands)
                updated_commands[marked.id] = marked
                next_state = next_state.model_copy(update={"commands": updated_commands})

        # Collect any other commands flipped by mark_outcome_unknown.
        for cmd in next_state.commands.values():
            if cmd.status is CommandStatus.OUTCOME_UNKNOWN and cmd.id not in {
                c.id for c in commands
            }:
                commands.append(
                    cmd.model_copy(
                        update={
                            "recovery_attempt_id": attempt_id,
                            "worker_id": None,
                            "lease_expires_at": None,
                        }
                    )
                )

        interrupted_turn_id = (
            decision.turn_id
            if (
                turn_needs_interrupt_messages(state, decision.turn_id)
                and decision.turn_id is not None
            )
            else None
        )
    return OutcomeUnknownBatch(next_state, tuple(events), tuple(commands), interrupted_turn_id)
