"""Transitions that end what the command worker can no longer carry through.

Each is a :data:`TurnEnding`: applied to the conversation's latest snapshot,
it returns the next state and its events, or None when nothing is left to
end. ``CommandProcessor`` commits one together with the release of a deferred
queued submit (:func:`release_queued_submit`), so the next turn starts as soon
as the conversation is idle.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from uuid import UUID

from talktoharnesses.application._helpers import settle_command
from talktoharnesses.application.event_dispatcher import apply_outcome_unknown
from talktoharnesses.application.recovery import (
    delivery_ambiguous,
    settle_outcome_unknown,
    turn_of_command,
)
from talktoharnesses.domain.enums import CommandKind, CommandStatus
from talktoharnesses.domain.errors import DomainError, public_message
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import AnswerInteractionPayload, Command
from talktoharnesses.domain.transitions import ConversationState, fail_turn

TurnEnding = Callable[
    [ConversationState], tuple[ConversationState, Sequence[ConversationEvent]] | None
]


def release_queued_submit(state: ConversationState) -> tuple[ConversationState, Command | None]:
    """Re-accept an undelivered queued submit once the conversation is idle."""
    if state.active_turn is not None or state.queued_turn is None:
        return state, None
    command_id = state.queued_turn.command_id
    command = state.commands.get(command_id) if command_id is not None else None
    if (
        command is None
        or command.kind != CommandKind.SUBMIT_TURN
        or command.status != CommandStatus.CLAIMED
        or command.delivery_started_at is not None
    ):
        return state, None
    released = command.release_to_accepted()
    return state.model_copy(
        update={"commands": {**state.commands, released.id: released}}
    ), released


def active_turn_outcome_unknown(*, now: datetime, delivery_phase: str, message: str) -> TurnEnding:
    """End the active turn, whatever carried it, as outcome unknown."""

    def transition(
        state: ConversationState,
    ) -> tuple[ConversationState, Sequence[ConversationEvent]] | None:
        if state.active_turn is None:
            return None
        result = apply_outcome_unknown(
            state, now=now, delivery_phase=delivery_phase, message=message
        )
        return result.state, result.events

    return transition


def delivery_outcome_unknown(command_id: UUID, *, now: datetime) -> TurnEnding:
    """Settle a delivery the harness may or may not hold as recovery settles
    one it finds started: with ``delivery_ambiguous``, the turn it carries
    included."""

    def transition(
        state: ConversationState,
    ) -> tuple[ConversationState, Sequence[ConversationEvent]] | None:
        command = state.commands.get(command_id)
        if command is None or command.status is not CommandStatus.DELIVERY_STARTED:
            return None
        settled = settle_outcome_unknown(
            state, delivery_ambiguous(command, state), now=now, attempt_id=None
        )
        return settled.state, settled.events

    return transition


def refused_delivery(command_id: UUID, error: DomainError, *, now: datetime) -> TurnEnding:
    """Fail the turn a delivery the harness was never asked for carried, with
    the split's refusal, and settle the delivery."""
    message = public_message(error.code, details=error.details)

    def transition(
        state: ConversationState,
    ) -> tuple[ConversationState, Sequence[ConversationEvent]] | None:
        command = state.commands.get(command_id)
        if command is None or command.status is not CommandStatus.DELIVERY_STARTED:
            return None
        events: Sequence[ConversationEvent] = ()
        turn_id = turn_of_command(command, state)
        if turn_id is not None and turn_id in {
            turn.id for turn in (state.active_turn, state.queued_turn) if turn is not None
        }:
            result = fail_turn(
                state, now=now, turn_id=turn_id, error_code=error.code.value, message=message
            )
            state, events = result.state, result.events
        settled = state.commands.get(command_id, command).settle(now)
        return state.model_copy(
            update={"commands": {**state.commands, settled.id: settled}}
        ), events

    return transition


def startup_failure(command: Command, error: DomainError, *, now: datetime) -> TurnEnding:
    """Fail the active turn and any queued turn carried by the failed command.

    The runtime manager records its own lifecycle failures. Without a runtime,
    a failed interrupt or steer also leaves the active turn unable to progress.
    """
    message = public_message(error.code, details=error.details)

    def transition(
        state: ConversationState,
    ) -> tuple[ConversationState, Sequence[ConversationEvent]] | None:
        current = state.commands.get(command.id, command)
        if current.status not in {CommandStatus.CLAIMED, CommandStatus.DELIVERY_STARTED}:
            return None
        events: list[ConversationEvent] = []
        commands = {current.id: settle_command(current, now=now)}
        queued = state.queued_turn
        for turn in (state.active_turn, queued):
            if turn is None or (turn is queued and turn.command_id != current.id):
                continue
            result = fail_turn(
                state, now=now, turn_id=turn.id, error_code=error.code.value, message=message
            )
            state = result.state
            events.extend(result.events)
            if turn.command_id is not None and turn.command_id != current.id:
                turn_command = state.commands.get(turn.command_id)
                if turn_command is not None:
                    commands[turn_command.id] = settle_command(turn_command, now=now)
        return state.model_copy(update={"commands": {**state.commands, **commands}}), events

    return transition


def _answer_unsettled(state: ConversationState, command: Command) -> Command | None:
    current = state.commands.get(command.id, command)
    if current.status in {CommandStatus.SETTLED, CommandStatus.OUTCOME_UNKNOWN}:
        return None
    return current


def _answer_left_unknown(state: ConversationState, command: Command) -> ConversationState | None:
    current = _answer_unsettled(state, command)
    if current is None:
        return None
    failed = current.mark_outcome_unknown(recovery_attempt_id=None)
    return state.model_copy(update={"commands": {**state.commands, failed.id: failed}})


def answer_holds_active_turn(state: ConversationState, command: Command) -> bool:
    """Whether the unsettled answer ``command`` answers the active turn's
    interaction, so the turn waits on it."""
    assert isinstance(command.payload, AnswerInteractionPayload)
    interaction = state.interactions.get(command.payload.interaction_id)
    return (
        _answer_unsettled(state, command) is not None
        and state.active_turn is not None
        and interaction is not None
        and interaction.turn_id == state.active_turn.id
    )


def answer_outcome_unknown(command: Command) -> TurnEnding:
    """Leave an answer's delivery unknown; the turn it answers goes on."""

    def transition(
        state: ConversationState,
    ) -> tuple[ConversationState, Sequence[ConversationEvent]] | None:
        failed = _answer_left_unknown(state, command)
        return (failed, ()) if failed is not None else None

    return transition


def answer_delivery_failed(command: Command, *, now: datetime, message: str) -> TurnEnding:
    """Leave an answer's delivery unknown, and end the turn waiting on it as
    outcome unknown too."""

    def transition(
        state: ConversationState,
    ) -> tuple[ConversationState, Sequence[ConversationEvent]] | None:
        failed = _answer_left_unknown(state, command)
        if failed is None:
            return None
        if not answer_holds_active_turn(state, command):
            return failed, ()
        result = apply_outcome_unknown(
            failed, now=now, delivery_phase="answer_delivery", message=message
        )
        return result.state, result.events

    return transition
