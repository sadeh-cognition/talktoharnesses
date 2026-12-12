"""Own the turn's native lifecycle: messages, interrupts, result deadlines and draining."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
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
# How long a new turn waits for leftovers while the CLI has reported no
# lifecycle at all this session. A CLI that reports none never ends a leftover
# either, so past this the turn starts, each result ending its turn.
_UNREPORTED_LEFTOVER_GRACE = 5.0
_FINAL_STATES = frozenset({"completed", "cancelled"})


@dataclass(slots=True)
class _IdleTurn:
    """No turn is active; an interrupt issued while idle waits for the next begin."""

    interrupt_pending: bool = False


@dataclass(slots=True)
class _RunningTurn:
    """A turn is running and has not held a native result yet."""

    prompt_command: str
    commands: set[str]
    reported: bool = False
    interrupted: bool = False


@dataclass(slots=True)
class _HoldingResultTurn:
    """A native turn produced a result, held while the turn's messages still run."""

    prompt_command: str
    commands: set[str]
    reported: bool
    interrupted: bool
    result: ClaudeResultMessage
    timer: asyncio.TimerHandle

    def cancel_timer(self) -> None:
        self.timer.cancel()


_TurnState = _IdleTurn | _RunningTurn | _HoldingResultTurn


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

    async def await_drained(self, lifecycle_seen: Callable[[], bool]) -> None:
        if self._drained.is_set():
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _LEFTOVER_TIMEOUT
        waiter = asyncio.ensure_future(self._drained.wait())
        try:
            done, _ = await asyncio.wait(
                {waiter}, timeout=min(_UNREPORTED_LEFTOVER_GRACE, _LEFTOVER_TIMEOUT)
            )
            if not done and lifecycle_seen():
                done, _ = await asyncio.wait({waiter}, timeout=max(0.0, deadline - loop.time()))
        finally:
            waiter.cancel()
        if done:
            return
        if not lifecycle_seen():
            logger.warning(
                "claude reported no message lifecycle; starting the turn without waiting "
                "for %d leftover user messages",
                len(self._commands),
            )
            self.clear()
            return
        raise DomainError(ErrorCode.PROTOCOL_ERROR, "claude never ended leftover user messages")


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
        # Whether the CLI reported any message's lifecycle this session.
        self._lifecycle_seen = False
        self._turn: _TurnState = _IdleTurn()
        self._leftovers = _LeftoverDrain(stop)

    @property
    def turn_id(self) -> UUID | None:
        """The active turn, the one an approval or a stop belongs to."""
        return self._normalizer.active_turn_id

    @property
    def active(self) -> bool:
        return self.turn_id is not None

    @property
    def _is_interrupted(self) -> bool:
        if isinstance(self._turn, _IdleTurn):
            return self._turn.interrupt_pending
        return self._turn.interrupted

    def begin(self, turn_id: UUID, command: str) -> bool:
        """Begin the turn whose prompt is ``command``; False if an interrupt ended it."""
        self._normalizer.begin_turn(turn_id)
        if self._is_interrupted:
            # Interrupted before its prompt reached the CLI: the turn ends here.
            self.fail("interrupted", "claude turn interrupted")
            return False
        if isinstance(self._turn, _HoldingResultTurn):
            self._turn.cancel_timer()
        self._turn = _RunningTurn(prompt_command=command, commands={command})
        return True

    def add(self, command: str) -> None:
        if not isinstance(self._turn, _IdleTurn):
            self._turn.commands.add(command)

    def reject_prompt(self, command: str) -> None:
        """The caller receives the send error; any uncertain send stays owned."""
        if isinstance(self._turn, _IdleTurn) or command != self._turn.prompt_command:
            return
        self.fail("provider_error", "send failed", stop=True, publish=False)

    def unsent(self, command: str) -> None:
        self._leftovers.discard(command)
        if isinstance(self._turn, _IdleTurn):
            return
        self._turn.commands.discard(command)
        if isinstance(self._turn, _HoldingResultTurn) and not self._turn.commands:
            self._finish_turn(self._turn.result)

    def interrupt(self) -> None:
        """Record the user's interrupt for the active turn, or the next one."""
        if isinstance(self._turn, _IdleTurn):
            self._turn.interrupt_pending = True
            return
        self._turn.interrupted = True
        if isinstance(self._turn, _HoldingResultTurn):
            # Between native turns nothing runs for the CLI to stop, and the
            # turn's steers would start one: the turn ends on its last result.
            self._finish_turn(self._turn.result)

    def mark_interrupted(self, turn_id: UUID) -> None:
        """The CLI stops ``turn_id`` itself (a cancelled approval): it ends interrupted.

        A turn that already ended leaves the active one, if any, unmarked.
        """
        if turn_id == self.turn_id and not isinstance(self._turn, _IdleTurn):
            self._turn.interrupted = True

    def clear_interrupt(self) -> None:
        """A new submission begins, or the interrupt never reached the CLI."""
        if isinstance(self._turn, _IdleTurn):
            self._turn.interrupt_pending = False
        else:
            self._turn.interrupted = False

    def fail(
        self, error_code: str, message: str, *, stop: bool = False, publish: bool = True
    ) -> None:
        """Fail the active turn (interrupted, if one was requested) and end it.

        ``publish`` False drops its terminal events, for a caller that
        receives the error itself.
        """
        events = self._normalizer.fail_active_turn(
            error_code=error_code, message=message, interrupted=self._is_interrupted
        )
        self._end_turn(events if publish else [], stop=stop)

    async def on_native(self, message: NativeMessage) -> None:
        """Take one CLI message, publishing its events through ``emit`` in order."""
        if isinstance(message, ClaudeCommandLifecycle):
            await self._on_lifecycle(message)
            return
        if isinstance(message, ClaudeResultMessage) and message.injected:
            self._on_injected_result(message)
            return
        if not self.active:
            # A leftover's native turn (interrupted as it starts), or what
            # trails a turn that ended early. Its end lets the next one be
            # interrupted too.
            if isinstance(message, ClaudeResultMessage):
                self._leftovers.note_native_turn_ended()
            return
        if isinstance(self._turn, _HoldingResultTurn) and not isinstance(
            message, ClaudeSystemMessage
        ):
            # Another native turn of the turn runs: the held result was not its last.
            self._continue_held(self._turn)
        if isinstance(message, ClaudeResultMessage):
            self._on_result(message)
        else:
            self._emit(self._normalizer.on_message(message))

    def close(self) -> None:
        interrupted = self._is_interrupted
        if isinstance(self._turn, _HoldingResultTurn):
            self._turn.cancel_timer()
        self._turn = _IdleTurn(interrupt_pending=interrupted)
        self._leftovers.clear()

    async def await_drain(self) -> None:
        """Wait for the CLI to end the messages an ended turn left behind.

        The new turn's prompt would queue behind their native turns, whose
        messages would land in it. Each is interrupted as it starts, so they
        end within seconds. A deadline failure requires retiring the session,
        since late output cannot safely be assigned to another turn. A CLI that
        has reported no lifecycle this session would never end a leftover
        either: past ``_UNREPORTED_LEFTOVER_GRACE`` the turn starts, each
        result ending its turn as before lifecycle reports.
        """
        await self._leftovers.await_drained(lambda: self._lifecycle_seen)

    def _on_injected_result(self, result: ClaudeResultMessage) -> None:
        """Close a native turn the CLI ran for a message it injected; it ends no turn.

        Only the turn's own messages end it. Resumed after its process died,
        for one, CLI 2.1.316 reports the background tasks it left unfinished
        in a notification and runs a native turn for it without the model: a
        result with no tokens, at times before it reports the turn's prompt
        queued, which ended the turn before its prompt ran (Agentbahn runs 36
        and 269). During a turn the native turn's messages stream into it, so
        its usage counts there too.
        """
        if self.active and not isinstance(self._turn, _HoldingResultTurn):
            self._emit(self._normalizer.continue_after(result))

    def _on_result(self, result: ClaudeResultMessage) -> None:
        """End the turn on a native turn's result, or hold it while its messages run."""
        turn = self._turn
        if isinstance(turn, _IdleTurn):
            self._finish_turn(result)
            return
        if (
            turn.interrupted
            or self._normalizer.is_error_result(result)
            or not turn.commands
            or not turn.reported
        ):
            if not turn.reported and turn.commands:
                logger.warning("claude reported no message lifecycle; its result ends the turn")
                if len(turn.commands) == 1:
                    # With just one submission, this result proves its native
                    # completion even on a CLI without lifecycle reports.
                    turn.commands.clear()
            self._finish_turn(result)
            return
        if isinstance(turn, _HoldingResultTurn):
            turn.cancel_timer()
        # Its native turn is over: its message completes now, whatever follows.
        self._emit(self._normalizer.close_streams())
        timer = asyncio.get_running_loop().call_later(
            _LIFECYCLE_TIMEOUT, self._lifecycle_overdue, result
        )
        self._turn = _HoldingResultTurn(
            prompt_command=turn.prompt_command,
            commands=turn.commands,
            reported=turn.reported,
            interrupted=turn.interrupted,
            result=result,
            timer=timer,
        )

    async def _on_lifecycle(self, report: ClaudeCommandLifecycle) -> None:
        command = report.command_uuid
        self._lifecycle_seen = True
        turn = self._turn
        if not isinstance(turn, _IdleTurn) and command in turn.commands:
            turn.reported = True
        if report.state == "started":
            if isinstance(turn, _HoldingResultTurn) and command in turn.commands:
                # The CLI runs the turn's next native turn for this steer.
                self._continue_held(turn)
            elif command in self._leftovers:
                await self._leftovers.stop_once()
            return
        if report.state not in _FINAL_STATES:
            return
        if command in self._leftovers:
            self._leftovers.discard(command, reset_stop=True)
            return
        if not isinstance(turn, _IdleTurn) and command in turn.commands:
            turn.commands.discard(command)
            if isinstance(turn, _HoldingResultTurn) and not turn.commands:
                self._finish_turn(turn.result)

    def _continue_held(self, turn: _HoldingResultTurn) -> None:
        """The held result closes one native turn of a turn that goes on."""
        turn.cancel_timer()
        self._turn = _RunningTurn(
            prompt_command=turn.prompt_command,
            commands=turn.commands,
            reported=turn.reported,
            interrupted=turn.interrupted,
        )
        self._emit(self._normalizer.continue_after(turn.result))

    def _lifecycle_overdue(self, result: ClaudeResultMessage) -> None:
        if isinstance(self._turn, _HoldingResultTurn) and self._turn.result is result:
            logger.warning(
                "claude never ended %d user messages of the turn; ending it on its last result",
                len(self._turn.commands),
            )
            self._finish_turn(result)

    def _finish_turn(self, result: ClaudeResultMessage) -> None:
        """End the active turn on ``result``; its messages still running become leftovers."""
        interrupted = self._is_interrupted
        if isinstance(self._turn, _HoldingResultTurn):
            self._turn.cancel_timer()
            self._turn = _RunningTurn(
                prompt_command=self._turn.prompt_command,
                commands=self._turn.commands,
                reported=self._turn.reported,
                interrupted=self._turn.interrupted,
            )
        try:
            events = self._normalizer.finish_turn(result, interrupted=interrupted)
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
        interrupted = self._is_interrupted
        commands: set[str] = set()
        if isinstance(turn, _HoldingResultTurn):
            turn.cancel_timer()
            commands = turn.commands
        elif isinstance(turn, _RunningTurn):
            commands = turn.commands
        self._turn = _IdleTurn(interrupt_pending=interrupted)
        self._emit(events)
        if not commands:
            return
        self._leftovers.add_all(commands)
        if stop:
            # The stream failed mid-turn: the CLI may still run its native turn.
            # (After a result none runs; a leftover is stopped as it starts.)
            self._stop()
