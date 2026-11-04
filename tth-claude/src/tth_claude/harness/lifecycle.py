"""Own native command membership, result deadlines and post-turn draining."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.events import HarnessEvent

from tth_claude.harness.normalizer import ClaudeNormalizer
from tth_claude.harness.schemas import ClaudeCommandLifecycle, ClaudeResultMessage

logger = logging.getLogger(__name__)
_LIFECYCLE_TIMEOUT = 30.0
_LEFTOVER_TIMEOUT = 60.0
_FINAL_STATES = frozenset({"completed", "cancelled"})


class TurnLifecycle:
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

    @property
    def held(self) -> ClaudeResultMessage | None:
        return self._held

    def begin(self, command: str) -> None:
        self._cancel_held_timer()
        self._held = None
        self._turn_commands = {command}
        self._prompt_command = command
        self._turn_reported = False

    def add(self, command: str) -> None:
        self._turn_commands.add(command)

    def reject_prompt(self, command: str) -> None:
        """The caller receives the send error; any uncertain send stays owned."""
        if command != self._prompt_command:
            return
        self._normalizer.fail_active_turn(error_code="provider_error", message="send failed")
        self.end_turn([], stop=True)

    def unsent(self, command: str) -> None:
        self._turn_commands.discard(command)
        self._leftovers.discard(command)
        if not self._leftovers:
            self._no_leftovers.set()
        if not self._turn_commands and self._held is not None:
            self.finish_turn(self._held)

    def native_result_drained(self) -> None:
        self._leftover_stop_sent = False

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
        since late output cannot safely be assigned to another turn.
        """
        if self._no_leftovers.is_set():
            return
        try:
            await asyncio.wait_for(self._no_leftovers.wait(), _LEFTOVER_TIMEOUT)
        except TimeoutError as exc:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR, "claude never ended leftover user messages"
            ) from exc

    def on_result(self, result: ClaudeResultMessage) -> None:
        """End the turn on a native turn's result, or hold it while its messages run."""
        if (
            self._normalizer.interrupt_requested
            or result.is_error
            or not self._turn_commands
            or not self._turn_reported
        ):
            if not self._turn_reported and self._turn_commands:
                logger.warning("claude reported no message lifecycle; its result ends the turn")
                if len(self._turn_commands) == 1:
                    # With just one submission, this result proves its native
                    # completion even on a CLI without lifecycle reports.
                    self._turn_commands.clear()
            self.finish_turn(result)
            return
        self._cancel_held_timer()
        self._held = result
        # Its native turn is over: its message completes now, whatever follows.
        self._emit(self._normalizer.close_streams())
        self._held_timer = asyncio.get_running_loop().call_later(
            _LIFECYCLE_TIMEOUT, self._lifecycle_overdue, result
        )

    async def on_lifecycle(self, report: ClaudeCommandLifecycle) -> None:
        command = report.command_uuid
        if command in self._turn_commands:
            self._turn_reported = True
        if report.state == "started":
            if command in self._turn_commands and self._held is not None:
                # The CLI runs the turn's next native turn for this steer.
                self.continue_held()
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
                self.finish_turn(self._held)

    def continue_held(self) -> None:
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
            self.finish_turn(result)

    def finish_turn(self, result: ClaudeResultMessage) -> None:
        """End the active turn on ``result``; its messages still running become leftovers."""
        self._held = None
        self._cancel_held_timer()
        try:
            events = self._normalizer.on_message(result)
        except DomainError as exc:
            self._retire(exc)
            return
        self.end_turn(events)

    def end_turn(self, events: list[HarnessEvent], *, stop: bool = False) -> None:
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
