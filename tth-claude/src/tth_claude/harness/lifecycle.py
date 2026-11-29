"""Own the turn's native lifecycle: messages, interrupts, result deadlines and draining."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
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
        # The CLI reports each user message's lifecycle under the uuid the
        # adapter gives it (``command_lifecycle``: queued, started, completed,
        # cancelled). The active turn's messages not yet ended: its prompt and
        # its steers. The turn ends once none is left.
        self._turn_commands: set[str] = set()
        self._prompt_command: str | None = None
        # Whether the CLI reported any of the turn's messages: a CLI that
        # reports none leaves each result to end the turn.
        self._turn_reported = False
        # Whether the CLI reported any message's lifecycle this session.
        self._lifecycle_seen = False
        # Messages an ended turn left; the native turns the CLI runs for them
        # belong to no turn, and each is interrupted as it starts.
        self._leftovers: set[str] = set()
        self._no_leftovers = asyncio.Event()
        self._no_leftovers.set()
        self._leftover_stop_sent = False
        # A native turn's result, held while the turn's messages still run: it
        # ends the turn once they end, or continues it when another starts.
        self._held: ClaudeResultMessage | None = None
        self._held_timer: asyncio.TimerHandle | None = None
        # Set by a user interrupt, even with no turn active; only a new
        # submission (``clear_interrupt``) clears it. It ends the active turn as
        # interrupted, and stops a turn whose prompt has not reached the CLI yet.
        self._interrupted = False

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
        self._cancel_held_timer()
        self._held = None
        self._turn_commands = {command}
        self._prompt_command = command
        self._turn_reported = False
        return True

    def add(self, command: str) -> None:
        self._turn_commands.add(command)

    def reject_prompt(self, command: str) -> None:
        """The caller receives the send error; any uncertain send stays owned."""
        if command != self._prompt_command:
            return
        self.fail("provider_error", "send failed", stop=True, publish=False)

    def unsent(self, command: str) -> None:
        self._turn_commands.discard(command)
        self._leftovers.discard(command)
        if not self._leftovers:
            self._no_leftovers.set()
        if not self._turn_commands and self._held is not None:
            self._finish_turn(self._held)

    def interrupt(self) -> None:
        """Record the user's interrupt for the active turn, or the next one."""
        self._interrupted = True
        if self._held is not None:
            # Between native turns nothing runs for the CLI to stop, and the
            # turn's steers would start one: the turn ends on its last result.
            self._finish_turn(self._held)

    def mark_interrupted(self, turn_id: UUID) -> None:
        """The CLI stops ``turn_id`` itself (a cancelled approval): it ends interrupted.

        A turn that already ended leaves the active one, if any, unmarked.
        """
        if turn_id == self.turn_id:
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
        if isinstance(message, ClaudeResultMessage) and message.injected:
            self._on_injected_result(message)
            return
        if not self.active:
            # A leftover's native turn (interrupted as it starts), or what
            # trails a turn that ended early. Its end lets the next one be
            # interrupted too.
            if isinstance(message, ClaudeResultMessage):
                self._leftover_stop_sent = False
            return
        if self._held is not None and not isinstance(message, ClaudeSystemMessage):
            # Another native turn of the turn runs: the held result was not its last.
            self._continue_held()
        if isinstance(message, ClaudeResultMessage):
            self._on_result(message)
        else:
            self._emit(self._normalizer.on_message(message))

    def close(self) -> None:
        self._prompt_command = None
        self._cancel_held_timer()
        self._held = None
        self._turn_commands.clear()
        self._leftovers.clear()
        self._no_leftovers.set()
        self._turn_reported = False
        self._leftover_stop_sent = False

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
        if self._no_leftovers.is_set():
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _LEFTOVER_TIMEOUT
        waiter = asyncio.ensure_future(self._no_leftovers.wait())
        try:
            done, _ = await asyncio.wait(
                {waiter}, timeout=min(_UNREPORTED_LEFTOVER_GRACE, _LEFTOVER_TIMEOUT)
            )
            if not done and self._lifecycle_seen:
                done, _ = await asyncio.wait({waiter}, timeout=max(0.0, deadline - loop.time()))
        finally:
            waiter.cancel()
        if done:
            return
        if not self._lifecycle_seen:
            logger.warning(
                "claude reported no message lifecycle; starting the turn without waiting "
                "for %d leftover user messages",
                len(self._leftovers),
            )
            self._leftovers.clear()
            self._no_leftovers.set()
            self._leftover_stop_sent = False
            return
        raise DomainError(ErrorCode.PROTOCOL_ERROR, "claude never ended leftover user messages")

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
        if self.active and self._held is None:
            self._emit(self._normalizer.continue_after(result))

    def _on_result(self, result: ClaudeResultMessage) -> None:
        """End the turn on a native turn's result, or hold it while its messages run."""
        if (
            self._interrupted
            or self._normalizer.is_error_result(result)
            or not self._turn_commands
            or not self._turn_reported
        ):
            if not self._turn_reported and self._turn_commands:
                logger.warning("claude reported no message lifecycle; its result ends the turn")
                if len(self._turn_commands) == 1:
                    # With just one submission, this result proves its native
                    # completion even on a CLI without lifecycle reports.
                    self._turn_commands.clear()
            self._finish_turn(result)
            return
        self._cancel_held_timer()
        self._held = result
        # Its native turn is over: its message completes now, whatever follows.
        self._emit(self._normalizer.close_streams())
        self._held_timer = asyncio.get_running_loop().call_later(
            _LIFECYCLE_TIMEOUT, self._lifecycle_overdue, result
        )

    async def _on_lifecycle(self, report: ClaudeCommandLifecycle) -> None:
        command = report.command_uuid
        self._lifecycle_seen = True
        if command in self._turn_commands:
            self._turn_reported = True
        if report.state == "started":
            if command in self._turn_commands and self._held is not None:
                # The CLI runs the turn's next native turn for this steer.
                self._continue_held()
            elif command in self._leftovers:
                await self._stop_leftovers()
            return
        if report.state not in _FINAL_STATES:
            return
        if command in self._leftovers:
            self._leftovers.discard(command)
            if not self._leftovers:
                self._no_leftovers.set()
                self._leftover_stop_sent = False
            return
        if command in self._turn_commands:
            self._turn_commands.discard(command)
            if not self._turn_commands and self._held is not None:
                self._finish_turn(self._held)

    def _continue_held(self) -> None:
        """The held result closes one native turn of a turn that goes on."""
        held = self._held
        assert held is not None
        self._held = None
        self._cancel_held_timer()
        self._emit(self._normalizer.continue_after(held))

    def _lifecycle_overdue(self, result: ClaudeResultMessage) -> None:
        if self._held is result:
            logger.warning(
                "claude never ended %d user messages of the turn; ending it on its last result",
                len(self._turn_commands),
            )
            self._finish_turn(result)

    def _finish_turn(self, result: ClaudeResultMessage) -> None:
        """End the active turn on ``result``; its messages still running become leftovers."""
        self._held = None
        self._cancel_held_timer()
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
        self._held = None
        self._cancel_held_timer()
        self._prompt_command = None
        self._emit(events)
        commands, self._turn_commands = self._turn_commands, set()
        self._turn_reported = False
        if not commands:
            return
        self._leftovers |= commands
        self._no_leftovers.clear()
        if stop:
            # The stream failed mid-turn: the CLI may still run its native turn.
            # (After a result none runs; a leftover is stopped as it starts.)
            self._stop()

    async def _stop_leftovers(self) -> None:
        """Interrupt the native turn the CLI starts for leftover messages, once.

        The CLI may report several leftovers started for one native turn;
        that native turn's result lets the next one be interrupted.
        """
        if self._leftover_stop_sent:
            return
        self._leftover_stop_sent = True
        await self._stop()

    def _cancel_held_timer(self) -> None:
        if self._held_timer is not None:
            self._held_timer.cancel()
            self._held_timer = None
