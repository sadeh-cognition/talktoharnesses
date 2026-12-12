"""Provider sign-ins run on request (ADR 0010).

A flow starts the kind's own CLI login in a login container
(:mod:`talktoharnesses.remote.login_containers`), follows what the CLI prints,
and keeps the login file it writes as the kind's managed login
(:mod:`talktoharnesses.remote.managed_logins`). What the user has to do
reaches clients as one of four interactions; the image's login module reads
them out of the CLI's output, and the CLI's terminal itself is the fallback.

Flows live in this process's memory: one proxy process serves an installation,
and a flow ends with it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import re
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol
from uuid import UUID, uuid4

from pydantic import ValidationError
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError, public_message
from tth_types.logins import (
    CredentialsInteraction,
    LoginAnswer,
    LoginFailure,
    LoginFlow,
    LoginInteraction,
    LoginOutput,
    LoginState,
    StartLogin,
    TerminalInteraction,
    parse_login_interaction,
)

from talktoharnesses.gateway.credentials import MissingLogin
from talktoharnesses.remote.managed_logins import ManagedLogins
from talktoharnesses.remote.sandbox import SandboxConfig

__all__ = ["LoginFlows", "LoginPolicy", "LoginTerminal", "LoginTerminals", "plain_text"]

logger = logging.getLogger(__name__)

_FAILURES: dict[LoginFailure, str] = {
    "start_failed": "The sign-in could not be started.",
    "unsupported_image": (
        "The harness image has no sign-in command; rebuild it with deploy/build-splits.sh."
    ),
    "no_login": "The sign-in ended without a login.",
    "unsupported_login": public_message(ErrorCode.CREDENTIAL_PROXY_UNSUPPORTED),
    "expired": "The sign-in was not finished in time.",
    "interrupted": "TalkToHarnesses stopped before the sign-in was finished.",
}

# OSC (title, hyperlink) up to its terminator, CSI, charset selection, and the
# remaining two-character escapes.
_ESCAPES = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b[()*+][0-9A-Za-z]"
    r"|\x1b[@-Z\\^_`a-z=>]"
)
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def plain_text(output: bytes) -> str:
    """Terminal ``output`` as the text a person reads: escape sequences and
    control characters removed, every line ending a newline."""
    text = output.decode("utf-8", "replace")
    text = _ESCAPES.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROLS.sub("", text)


class LoginTerminal(Protocol):
    """A running login command and its terminal. Every method blocks."""

    def read(self) -> bytes:
        """The next bytes the CLI wrote; empty once the terminal is closed."""
        ...

    def write(self, data: bytes) -> None: ...

    def resize(self, columns: int, rows: int) -> None: ...

    def read_prompt(self, text: str) -> Mapping[str, object] | None:
        """The image's reading of the CLI's output so far, given as plain text."""
        ...

    def login_file(self) -> bytes | None: ...

    def exit_status(self) -> int | None: ...

    def close(self) -> None: ...


class LoginTerminals(Protocol):
    """Where login commands run. Every method blocks."""

    def open(self, kind: HarnessKind, *, columns: int, rows: int) -> LoginTerminal: ...

    def logout(self, kind: HarnessKind, login: bytes) -> bool: ...

    def remove_leftovers(self) -> int: ...


@dataclass(frozen=True)
class LoginPolicy:
    """Timing and size limits of sign-ins, in seconds and bytes."""

    # A flow not finished by then fails as expired (device codes last about as long).
    lifetime: float = 900.0
    # The CLI's output is read once it has been quiet this long...
    quiet: float = 0.4
    # ...or, while it keeps printing, this long after the first unread byte.
    read_latest: float = 2.0
    # With nothing read out of the output for this long, the terminal is offered.
    terminal_after: float = 20.0
    # How often the login file is looked for while the CLI runs.
    file_interval: float = 2.0
    # How long a finished flow can still be read.
    keep_finished: float = 600.0
    # How much of the CLI's output is kept, and how much of it is read for prompts.
    output_limit: int = 512 * 1024
    prompt_limit: int = 16 * 1024
    output_page: int = 128 * 1024
    columns: int = 120
    rows: int = 40


@dataclass(frozen=True, slots=True)
class _StartingPhase:
    pass


@dataclass(frozen=True, slots=True)
class _WaitingPhase:
    interaction: LoginInteraction


@dataclass(frozen=True, slots=True)
class _VerifyingPhase:
    pass


@dataclass(frozen=True, slots=True)
class _SucceededPhase:
    finished_at: float


@dataclass(frozen=True, slots=True)
class _CancelledPhase:
    finished_at: float


@dataclass(frozen=True, slots=True)
class _FailedPhase:
    failure: LoginFailure
    message: str
    finished_at: float


_FlowPhase = (
    _StartingPhase
    | _WaitingPhase
    | _VerifyingPhase
    | _SucceededPhase
    | _CancelledPhase
    | _FailedPhase
)


@dataclass(slots=True)
class _OutputWindow:
    """Bounded sliding byte window over CLI terminal output."""

    buffer: bytearray = field(default_factory=bytearray)
    start: int = 0
    end: int = 0

    def append(self, data: bytes, *, limit: int) -> None:
        self.buffer += data
        self.end += len(data)
        excess = len(self.buffer) - limit
        if excess > 0:
            del self.buffer[:excess]
            self.start += excess

    def slice_from(self, offset: int) -> bytes:
        index = max(offset - self.start, 0)
        return bytes(self.buffer[index:])

    def tail(self, size: int) -> bytes:
        return bytes(self.buffer[-size:])

    def page(self, after: int, *, page_size: int) -> LoginOutput:
        offset = min(max(after, self.start), self.end)
        start = offset - self.start
        data = bytes(self.buffer[start : start + page_size])
        return LoginOutput(
            offset=offset,
            end=offset + len(data),
            data=base64.b64encode(data).decode("ascii"),
        )


@dataclass(frozen=True, slots=True)
class _PromptReading:
    """Validated result of one ``LoginTerminal.read_prompt`` pass."""

    typed_input: str | None = None
    terminal: bool = False
    interaction: LoginInteraction | None = None

    @classmethod
    def parse(cls, raw: Mapping[str, object], *, kind: HarnessKind) -> _PromptReading:
        raw_input = raw.get("input")
        typed_input = raw_input if isinstance(raw_input, str) and 0 < len(raw_input) <= 64 else None
        if raw.get("terminal") is True:
            return cls(typed_input=typed_input, terminal=True)
        raw_interaction = raw.get("interaction")
        if raw_interaction is None:
            return cls(typed_input=typed_input)
        try:
            interaction = parse_login_interaction(raw_interaction)
        except (ValidationError, TypeError, ValueError):
            logger.warning("the %s image read an interaction that is not one", kind.value)
            return cls(typed_input=typed_input)
        if isinstance(interaction, TerminalInteraction):
            return cls(typed_input=typed_input, terminal=True)
        return cls(typed_input=typed_input, interaction=interaction)


@dataclass(eq=False)
class _Flow:
    id: UUID
    kind: HarnessKind
    started_at: datetime
    expires_at: datetime
    deadline: float
    columns: int
    rows: int
    terminal_only: bool
    phase: _FlowPhase = field(default_factory=_StartingPhase)
    # Bumped on every change of state or interaction.
    version: int = 0
    output: _OutputWindow = field(default_factory=_OutputWindow)
    # Prompts are read from here on: what came before was answered.
    read_from: int = 0
    unread_since: float = 0.0
    typed: set[str] = field(default_factory=set[str])
    unsupported_login: bool = False
    terminal: LoginTerminal | None = None
    task: asyncio.Task[None] | None = None
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    waiters: set[asyncio.Future[None]] = field(default_factory=set[asyncio.Future[None]])

    @property
    def state(self) -> LoginState:
        match self.phase:
            case _StartingPhase():
                return "starting"
            case _WaitingPhase():
                return "waiting"
            case _VerifyingPhase():
                return "verifying"
            case _SucceededPhase():
                return "succeeded"
            case _CancelledPhase():
                return "cancelled"
            case _FailedPhase():
                return "failed"

    @property
    def interaction(self) -> LoginInteraction | None:
        return self.phase.interaction if isinstance(self.phase, _WaitingPhase) else None

    @property
    def finished_at(self) -> float | None:
        if isinstance(self.phase, (_SucceededPhase, _CancelledPhase, _FailedPhase)):
            return self.phase.finished_at
        return None

    @property
    def finished(self) -> bool:
        return isinstance(self.phase, (_SucceededPhase, _CancelledPhase, _FailedPhase))

    @property
    def output_end(self) -> int:
        return self.output.end

    def wake(self) -> None:
        for waiter in self.waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def wait_change(self, timeout: float | None) -> bool:
        """Whether state or output changed within ``timeout`` seconds (``None`` waits on)."""
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.waiters.add(waiter)
        try:
            await asyncio.wait_for(waiter, timeout)
            return True
        except TimeoutError:
            return False
        finally:
            self.waiters.discard(waiter)

    def _changed(self) -> None:
        self.version += 1
        self.wake()

    def begin_verifying(self, now: float) -> None:
        self.phase = _VerifyingPhase()
        self.read_from = self.output.end
        self.unread_since = now
        self._changed()

    def offer_interaction(self, interaction: LoginInteraction, *, expected_read_from: int) -> bool:
        if (
            self.finished
            or self.read_from != expected_read_from
            or isinstance(self.interaction, TerminalInteraction)
            or interaction == self.interaction
        ):
            return False
        self.phase = _WaitingPhase(interaction)
        self._changed()
        return True

    def offer_terminal(self, *, expected_read_from: int | None = None) -> bool:
        if self.finished or (
            expected_read_from is not None and self.read_from != expected_read_from
        ):
            return False
        self.phase = _WaitingPhase(TerminalInteraction(columns=self.columns, rows=self.rows))
        self._changed()
        return True

    def resize_terminal(self, columns: int, rows: int) -> bool:
        if self.finished or not isinstance(self.phase, _WaitingPhase):
            return False
        self.columns, self.rows = columns, rows
        self.phase = _WaitingPhase(TerminalInteraction(columns=columns, rows=rows))
        self._changed()
        return True

    def finish(self, state: Literal["succeeded", "cancelled"], now: float) -> bool:
        if self.finished:
            return False
        self.phase = _SucceededPhase(now) if state == "succeeded" else _CancelledPhase(now)
        self._changed()
        return True

    def fail(self, failure: LoginFailure, message: str, now: float) -> bool:
        if self.finished:
            return False
        self.phase = _FailedPhase(failure=failure, message=message, finished_at=now)
        self._changed()
        return True

    def snapshot(self) -> LoginFlow:
        failure: LoginFailure | None = None
        message: str | None = None
        interaction: LoginInteraction | None = None
        match self.phase:
            case _StartingPhase():
                state: LoginState = "starting"
            case _WaitingPhase(interaction=waiting_interaction):
                state = "waiting"
                interaction = waiting_interaction
            case _VerifyingPhase():
                state = "verifying"
            case _SucceededPhase():
                state = "succeeded"
            case _CancelledPhase():
                state = "cancelled"
            case _FailedPhase(failure=failed_code, message=failed_msg):
                state = "failed"
                failure = failed_code
                message = failed_msg
        return LoginFlow(
            id=self.id,
            kind=self.kind,
            state=state,
            interaction=interaction,
            failure=failure,
            message=message,
            output_end=self.output.end,
            started_at=self.started_at,
            expires_at=self.expires_at,
        )


async def _wait(event: asyncio.Event, timeout: float | None) -> bool:
    """Whether ``event`` was set within ``timeout`` seconds (``None`` waits on)."""
    if event.is_set():
        return True
    try:
        await asyncio.wait_for(event.wait(), timeout)
    except TimeoutError:
        return False
    return True


def _close_unwanted(opening: asyncio.Future[LoginTerminal]) -> None:
    """Close a terminal that opened after its flow had been given up."""
    if opening.cancelled() or opening.exception() is not None:
        return
    threading.Thread(target=opening.result().close, name="login-close", daemon=True).start()


class LoginFlows:
    """The sign-ins of one proxy process: at most one running per kind."""

    def __init__(
        self,
        config: SandboxConfig,
        terminals: LoginTerminals,
        *,
        policy: LoginPolicy | None = None,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.config = config
        self.policy = policy or LoginPolicy()
        self._terminals = terminals
        self._environ = os.environ if environ is None else environ
        self._clock = clock
        self._flows: dict[UUID, _Flow] = {}
        self._managed_locks: dict[HarnessKind, asyncio.Lock] = {}

    def _managed_lock(self, kind: HarnessKind) -> asyncio.Lock:
        lock = self._managed_locks.get(kind)
        if lock is None:
            lock = asyncio.Lock()
            self._managed_locks[kind] = lock
        return lock

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Remove login containers an earlier run of this proxy left behind."""
        try:
            removed = await asyncio.to_thread(self._terminals.remove_leftovers)
        except Exception:  # noqa: BLE001 - a host without Docker still serves the rest
            logger.warning("could not look for leftover login containers", exc_info=True)
            return
        if removed:
            logger.info("removed %s leftover login container(s)", removed)

    async def shutdown(self) -> None:
        """End every running flow and remove its container."""
        tasks = [flow.task for flow in self._flows.values() if flow.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A flow whose task never got to run was not told it ended.
        for flow in self._flows.values():
            self._fail(flow, "interrupted")
            await self._close(flow)

    # ------------------------------------------------------------------
    # API
    # ------------------------------------------------------------------

    async def begin(self, kind: HarnessKind, request: StartLogin) -> LoginFlow:
        """Start a sign-in of ``kind`` and answer at once with its flow."""
        self._require_managed(kind)
        now = time.monotonic()
        self._forget_old(now)
        if any(flow.kind is kind and not flow.finished for flow in self._flows.values()):
            raise DomainError(
                ErrorCode.LOGIN_IN_PROGRESS,
                f"a sign-in of {kind.value} is already running",
                details={"kind": kind.value},
            )
        started_at = self._clock()
        flow = _Flow(
            id=uuid4(),
            kind=kind,
            started_at=started_at,
            expires_at=started_at + timedelta(seconds=self.policy.lifetime),
            deadline=now + self.policy.lifetime,
            columns=request.columns or self.policy.columns,
            rows=request.rows or self.policy.rows,
            terminal_only=request.terminal,
            unread_since=now,
        )
        self._flows[flow.id] = flow
        flow.task = asyncio.create_task(self._run(flow))
        logger.info("sign-in %s of %s started", flow.id, kind.value)
        return self._snapshot(flow)

    def get(self, kind: HarnessKind, login_id: UUID) -> LoginFlow:
        return self._snapshot(self._flow(kind, login_id))

    def list(self, kind: HarnessKind) -> tuple[LoginFlow, ...]:
        """The kind's flows this process still knows, newest first."""
        self._forget_old(time.monotonic())
        flows = [flow for flow in self._flows.values() if flow.kind is kind]
        flows.sort(key=lambda flow: flow.started_at, reverse=True)
        return tuple(self._snapshot(flow) for flow in flows)

    async def answer(self, kind: HarnessKind, login_id: UUID, answer: LoginAnswer) -> LoginFlow:
        """Answer the waiting flow's interaction."""
        flow = self._flow(kind, login_id)
        terminal = flow.terminal
        if terminal is None or not isinstance(flow.phase, _WaitingPhase):
            raise DomainError(ErrorCode.INVALID_STATE, "the sign-in is not waiting for an answer")
        interaction = flow.phase.interaction
        if isinstance(interaction, CredentialsInteraction):
            names = [item.name for item in interaction.fields]
            if answer.input is not None or answer.columns is not None:
                raise DomainError(ErrorCode.INVALID_STATE, "the sign-in asks for field values")
            if sorted(answer.fields) != sorted(names):
                raise DomainError(ErrorCode.INVALID_STATE, "answer every field the sign-in names")
            values = [answer.fields[name] for name in names]
            if any(not value or not value.isprintable() for value in values):
                raise DomainError(ErrorCode.INVALID_STATE, "a field value is one line of text")
            flow.begin_verifying(time.monotonic())
            await self._type(flow, terminal, "".join(value + "\r" for value in values))
        elif isinstance(interaction, TerminalInteraction):
            if answer.fields:
                raise DomainError(ErrorCode.INVALID_STATE, "the sign-in asks for terminal input")
            if answer.columns is not None and answer.rows is not None:
                flow.resize_terminal(answer.columns, answer.rows)
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(terminal.resize, flow.columns, flow.rows)
            if answer.input:
                await self._type(flow, terminal, answer.input)
        else:
            raise DomainError(ErrorCode.INVALID_STATE, "this step of the sign-in takes no answer")
        return self._snapshot(flow)

    async def cancel(self, kind: HarnessKind, login_id: UUID) -> LoginFlow:
        """End the flow without a login; a finished flow stays as it is."""
        flow = self._flow(kind, login_id)
        async with self._managed_lock(kind):
            cancelled = self._finish(flow, "cancelled")
        if cancelled:
            await self._close(flow)
        return self._snapshot(flow)

    def output(self, kind: HarnessKind, login_id: UUID, after: int = 0) -> LoginOutput:
        """What the flow's CLI wrote after byte ``after``, a page at most."""
        return self._page(self._flow(kind, login_id), after)

    async def events(
        self, kind: HarnessKind, login_id: UUID, after: int = 0, *, keepalive: float = 15.0
    ) -> AsyncIterator[LoginFlow | LoginOutput | None]:
        """The flow now, then every change of it and every piece of output
        after byte ``after``, until it has finished; ``None`` when nothing
        happened for ``keepalive`` seconds."""
        flow = self._flow(kind, login_id)
        sent = -1
        position = max(after, 0)
        while True:
            if flow.version != sent:
                sent = flow.version
                yield self._snapshot(flow)
            while position < flow.output_end:
                page = self._page(flow, position)
                position = page.end
                yield page
            if flow.version != sent:
                continue
            if flow.finished:
                return
            if not await flow.wait_change(keepalive):
                yield None

    async def sign_out(self, kind: HarnessKind) -> bool:
        """Remove the kind's managed login and run its CLI's logout command on
        a copy of it where it has one; whether there was a managed login.
        A login under ``$HOME`` or a configured file is never touched."""
        managed = self.config.managed_logins()
        if managed is None:
            return False
        async with self._managed_lock(kind):
            login = await asyncio.to_thread(managed.take, kind)
        if login is None:
            return False
        logger.info("managed login of %s removed", kind.value)
        try:
            await asyncio.to_thread(self._terminals.logout, kind, login)
        except Exception:  # noqa: BLE001 - the login is removed whatever the CLI did
            logger.warning("the %s logout command could not be run", kind.value, exc_info=True)
        return True

    # ------------------------------------------------------------------
    # One flow
    # ------------------------------------------------------------------

    async def _run(self, flow: _Flow) -> None:
        try:
            opening = asyncio.ensure_future(
                asyncio.to_thread(
                    self._terminals.open, flow.kind, columns=flow.columns, rows=flow.rows
                )
            )
            try:
                terminal = await asyncio.shield(opening)
            except asyncio.CancelledError:
                # The container may still come up; it must not be left running.
                opening.add_done_callback(_close_unwanted)
                raise
            except DomainError as exc:
                logger.warning("sign-in %s could not start: %s", flow.id, exc.message)
                self._fail(flow, "start_failed", public_message(exc.code, details=exc.details))
                return
            if flow.finished:
                await asyncio.to_thread(terminal.close)
                return
            flow.terminal = terminal
            threading.Thread(
                target=self._pump,
                args=(flow, terminal, asyncio.get_running_loop()),
                name=f"login-{flow.kind.value}",
                daemon=True,
            ).start()
            if flow.terminal_only:
                flow.offer_terminal()
            prompts = asyncio.create_task(self._read_prompts(flow, terminal))
            try:
                await self._watch(flow, terminal)
            finally:
                prompts.cancel()
                try:
                    await prompts
                except asyncio.CancelledError:
                    pass
                except Exception:  # noqa: BLE001 - prompt reader must not mask _watch()
                    logger.debug("sign-in %s prompt reader failed", flow.id, exc_info=True)
        except asyncio.CancelledError:
            self._fail(flow, "interrupted")
            raise
        except Exception:
            logger.exception("sign-in %s failed", flow.id)
            self._fail(flow, "start_failed")
        finally:
            await asyncio.shield(self._close(flow))

    def _pump(self, flow: _Flow, terminal: LoginTerminal, loop: asyncio.AbstractEventLoop) -> None:
        """Thread; hands the CLI's output to the loop until the terminal closes."""
        with contextlib.suppress(RuntimeError):  # the loop closed under a late read
            try:
                while data := terminal.read():
                    loop.call_soon_threadsafe(self._received, flow, data)
            except Exception:  # noqa: BLE001 - a broken stream is an ended one
                logger.debug("sign-in %s lost its terminal", flow.id, exc_info=True)
            loop.call_soon_threadsafe(flow.ended.set)

    def _received(self, flow: _Flow, data: bytes) -> None:
        flow.output.append(data, limit=self.policy.output_limit)
        flow.wake()

    async def _watch(self, flow: _Flow, terminal: LoginTerminal) -> None:
        """Look for the login file until the CLI ends or the flow's time is up."""
        while not flow.finished:
            remaining = flow.deadline - time.monotonic()
            if remaining <= 0:
                self._fail(flow, "expired")
                return
            ended = await _wait(flow.ended, min(self.policy.file_interval, remaining))
            if flow.finished:
                return
            login = await asyncio.to_thread(terminal.login_file)
            if flow.finished:
                return
            # Only the latest look counts: an earlier one may have met a half-written file.
            flow.unsupported_login = False
            if login is not None and await self._adopt(flow, login):
                return
            if ended:
                status = await asyncio.to_thread(terminal.exit_status)
                self._fail(flow, self._ending(flow, status))
                return

    async def _adopt(self, flow: _Flow, login: bytes) -> bool:
        """Keep ``login`` as the kind's managed login when it is one."""
        managed = self.config.managed_logins()
        if managed is None:  # pragma: no cover - begin() refused the flow
            return False
        async with self._managed_lock(flow.kind):
            if flow.finished:
                return False
            try:
                await asyncio.to_thread(managed.adopt, flow.kind, login)
            except MissingLogin:
                return False
            except (OSError, ValueError) as exc:
                # Never the content: only that the file could not be used.
                logger.info("sign-in %s wrote a login that is not usable (%s)", flow.id, type(exc))
                flow.unsupported_login = True
                return False
            self._finish(flow, "succeeded")
        return True

    def _ending(self, flow: _Flow, status: int | None) -> LoginFailure:
        """Why a CLI that ended left no usable login."""
        if flow.unsupported_login:
            return "unsupported_login"
        if status not in (0, None) and b"No module named" in flow.output.tail(4096):
            return "unsupported_image"
        return "no_login"

    async def _read_prompts(self, flow: _Flow, terminal: LoginTerminal) -> None:
        """Have the image read what the CLI's output asks for, as it arrives."""
        parsed_end = 0
        while not flow.finished and not isinstance(flow.interaction, TerminalInteraction):
            if (
                flow.interaction is None
                and time.monotonic() >= flow.unread_since + self.policy.terminal_after
            ):
                flow.offer_terminal()
                break
            if flow.output_end <= parsed_end:
                patience = None
                if flow.interaction is None:
                    patience = max(
                        flow.unread_since + self.policy.terminal_after - time.monotonic(), 0
                    )
                if not await flow.wait_change(patience) and flow.interaction is None:
                    flow.offer_terminal()
                continue
            first = time.monotonic()
            while True:
                seen_end = flow.output_end
                if not await flow.wait_change(self.policy.quiet):
                    break
                if flow.finished or isinstance(flow.interaction, TerminalInteraction):
                    return
                if flow.output_end == seen_end:
                    break
                if time.monotonic() - first >= self.policy.read_latest:
                    break
            read_from = flow.read_from
            parsed_end = flow.output_end
            if parsed_end <= read_from:
                continue
            text = plain_text(flow.output.slice_from(read_from))[-self.policy.prompt_limit :]
            try:
                reading = await asyncio.to_thread(terminal.read_prompt, text)
            except Exception:  # noqa: BLE001 - a broken parse still allows terminal fallback
                logger.debug("sign-in %s could not parse prompt", flow.id, exc_info=True)
                continue
            if reading is not None:
                parsed = _PromptReading.parse(reading, kind=flow.kind)
                await self._apply(flow, terminal, parsed, expected_read_from=read_from)

    async def _apply(
        self,
        flow: _Flow,
        terminal: LoginTerminal,
        reading: _PromptReading | Mapping[str, object],
        *,
        expected_read_from: int,
    ) -> None:
        if flow.finished or flow.read_from != expected_read_from:
            return
        parsed = (
            reading
            if isinstance(reading, _PromptReading)
            else _PromptReading.parse(reading, kind=flow.kind)
        )
        if parsed.typed_input is not None and parsed.typed_input not in flow.typed:
            flow.typed.add(parsed.typed_input)
            await self._type(flow, terminal, parsed.typed_input)
        if parsed.terminal:
            flow.offer_terminal(expected_read_from=expected_read_from)
            return
        if parsed.interaction is not None:
            flow.offer_interaction(parsed.interaction, expected_read_from=expected_read_from)

    async def _type(self, flow: _Flow, terminal: LoginTerminal, text: str) -> None:
        try:
            await asyncio.to_thread(terminal.write, text.encode("utf-8"))
        except Exception:  # noqa: BLE001 - a CLI that is gone ends the flow by itself
            logger.debug("sign-in %s could not be typed into", flow.id, exc_info=True)

    async def _close(self, flow: _Flow) -> None:
        terminal, flow.terminal = flow.terminal, None
        if terminal is not None:
            try:
                await asyncio.to_thread(terminal.close)
            except Exception:  # noqa: BLE001
                logger.warning("sign-in %s could not be cleaned up", flow.id, exc_info=True)

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    def _fail(self, flow: _Flow, failure: LoginFailure, message: str | None = None) -> bool:
        changed = flow.fail(failure, message or _FAILURES[failure], time.monotonic())
        if changed:
            logger.info("sign-in %s of %s %s", flow.id, flow.kind.value, failure)
        return changed

    def _finish(self, flow: _Flow, state: Literal["succeeded", "cancelled"]) -> bool:
        changed = flow.finish(state, time.monotonic())
        if changed:
            logger.info("sign-in %s of %s %s", flow.id, flow.kind.value, state)
        return changed

    def _snapshot(self, flow: _Flow) -> LoginFlow:
        return flow.snapshot()

    def _page(self, flow: _Flow, after: int) -> LoginOutput:
        return flow.output.page(after, page_size=self.policy.output_page)

    def _flow(self, kind: HarnessKind, login_id: UUID) -> _Flow:
        self._forget_old(time.monotonic())
        flow = self._flows.get(login_id)
        if flow is None or flow.kind is not kind:
            raise DomainError(ErrorCode.NOT_FOUND, "no such sign-in")
        return flow

    def _forget_old(self, now: float) -> None:
        for login_id, flow in list(self._flows.items()):
            if flow.finished_at is not None and now - flow.finished_at > self.policy.keep_finished:
                del self._flows[login_id]

    def _require_managed(self, kind: HarnessKind) -> ManagedLogins:
        """The managed logins a sign-in of ``kind`` would be kept in."""
        managed = self.config.managed_logins_for(kind, self._environ)
        if managed is None:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                f"a sign-in would not become the login of {kind.value} on this host",
                details={"kind": kind.value},
            )
        return managed
