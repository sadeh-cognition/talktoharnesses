"""Own the turn's native lifecycle: messages, interrupts, result deadlines and draining."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.events import HarnessEvent

from tth_claude.harness.native_frames import NativeMessage
from tth_claude.harness.normalizer import ClaudeNormalizer
from tth_claude.harness.schemas import (
    ClaudeCommandLifecycle,
    ClaudeResultMessage,
    ClaudeSystemMessage,
)

logger = logging.getLogger(__name__)
_LIFECYCLE_TIMEOUT = 30.0
_LEFTOVER_TIMEOUT = 60.0


@dataclass(frozen=True, slots=True)
class _HeldResult:
    """A native turn's result held while the turn's messages still run, with its deadline."""

    result: ClaudeResultMessage
    timer: asyncio.TimerHandle


@dataclass(slots=True)
class _ActiveTurn:
    """A turn's messages the CLI has not ended, and any native result held for them.

    ``answered`` are those it reported completed ahead of their result, which
    is the next one read. A message is in one of the two sets at most, so
    ``commands`` is what an ended turn leaves to drain. ``messages`` are all the
    turn was ever given, which tell its results from an earlier turn's.
    """

    prompt_command: str
    commands: set[str] = field(init=False)
    messages: set[str] = field(init=False)
    answered: set[str] = field(default_factory=set[str])
    held: _HeldResult | None = None

    def __post_init__(self) -> None:
        self.commands = {self.prompt_command}
        self.messages = {self.prompt_command}

    def add(self, command: str) -> None:
        self.commands.add(command)
        self.messages.add(command)

    def owns(self, result: ClaudeResultMessage) -> bool:
        """Whether ``result`` closes a native turn that ran for this turn.

        The messages it names decide. One that names none, as an interrupted
        or error result may, is the turn's if a message awaits its result, or
        unless the CLI injected what started its native turn.
        """
        if self.answered:
            return True
        if result.took_in:
            return not self.messages.isdisjoint(result.took_in)
        return not result.injected

    def settle(self, result: ClaudeResultMessage) -> None:
        """Drop the messages ``result``, one the turn owns, answers.

        It answers the ``answered`` ones whether it names them or not: it lists
        64 messages at most, and an interrupted or error result may list none.
        """
        self.commands -= result.took_in
        self.answered.clear()

    def cancel_held_timer(self) -> None:
        if self.held is not None:
            self.held.timer.cancel()
            self.held = None


class _LeftoverDrain:
    """Messages an ended turn left behind, interrupted and drained before the next turn."""

    def __init__(self, stop: Callable[[], asyncio.Task[None]]) -> None:
        self._stop = stop
        self._commands: set[str] = set()
        self._drained = asyncio.Event()
        self._drained.set()
        self._stop_sent = False

    def __contains__(self, command: str) -> bool:
        return command in self._commands

    def add_all(self, commands: set[str]) -> None:
        if not commands:
            return
        self._commands |= commands
        self._drained.clear()

    def discard(self, command: str, *, reset_stop: bool = False) -> None:
        self._commands.discard(command)
        if not self._commands:
            self._drained.set()
            if reset_stop:
                self._stop_sent = False

    def note_native_turn_ended(self) -> None:
        self._stop_sent = False

    async def stop_once(self) -> None:
        """Interrupt the native turn the CLI starts for leftover messages, once.

        The CLI may report several leftovers started for one native turn;
        that native turn's result lets the next one be interrupted.
        """
        if self._stop_sent:
            return
        self._stop_sent = True
        await self._stop()

    def clear(self) -> None:
        self._commands.clear()
        self._drained.set()
        self._stop_sent = False

    async def await_drained(self) -> None:
        try:
            async with asyncio.timeout(_LEFTOVER_TIMEOUT):
                await self._drained.wait()
        except TimeoutError:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR, "claude never ended leftover user messages"
            ) from None


class TurnLifecycle:
    """The one owner of turn transitions; the adapter forwards to it and emits.

    ``emit`` publishes events, ``retire`` ends the session on a fatal error,
    and ``stop`` interrupts whatever the CLI runs now.
    """

    def __init__(
        self,
        normalizer: ClaudeNormalizer,
        emit: Callable[[list[HarnessEvent]], None],
        retire: Callable[[DomainError], None],
        stop: Callable[[], asyncio.Task[None]],
    ) -> None:
        self._normalizer = normalizer
        self._emit = emit
        self._retire = retire
        self._stop = stop
        self._interrupted = False
        self._turn: _ActiveTurn | None = None
        self._leftovers = _LeftoverDrain(stop)

    @property
    def turn_id(self) -> UUID | None:
        """The active turn, the one an approval or a stop belongs to."""
        return self._normalizer.active_turn_id

    @property
    def active(self) -> bool:
        return self.turn_id is not None

    def begin(self, turn_id: UUID, command: str) -> bool:
        """Begin the turn whose prompt is ``command``; False if an interrupt ended it."""
        self._normalizer.begin_turn(turn_id)
        if self._interrupted:
            # Interrupted before its prompt reached the CLI: the turn ends here.
            self.fail("interrupted", "claude turn interrupted")
            return False
        if self._turn is not None:
            self._turn.cancel_held_timer()
        self._turn = _ActiveTurn(prompt_command=command)
        return True

    def add(self, command: str) -> None:
        if self._turn is not None:
            self._turn.add(command)

    def reject_prompt(self, command: str) -> None:
        """The caller receives the send error; any uncertain send stays owned."""
        if self._turn is None or command != self._turn.prompt_command:
            return
        self.fail("provider_error", "send failed", stop=True, publish=False)

    def unsent(self, command: str) -> None:
        """The message never reached the CLI, so nothing will report on it."""
        self._leftovers.discard(command)
        turn = self._turn
        if turn is None or command not in turn.commands:
            return
        if command == turn.prompt_command:
            # ``reject_prompt`` ends its turn: the caller gets the error itself.
            turn.commands.discard(command)
            return
        self._drop(turn, command, "unsent")

    def interrupt(self) -> None:
        """Record the user's interrupt for the active turn, or the next one."""
        self._interrupted = True
        if self._turn is not None and self._turn.held is not None:
            # Between native turns nothing runs for the CLI to stop, and the
            # turn's steers would start one: the turn ends on its last result.
            self._finish_turn(self._turn.held.result)

    def mark_interrupted(self, turn_id: UUID) -> None:
        """The CLI stops ``turn_id`` itself (a cancelled approval): it ends interrupted.

        A turn that already ended leaves the active one, if any, unmarked.
        """
        if turn_id == self.turn_id and self._turn is not None:
            self._interrupted = True

    def clear_interrupt(self) -> None:
        """A new submission begins, or the interrupt never reached the CLI."""
        self._interrupted = False

    def fail(
        self, error_code: str, message: str, *, stop: bool = False, publish: bool = True
    ) -> None:
        """Fail the active turn (interrupted, if one was requested) and end it.

        ``publish`` False drops its terminal events, for a caller that
        receives the error itself.
        """
        events = self._normalizer.fail_active_turn(
            error_code=error_code, message=message, interrupted=self._interrupted
        )
        self._end_turn(events if publish else [], stop=stop)

    async def on_native(self, message: NativeMessage) -> None:
        """Take one CLI message, publishing its events through ``emit`` in order."""
        if isinstance(message, ClaudeCommandLifecycle):
            await self._on_lifecycle(message)
            return
        turn = self._turn
        if turn is None:
            # A leftover's native turn (interrupted as it starts), or what
            # trails a turn that ended early. Its end lets the next one be
            # interrupted too.
            if isinstance(message, ClaudeResultMessage):
                self._leftovers.note_native_turn_ended()
            return
        if isinstance(message, ClaudeResultMessage):
            self._on_result(turn, message)
            return
        if not isinstance(message, ClaudeSystemMessage):
            # Another native turn of the turn runs: a held result was not its last.
            self._continue_held(turn)
        self._emit(self._normalizer.on_message(message))

    def close(self) -> None:
        if self._turn is not None:
            self._turn.cancel_held_timer()
            self._turn = None
        self._leftovers.clear()

    async def await_drain(self) -> None:
        """Wait for the CLI to end the messages an ended turn left behind.

        The new turn's prompt would queue behind their native turns, whose
        messages would land in it. Each is interrupted as it starts, so they
        end within seconds. A deadline failure requires retiring the session,
        since late output cannot safely be assigned to another turn.
        """
        await self._leftovers.await_drained()

    def _on_result(self, turn: _ActiveTurn, result: ClaudeResultMessage) -> None:
        """End the turn on a native turn's result, or hold it while messages remain.

        A result that names only messages of an earlier turn, whose stream
        failed just before it, is nothing of this one's. The result of a native
        turn the CLI ran for a message it injected itself ends no turn, unless
        that native turn took in one of the turn's messages while it ran and so
        answered it. Resumed after its process died, for one, CLI 2.1.316
        reports the background tasks it left unfinished in a notification and
        runs a native turn for it without the model: a result with no tokens,
        at times before it reports the turn's prompt queued, which ended the
        turn before its prompt ran (Agentbahn runs 36 and 269). During a turn
        the native turn's messages stream into it, so its usage counts there
        too.
        """
        if not turn.owns(result):
            if not result.took_in and turn.held is None:
                self._emit(self._normalizer.continue_after(result))
            return
        turn.settle(result)
        self._continue_held(turn)
        if self._interrupted or self._normalizer.is_error_result(result) or not turn.commands:
            self._finish_turn(result)
            return
        # Its native turn is over: its message completes now, whatever follows.
        self._emit(self._normalizer.close_streams())
        timer = asyncio.get_running_loop().call_later(
            _LIFECYCLE_TIMEOUT, self._lifecycle_overdue, result
        )
        turn.held = _HeldResult(result=result, timer=timer)

    async def _on_lifecycle(self, report: ClaudeCommandLifecycle) -> None:
        command = report.command_uuid
        turn = self._turn
        if report.state == "started":
            if turn is not None and command in turn.commands:
                # The CLI runs the turn's next native turn for this steer.
                self._continue_held(turn)
            elif command in self._leftovers:
                await self._leftovers.stop_once()
            return
        if not report.ended:
            return
        if command in self._leftovers:
            self._leftovers.discard(command, reset_stop=True)
            return
        if turn is None or command not in turn.commands:
            return
        if turn.held is None and report.state == "completed":
            # Answered in a native turn it did not start: that one's result follows.
            turn.commands.discard(command)
            turn.answered.add(command)
            return
        self._drop(turn, command, report.state)

    def _drop(self, turn: _ActiveTurn, command: str, how: str) -> None:
        """Take out a message no further result answers; the turn ends with its last one."""
        turn.commands.discard(command)
        if turn.commands or turn.answered:
            return
        if turn.held is not None:
            self._finish_turn(turn.held.result)
        else:
            self.fail("provider_error", f"claude ended the turn with no result ({how})")

    def _continue_held(self, turn: _ActiveTurn) -> None:
        """The held result closes one native turn of a turn that goes on."""
        held = turn.held
        if held is None:
            return
        turn.cancel_held_timer()
        self._emit(self._normalizer.continue_after(held.result))

    def _lifecycle_overdue(self, result: ClaudeResultMessage) -> None:
        if (
            self._turn is not None
            and self._turn.held is not None
            and self._turn.held.result is result
        ):
            logger.warning(
                "claude never ended %d user messages of the turn; ending it on its last result",
                len(self._turn.commands),
            )
            self._finish_turn(result)

    def _finish_turn(self, result: ClaudeResultMessage) -> None:
        """End the active turn on ``result``; its messages still running become leftovers."""
        if self._turn is not None:
            self._turn.cancel_held_timer()
        try:
            events = self._normalizer.finish_turn(result, interrupted=self._interrupted)
        except DomainError as exc:
            self._retire(exc)
            return
        self._end_turn(events)

    def _end_turn(self, events: list[HarnessEvent], *, stop: bool = False) -> None:
        """Publish the turn's terminal events and leave its open messages to the drain.

        Even messages with no lifecycle report remain owned. ``stop`` interrupts
        at once whatever the CLI may still run for the turn, as after a failed stream.
        """
        turn = self._turn
        self._turn = None
        commands: set[str] = set()
        if turn is not None:
            turn.cancel_held_timer()
            commands = turn.commands
        self._emit(events)
        if not commands:
            return
        self._leftovers.add_all(commands)
        if stop:
            # The stream failed mid-turn: the CLI may still run its native turn.
            # (After a result none runs; a leftover is stopped as it starts.)
            self._stop()
