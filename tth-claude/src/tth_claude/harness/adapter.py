"""Claude Code HarnessAdapter — SDK-managed ClaudeSDKClient per conversation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast
from uuid import UUID, uuid4

from claude_agent_sdk import ClaudeSDKClient, PermissionUpdate, SystemMessage
from claude_agent_sdk.types import PermissionRuleValue
from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import ApprovalDecision, ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.events import HarnessEvent, InteractionRequestedPayload
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
)
from tth_types.mcp import claude_mcp_servers

from tth_claude.harness.compatibility import (
    ClaudeReleaseRecord,
    enforce_published_operation,
)
from tth_claude.harness.normalizer import ClaudeNormalizer
from tth_claude.harness.probe import CLAUDE_MODES, probe_claude
from tth_claude.harness.rtk_hook import build_pre_tool_use_hook
from tth_claude.harness.schemas import (
    ClaudeCommandLifecycle,
    ClaudeResultMessage,
    ClaudeSystemMessage,
    parse_claude_message,
)
from tth_claude.shared.questions import canonical_answer_values, canonical_questions

if TYPE_CHECKING:
    from claude_agent_sdk.types import McpServerConfig

logger = logging.getLogger(__name__)

ClientFactory = Callable[[Any], Any]
_ClaudeEffort = Literal["low", "medium", "high", "max"]
_PermissionMode = Literal["default", "acceptEdits", "plan", "bypassPermissions"]
_MODE_IDS = frozenset(mode.id for mode in CLAUDE_MODES)
# How long the adapter holds a native turn's result for the CLI to report its
# turn's user messages ended (``command_lifecycle``). The reports come within
# milliseconds; past this the turn ends on the result it holds.
_LIFECYCLE_TIMEOUT = 30.0
# How long a new turn waits for the CLI to end the user messages an ended turn
# left behind. Each is interrupted as it starts, so they end within seconds.
_LEFTOVER_TIMEOUT = 60.0
# The ``command_lifecycle`` states after which a user message is done with.
_FINAL_STATES = frozenset({"completed", "cancelled"})
# Stream failures in a row (no message between them) the reader retries.
_STREAM_RETRIES = 3


def _claude_effort(value: str | None) -> _ClaudeEffort | None:
    return cast(_ClaudeEffort | None, value)


def _permission_mode(config: HarnessConfiguration) -> _PermissionMode:
    """The SDK permission mode a configuration names; yolo alone bypasses.

    No mode and an empty one both mean the default, as they do to the proxy.
    """
    mode = config.mode or "default"
    if config.yolo:
        if mode != "default":
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "Claude yolo already bypasses permissions; it takes no other mode",
                details={"mode": config.mode},
            )
        return "bypassPermissions"
    if mode not in _MODE_IDS:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "unsupported Claude mode",
            details={"mode": config.mode},
        )
    return cast(_PermissionMode, mode)


def _grant_key(tool_name: str, tool_input: dict[str, Any]) -> str:
    """A session grant's identity: the tool with this input.

    Narrower than a CLI prefix rule on purpose: like Codex's
    ``acceptForSession``, allowing a command for the session allows that
    command, not every command the tool can run. The model's free-text
    ``description`` of a call is not part of what was approved.
    """
    return json.dumps([tool_name, _grant_material(tool_input)], sort_keys=True, default=str)


def _grant_material(tool_input: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in tool_input.items() if key != "description"}


def _session_permission_update(
    tool_name: str, tool_input: dict[str, Any]
) -> PermissionUpdate | None:
    """The CLI rule mirroring an ALLOW_SESSION grant, or None when none is exact.

    The CLI's own suggestions are never forwarded: a prefix rule, a bare tool
    rule or an extra directory would let the CLI approve, unasked and
    unaudited, calls the user never saw. That matters in ``acceptEdits``,
    where the PreToolUse hook leaves file edits to the CLI's own check. A CLI
    rule may only be as narrow as ``_grant_key``: the same tool with this
    input. File-tool rules pin a path, not the edit, so they are never exact;
    a Bash rule is exact only for a call that is nothing but its command, and
    a command with ``*`` would read as a wildcard. Without a rule the
    adapter's own grant still covers repeats (the hook's forced ask routes
    them to ``can_use_tool``).
    """
    if tool_name != "Bash":
        return None
    command = tool_input.get("command")
    if (
        not isinstance(command, str)
        or not command.strip()
        or "*" in command
        or _grant_material(tool_input) != {"command": command}
    ):
        return None
    return PermissionUpdate(
        type="addRules",
        rules=[PermissionRuleValue(tool_name="Bash", rule_content=command)],
        behavior="allow",
        destination="session",
    )


def _sdk_mcp_servers(config: HarnessConfiguration) -> dict[str, McpServerConfig]:
    """The shared HTTP mapping already matches ``McpHttpServerConfig``; tth_types
    cannot name the SDK type, so the cast lives here."""
    return cast("dict[str, McpServerConfig]", claude_mcp_servers(config))


class ClaudeAdapter:
    """SDK-managed Claude adapter. One instance per conversation runtime."""

    kind: HarnessKind = HarnessKind.CLAUDE
    sdk_managed: ClassVar[Literal[True]] = True

    def __init__(self, *, client_factory: ClientFactory | None = None) -> None:
        self._client_factory = client_factory
        self._client: Any | None = None
        self._options: Any | None = None
        self._normalizer = ClaudeNormalizer()
        self._release: ClaudeReleaseRecord | None = None
        self._capabilities: HarnessCapabilities | None = None
        self._session: HarnessSession | None = None
        self._event_q: asyncio.Queue[HarnessEvent | HarnessInteractionRequest | None] = (
            asyncio.Queue()
        )
        self._pending_interactions: dict[UUID, asyncio.Future[InteractionAnswer]] = {}
        # Calls allowed for the session (``_grant_key``). The PreToolUse hook's
        # forced ask skips the CLI's rule check, so the adapter keeps them.
        self._session_grants: set[str] = set()
        self._closed = False
        self._native_session_id: str | None = None
        # The model the SDK client is currently set to; a per-turn override
        # switches it and the next turn without one switches back.
        self._active_model: str | None = None
        # The CLI reports each user message's lifecycle under the uuid the
        # adapter gives it (``command_lifecycle``: queued, started, completed,
        # cancelled). The active turn's messages not yet ended: its prompt and
        # its steers. The turn ends once none is left.
        self._turn_commands: set[str] = set()
        # Whether the CLI reported any of the turn's messages: a CLI that
        # reports none leaves each result to end the turn.
        self._turn_reported = False
        # Messages an ended turn left; the native turns the CLI runs for them
        # belong to no turn, and each is interrupted as it starts.
        self._leftovers: set[str] = set()
        self._no_leftovers = asyncio.Event()
        self._no_leftovers.set()
        self._leftover_stop_sent = False
        # Messages the CLI reported started and not yet ended.
        self._started: set[str] = set()
        # A native turn's result, held while the turn's messages still run: it
        # ends the turn once they end, or continues it when another starts.
        self._held: ClaudeResultMessage | None = None
        self._held_timer: asyncio.TimerHandle | None = None
        # The one reader of the CLI's messages, from the first turn to close.
        self._reader_task: asyncio.Task[None] | None = None
        # Set by an interrupt; a new turn clears it. It stops a turn whose
        # prompt has not reached the CLI yet.
        self._interrupted = asyncio.Event()

    def set_redaction_patterns(self, patterns: tuple[str, ...]) -> None:
        self._normalizer.set_redaction_patterns(patterns)

    def import_seen(
        self,
        native_ids: frozenset[str],
        stream_offsets: frozenset[str],
    ) -> None:
        self._normalizer.import_seen(native_ids, stream_offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return self._normalizer.export_seen()

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        caps, release = await probe_claude(config)
        self._capabilities = caps
        self._release = release
        return caps

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        if self._release is None:
            raise DomainError(ErrorCode.INVALID_STATE, "claude adapter must be probed before start")
        enforce_published_operation(self._release, mode="create")
        cwd = request.launch.working_directory or request.configuration.working_directory
        session_id = str(uuid4())
        await self._connect(
            request.configuration,
            cwd=cwd,
            resume=None,
            session_id=session_id,
        )
        self._native_session_id = session_id
        self._normalizer.set_session(session_id, resync=False)
        session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.CLAUDE,
            native_session_id=session_id,
            model=request.configuration.model,
            mode=request.configuration.mode,
            effort=request.configuration.effort,
        )
        self._session = session
        self._active_model = session.model
        return session

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        if self._release is None:
            raise DomainError(
                ErrorCode.INVALID_STATE, "claude adapter must be probed before resume"
            )
        enforce_published_operation(self._release, mode="resume")
        cwd = request.launch.working_directory or request.configuration.working_directory
        self._normalizer.set_session(request.native_session_id, resync=True)
        await self._connect(
            request.configuration,
            cwd=cwd,
            resume=request.native_session_id,
            session_id=None,
        )
        session_id = request.native_session_id
        self._native_session_id = session_id
        self._normalizer.set_session(session_id, resync=False)
        session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.CLAUDE,
            native_session_id=session_id,
            model=request.configuration.model,
            mode=request.configuration.mode,
            effort=request.configuration.effort,
        )
        self._session = session
        self._active_model = session.model
        return session

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        self._require_session(session)
        if self._client is None:
            raise DomainError(ErrorCode.INVALID_STATE, "claude client not connected")
        if self._normalizer.turn_active:
            # Refused before touching the running turn's interrupt signal.
            raise DomainError(ErrorCode.INVALID_STATE, "claude turn already active")
        # Only an interrupt sent from here on is this turn's.
        self._interrupted.clear()
        await self._await_leftovers()
        if self._closed or self._client is None:
            raise DomainError(ErrorCode.INVALID_STATE, "claude client not connected")
        if self._normalizer.turn_active:
            raise DomainError(ErrorCode.INVALID_STATE, "claude turn already active")
        assert self._session is not None
        target_model = request.model if request.model is not None else self._session.model
        if target_model != self._active_model:
            await self._client.set_model(target_model)
            self._active_model = target_model
        self._normalizer.begin_turn(request.turn_id)
        if self._interrupted.is_set():
            # Interrupted before its prompt reached the CLI: the turn ends here.
            self._normalizer.request_interrupt()
            self._emit_now(
                self._normalizer.fail_active_turn(
                    error_code="interrupted", message="claude turn interrupted"
                )
            )
            return
        self._ensure_reader()
        command = str(uuid4())
        self._turn_commands = {command}
        self._turn_reported = False
        try:
            await self._send(request.prompt, command, verbatim=False)
        except BaseException:
            # The caller learns from the error: the turn never started.
            self._turn_commands.clear()
            self._normalizer.fail_active_turn(error_code="provider_error", message="not sent")
            raise

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        """Send the steer to the CLI, which queues it as a user message.

        Claude Code hands a queued message to the model after the next tool
        result. A native turn that ends first is followed by one the CLI runs
        for the steer, which stays in the steered turn: the turn ends only once
        the CLI reports each of its messages ended (``_on_lifecycle``). CLI
        2.1.316 refuses a steer passed as PostToolUse hook context as a prompt
        injection, so the steer goes in as a real user message.
        """
        self._require_session(session)
        if self._release is None or not self._release.capabilities.supports_steer:
            return False
        enforce_published_operation(self._release, mode="steer")
        if not self._normalizer.turn_active or self._reader_task is None:
            return False
        command = str(uuid4())
        self._turn_commands.add(command)
        try:
            await self._send(request.prompt, command, verbatim=True)
        except BaseException:
            # The caller learns the steer failed: nothing waits for it.
            self._turn_commands.discard(command)
            self._leftovers.discard(command)
            raise
        return True

    async def _send(self, text: str, command: str, *, verbatim: bool) -> None:
        """Queue ``text`` as the user message ``command`` names.

        The CLI reports the message's lifecycle under that uuid. A verbatim
        (``client_composed``) message is handed over as written: the CLI
        neither runs a leading ``/`` as a command nor expands ``@path``
        mentions, which a steer must not do; a prompt keeps both.
        """
        assert self._client is not None
        message: dict[str, Any] = {
            "type": "user",
            "message": {"role": "user", "content": text},
            "parent_tool_use_id": None,
            "session_id": "default",
            "uuid": command,
        }
        if verbatim:
            message["client_composed"] = True

        async def _one() -> AsyncIterator[dict[str, Any]]:
            yield message

        await self._client.query(_one())

    async def _await_leftovers(self) -> None:
        """Wait for the CLI to end the messages an ended turn left behind.

        The new turn's prompt would queue behind their native turns, whose
        messages would land in it. Each is interrupted as it starts, so they
        end within seconds; a CLI that never reports one ended would hold
        every later turn, so past ``_LEFTOVER_TIMEOUT`` the turn starts anyway.
        """
        if self._no_leftovers.is_set():
            return
        try:
            await asyncio.wait_for(self._no_leftovers.wait(), _LEFTOVER_TIMEOUT)
        except TimeoutError:
            logger.warning(
                "claude never ended %d leftover user messages; starting the turn",
                len(self._leftovers),
            )
            self._started -= self._leftovers
            self._leftovers.clear()
            self._no_leftovers.set()
            self._leftover_stop_sent = False

    async def interrupt(self, session: HarnessSession) -> None:
        self._require_session(session)
        if self._release is not None and self._release.capabilities.supports_interrupt:
            enforce_published_operation(self._release, mode="interrupt")
        self._normalizer.request_interrupt()
        self._interrupted.set()
        for interaction_id, future in list(self._pending_interactions.items()):
            if not future.done():
                future.set_result(
                    InteractionAnswer(
                        interaction_id=interaction_id,
                        decision=ApprovalDecision.CANCEL,
                    )
                )
            del self._pending_interactions[interaction_id]
        if self._held is not None:
            # Between native turns nothing runs for the CLI to stop, and the
            # turn's steers would start one: the turn ends on its last result.
            self._finish_turn(self._held)
        if self._client is not None:
            try:
                await self._client.interrupt()
            except Exception:
                self._normalizer.cancel_interrupt()
                self._interrupted.clear()
                raise

    async def answer_interaction(
        self,
        session: HarnessSession,
        answer: InteractionAnswer,
    ) -> None:
        self._require_session(session)
        pending = self._pending_interactions.get(answer.interaction_id)
        if pending is None:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "no pending interaction for answer",
                details={"interaction_id": str(answer.interaction_id)},
            )
        del self._pending_interactions[answer.interaction_id]
        if not pending.done():
            pending.set_result(answer)

    def events(
        self,
        session: HarnessSession,
    ) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
        self._require_session(session)

        async def _gen() -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
            while True:
                item = await self._event_q.get()
                if item is None:
                    return
                yield item

        return _gen()

    async def close(self, session: HarnessSession) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_held_timer()
        # A submit waiting for leftovers wakes and finds the session closed.
        self._no_leftovers.set()
        if (
            self._reader_task is not None
            and self._reader_task is not asyncio.current_task()
            and not self._reader_task.done()
        ):
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
        self._reader_task = None
        if self._client is not None:
            disconnect = getattr(self._client, "disconnect", None)
            aexit = getattr(self._client, "__aexit__", None)
            if callable(disconnect):
                with contextlib.suppress(Exception):
                    result = disconnect()
                    if asyncio.iscoroutine(result):
                        await result
            elif callable(aexit):
                with contextlib.suppress(Exception):
                    result = aexit(None, None, None)
                    if asyncio.iscoroutine(result):
                        await result
            self._client = None
        for interaction_id, future in self._pending_interactions.items():
            if not future.done():
                future.set_result(
                    InteractionAnswer(
                        interaction_id=interaction_id,
                        decision=ApprovalDecision.CANCEL,
                    )
                )
        self._pending_interactions.clear()
        with contextlib.suppress(asyncio.QueueFull):
            self._event_q.put_nowait(None)

    async def _connect(
        self,
        config: HarnessConfiguration,
        *,
        cwd: str,
        resume: str | None,
        session_id: str | None,
    ) -> None:
        options = self._build_options(
            config,
            cwd=cwd,
            resume=resume,
            session_id=session_id,
        )
        self._options = options
        if self._client_factory is not None:
            client = self._client_factory(options)
        else:
            try:
                from claude_agent_sdk import ClaudeSDKClient
            except ImportError as exc:
                raise DomainError(
                    ErrorCode.PROVIDER_INCOMPATIBLE,
                    "claude-agent-sdk extra is not installed",
                    details={"extra": "claude"},
                ) from exc
            client = ClaudeSDKClient(options=options)
        connect = getattr(client, "connect", None)
        aenter = getattr(client, "__aenter__", None)
        if callable(connect):
            result = connect()
            if asyncio.iscoroutine(result):
                await result
        elif callable(aenter):
            entered = aenter()
            if asyncio.iscoroutine(entered):
                client = await entered
        self._client = client

    def _build_options(
        self,
        config: HarnessConfiguration,
        *,
        cwd: str,
        resume: str | None,
        session_id: str | None,
    ) -> Any:
        try:
            from claude_agent_sdk import ClaudeAgentOptions, HookMatcher
        except ImportError:
            # Fake factory path: return a simple namespace.
            options: dict[str, Any] = {
                "cwd": cwd,
                "model": config.model,
                "effort": config.effort,
                "resume": resume,
                "session_id": session_id,
                "permission_mode": _permission_mode(config),
                "cli_path": None,
                "mcp_servers": claude_mcp_servers(config),
            }
            options["can_use_tool"] = self._can_use_tool_yolo if config.yolo else self._can_use_tool
            return options
        permission_mode = _permission_mode(config)
        # The hook matches every tool, yolo included: it forces the broker ask
        # outside yolo, and in every mode it denies the tools of a native turn
        # that runs in no turn, which ``can_use_tool`` never sees in yolo or
        # for ``acceptEdits``' file edits.
        hook = build_pre_tool_use_hook(
            yolo=config.yolo,
            sandbox_policy=config.sandbox_policy is not None,
            cwd=config.working_directory,
            accept_edits=permission_mode == "acceptEdits",
            plan=permission_mode == "plan",
            turn_active=lambda: self._normalizer.turn_active,
        )
        return ClaudeAgentOptions(
            cwd=cwd,
            model=config.model,
            effort=_claude_effort(config.effort),
            resume=resume,
            session_id=session_id,
            permission_mode=permission_mode,
            can_use_tool=self._can_use_tool_yolo if config.yolo else self._can_use_tool,
            cli_path=None,
            # Avoid project/local auto-allow settings; user auth still applies via SDK login.
            setting_sources=[],
            mcp_servers=_sdk_mcp_servers(config),
            hooks={
                "PreToolUse": [
                    HookMatcher(matcher=None, hooks=[cast(Any, hook)]),
                ],
            },
        )

    def _ensure_reader(self) -> None:
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(self._read_native(), name="claude-native")

    async def _read_native(self) -> None:
        """Read the CLI's messages, one at a time, until the session closes.

        One reader that no wait ever cancels, so no message is lost between
        native turns. A failed stream fails the active turn and is read again;
        a protocol fault, or a stream that ends, ends the session.
        """
        failures = 0
        try:
            while not self._closed:
                try:
                    async for message in self._native_messages():
                        failures = 0
                        await self._on_native(message)
                except DomainError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    failures += 1
                    logger.warning("claude message stream failed: %s", exc)
                    self._end_turn(
                        self._normalizer.fail_active_turn(
                            error_code="provider_error", message=str(exc)
                        ),
                        stop=True,
                    )
                    if failures < _STREAM_RETRIES:
                        continue
                    raise DomainError(
                        ErrorCode.PROTOCOL_ERROR, "claude message stream keeps failing"
                    ) from exc
                if not self._closed:
                    raise DomainError(ErrorCode.PROTOCOL_ERROR, "claude message stream ended")
        except asyncio.CancelledError:
            return
        except DomainError as exc:
            logger.warning("claude response rejected: %s", exc.message)
            self._end_turn(
                self._normalizer.fail_active_turn(error_code=exc.code.value, message=exc.message)
            )
            # Protocol/schema faults make the stream unusable. Publish the
            # terminal event first, then let the runtime close this adapter.
            self._event_q.put_nowait(None)

    def _native_messages(self) -> AsyncIterator[Any]:
        """The CLI's messages, its ``command_lifecycle`` reports included.

        The SDK client drops message types it does not model, the lifecycle
        reports among them, so the adapter reads the SDK's raw stream
        (``_query``, of the pinned SDK) and parses the rest as the client
        does. A client that is not the SDK's streams its messages itself.
        """
        client = self._client
        if not isinstance(client, ClaudeSDKClient):
            return aiter(cast(Any, client).receive_messages())
        query = getattr(client, "_query", None)
        if query is None:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE, "claude SDK client exposes no message stream"
            )
        from claude_agent_sdk._internal.message_parser import parse_message

        async def _messages() -> AsyncIterator[Any]:
            async for data in query.receive_messages():
                if isinstance(data, dict) and data.get("type") == "command_lifecycle":
                    yield data
                    continue
                message = parse_message(data)
                if message is not None:
                    yield message

        return _messages()

    async def _on_native(self, message: Any) -> None:
        raw = self._coerce_message(message)
        if raw is None:
            return
        if raw.get("type") == "command_lifecycle":
            try:
                report = ClaudeCommandLifecycle.model_validate(raw)
            except Exception as exc:
                raise DomainError(
                    ErrorCode.UNSUPPORTED_NATIVE_EVENT,
                    f"unsupported claude command lifecycle: {exc}",
                ) from exc
            await self._on_lifecycle(report)
            return
        try:
            parsed = parse_claude_message(raw)
        except Exception as exc:
            raise DomainError(
                ErrorCode.UNSUPPORTED_NATIVE_EVENT,
                f"unsupported claude message: {exc}",
            ) from exc
        if not self._normalizer.turn_active:
            # A leftover's native turn (interrupted as it starts), or what
            # trails a turn that ended early. Its end lets the next one be
            # interrupted too.
            if isinstance(parsed, ClaudeResultMessage):
                self._leftover_stop_sent = False
            return
        if self._held is not None and not isinstance(parsed, ClaudeSystemMessage):
            # Another native turn of the turn runs: the held result was not its last.
            self._continue_held()
        if isinstance(parsed, ClaudeResultMessage):
            self._on_result(parsed)
            return
        await self._emit_many(self._normalizer.on_message(parsed))

    def _on_result(self, result: ClaudeResultMessage) -> None:
        """End the turn on a native turn's result, or hold it while its messages run."""
        if (
            self._normalizer.interrupt_requested
            or result.is_error
            or not self._turn_commands
            or not self._turn_reported
        ):
            if not self._turn_reported and self._turn_commands:
                logger.warning("claude reported no message lifecycle; its result ends the turn")
            self._finish_turn(result)
            return
        self._held = result
        # Its native turn is over: its message completes now, whatever follows.
        self._emit_now(self._normalizer.close_streams())
        self._held_timer = asyncio.get_running_loop().call_later(
            _LIFECYCLE_TIMEOUT, self._lifecycle_overdue, result
        )

    async def _on_lifecycle(self, report: ClaudeCommandLifecycle) -> None:
        command = report.command_uuid
        if command in self._turn_commands:
            self._turn_reported = True
        if report.state == "started":
            self._started.add(command)
            if command in self._turn_commands and self._held is not None:
                # The CLI runs the turn's next native turn for this steer.
                self._continue_held()
            elif command in self._leftovers:
                await self._stop_leftovers()
            return
        if report.state not in _FINAL_STATES:
            return
        self._started.discard(command)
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
        self._emit_now(self._normalizer.continue_after(held))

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
            events = self._normalizer.on_message(result)
        except DomainError as exc:
            logger.warning("claude result rejected: %s", exc.message)
            self._end_turn(
                self._normalizer.fail_active_turn(error_code=exc.code.value, message=exc.message)
            )
            self._event_q.put_nowait(None)
            return
        self._end_turn(events)

    def _end_turn(self, events: list[HarnessEvent], *, stop: bool = False) -> None:
        """Publish the turn's terminal events and leave its open messages to the drain.

        Messages of a turn the CLI never reported are not waited for: no
        report would end them either. ``stop`` interrupts at once whatever
        the CLI may still run for the turn, as after a failed stream.
        """
        self._held = None
        self._cancel_held_timer()
        self._emit_now(events)
        commands, self._turn_commands = self._turn_commands, set()
        if not commands or not self._turn_reported:
            return
        self._leftovers |= commands
        self._no_leftovers.clear()
        if stop:
            # The stream failed mid-turn: the CLI may still run its native turn.
            # (After a result none runs; a leftover is stopped as it starts.)
            asyncio.get_running_loop().create_task(self._interrupt_cli())

    async def _stop_leftovers(self) -> None:
        """Interrupt the native turn the CLI starts for leftover messages, once.

        The CLI may report several leftovers started for one native turn;
        that native turn's result lets the next one be interrupted.
        """
        if self._leftover_stop_sent:
            return
        self._leftover_stop_sent = True
        await self._interrupt_cli()

    async def _interrupt_cli(self) -> None:
        if self._client is None:
            return
        try:
            await self._client.interrupt()
        except Exception:  # noqa: BLE001
            logger.warning("claude leftover native turn not interrupted")

    def _cancel_held_timer(self) -> None:
        if self._held_timer is not None:
            self._held_timer.cancel()
            self._held_timer = None

    async def _can_use_tool(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        context: Any,
    ) -> Any:
        if not self._normalizer.turn_active:
            # A native turn the CLI runs for a leftover steer is no turn's.
            return self._to_permission_result(ApprovalDecision.CANCEL)
        if tool_name == "AskUserQuestion":
            # Asking is not a side effect: publish the questions themselves,
            # not an approval that cannot carry the answers.
            return await self._ask_user_question(tool_name, tool_input)
        if _grant_key(tool_name, tool_input) in self._session_grants:
            return self._to_permission_result(ApprovalDecision.ALLOW_ONCE)
        interaction_id = uuid4()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[InteractionAnswer] = loop.create_future()
        self._pending_interactions[interaction_id] = future
        tool_use_id = getattr(context, "tool_use_id", None)
        events = self._normalizer.on_permission_request(
            tool_name=tool_name,
            tool_input=tool_input,
            interaction_id=interaction_id,
            tool_use_id=tool_use_id if isinstance(tool_use_id, str) else None,
        )
        await self._publish_interaction(events, tool_name=tool_name)
        answer = await future
        if answer.decision is ApprovalDecision.CANCEL:
            # The deny's ``interrupt`` stops the CLI's turn; without the mark
            # its error result would end the turn as failed, not interrupted.
            self._normalizer.request_interrupt()
        if answer.decision is not ApprovalDecision.ALLOW_SESSION:
            return self._to_permission_result(answer.decision)
        self._session_grants.add(_grant_key(tool_name, tool_input))
        update = _session_permission_update(tool_name, tool_input)
        return self._to_permission_result(
            answer.decision, updated_permissions=None if update is None else [update]
        )

    async def _can_use_tool_yolo(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        context: Any,
    ) -> Any:
        del context
        if not self._normalizer.turn_active:
            return self._to_permission_result(ApprovalDecision.CANCEL)
        if tool_name != "AskUserQuestion":
            return self._to_permission_result(
                ApprovalDecision.ALLOW_ONCE,
                updated_input=tool_input,
            )
        return await self._ask_user_question(tool_name, tool_input)

    async def _ask_user_question(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
    ) -> Any:
        interaction_id = uuid4()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[InteractionAnswer] = loop.create_future()
        self._pending_interactions[interaction_id] = future
        questions_obj = tool_input.get("questions")
        questions: list[dict[str, Any]] = []
        if isinstance(questions_obj, list):
            for item in cast(list[object], questions_obj):
                if isinstance(item, dict):
                    questions.append(
                        {str(key): value for key, value in cast(dict[object, object], item).items()}
                    )
        canonical = canonical_questions(questions)
        events = self._normalizer.on_question_request(
            questions=canonical,
            interaction_id=interaction_id,
        )
        await self._publish_interaction(events, tool_name=tool_name)
        answer = await future
        if answer.decision is ApprovalDecision.CANCEL:
            return self._to_permission_result(ApprovalDecision.CANCEL)
        values = canonical_answer_values(answer, canonical)
        updated_input = {
            **tool_input,
            "answers": {
                question.question: ", ".join(values[question.id]) for question in canonical
            },
        }
        return self._to_permission_result(
            ApprovalDecision.ALLOW_ONCE,
            updated_input=updated_input,
        )

    async def _publish_interaction(
        self,
        events: list[HarnessEvent],
        *,
        tool_name: str,
    ) -> None:
        for event in events:
            if isinstance(event, InteractionRequestedPayload):
                await self._event_q.put(
                    HarnessInteractionRequest(
                        payload=event,
                        provider_correlation={"tool_name": tool_name},
                    )
                )
            else:
                await self._event_q.put(event)

    def _to_permission_result(
        self,
        decision: ApprovalDecision | None,
        *,
        updated_input: dict[str, Any] | None = None,
        updated_permissions: list[PermissionUpdate] | None = None,
    ) -> Any:
        """The SDK answer for a decision; only ALLOW_SESSION carries updates."""
        if decision is not ApprovalDecision.ALLOW_SESSION:
            updated_permissions = None
        try:
            from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
        except ImportError:
            if decision in {ApprovalDecision.ALLOW_ONCE, ApprovalDecision.ALLOW_SESSION}:
                result: dict[str, Any] = {"behavior": "allow"}
                if updated_input is not None:
                    result["updatedInput"] = updated_input
                if updated_permissions is not None:
                    result["updatedPermissions"] = [u.to_dict() for u in updated_permissions]
                return result
            return {
                "behavior": "deny",
                "message": "denied",
                "interrupt": decision is ApprovalDecision.CANCEL,
            }
        if decision in {ApprovalDecision.ALLOW_ONCE, ApprovalDecision.ALLOW_SESSION}:
            return PermissionResultAllow(
                updated_input=updated_input, updated_permissions=updated_permissions
            )
        return PermissionResultDeny(
            message="denied by talktoharnesses",
            interrupt=decision is ApprovalDecision.CANCEL,
        )

    def _coerce_message(self, message: Any) -> dict[str, Any] | None:
        if isinstance(message, dict):
            return {str(k): v for k, v in cast(dict[object, object], message).items()}
        # Dataclass-style SDK messages (prefer explicit shapes over model_dump).
        name = type(message).__name__
        if name in {"RateLimitEvent"}:
            # Advisory SDK events; not part of the turn message model.
            return None
        if name == "ConversationResetMessage":
            # ``/clear`` and the like replace the transcript, and the messages
            # after it carry a new native session the binding cannot follow.
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                "claude conversation was reset (for example by /clear); "
                "the session's native transcript is gone",
                details={"session_id": getattr(message, "session_id", None)},
            )
        if name == "ResultMessage":
            return {
                "type": "result",
                "subtype": getattr(message, "subtype", "success"),
                "session_id": getattr(message, "session_id", ""),
                "is_error": bool(getattr(message, "is_error", False)),
                "duration_ms": int(getattr(message, "duration_ms", 0) or 0),
                "duration_api_ms": int(getattr(message, "duration_api_ms", 0) or 0),
                "num_turns": int(getattr(message, "num_turns", 0) or 0),
                "stop_reason": getattr(message, "stop_reason", None),
                "total_cost_usd": getattr(message, "total_cost_usd", None),
                "usage": getattr(message, "usage", None),
                "model_usage": getattr(message, "model_usage", None),
                "result": getattr(message, "result", None),
                "errors": getattr(message, "errors", None),
            }
        if name == "AssistantMessage":
            content_out: list[dict[str, Any]] = []
            for block in getattr(message, "content", []) or []:
                bname = type(block).__name__
                if bname == "TextBlock":
                    content_out.append({"type": "text", "text": getattr(block, "text", "")})
                elif bname == "ThinkingBlock":
                    content_out.append(
                        {"type": "thinking", "thinking": getattr(block, "thinking", "")}
                    )
                elif bname == "ToolUseBlock":
                    content_out.append(
                        {
                            "type": "tool_use",
                            "id": getattr(block, "id", ""),
                            "name": getattr(block, "name", ""),
                            "input": getattr(block, "input", {}) or {},
                        }
                    )
                elif bname == "ToolResultBlock":
                    content_out.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": getattr(block, "tool_use_id", ""),
                            "content": getattr(block, "content", None),
                            "is_error": getattr(block, "is_error", None),
                        }
                    )
            return {
                "type": "assistant",
                "content": content_out,
                "model": getattr(message, "model", "") or "",
                "session_id": getattr(message, "session_id", None),
                "message_id": getattr(message, "message_id", None),
                "usage": getattr(message, "usage", None),
            }
        if isinstance(message, SystemMessage):
            return {
                "type": "system",
                "subtype": message.subtype,
                "data": message.data,
            }
        if name == "UserMessage":
            content_out: list[dict[str, Any]] = []
            raw_content = getattr(message, "content", []) or []
            if isinstance(raw_content, str):
                return {
                    "type": "user",
                    "content": raw_content,
                    "session_id": getattr(message, "session_id", None),
                }
            for block in raw_content:
                bname = type(block).__name__
                if bname == "TextBlock":
                    content_out.append({"type": "text", "text": getattr(block, "text", "")})
                elif bname == "ToolResultBlock":
                    content_out.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": getattr(block, "tool_use_id", ""),
                            "content": getattr(block, "content", None),
                            "is_error": getattr(block, "is_error", None),
                        }
                    )
            return {
                "type": "user",
                "content": content_out,
                "session_id": getattr(message, "session_id", None),
            }
        if hasattr(message, "model_dump"):
            dumped = message.model_dump()
            if isinstance(dumped, dict):
                return {str(k): v for k, v in cast(dict[object, object], dumped).items()}
        raise DomainError(
            ErrorCode.UNSUPPORTED_NATIVE_EVENT,
            "unrecognized claude message shape",
            details={"type": name},
        )

    async def _emit_many(self, events: list[HarnessEvent]) -> None:
        for event in events:
            await self._event_q.put(event)

    def _emit_now(self, events: list[HarnessEvent]) -> None:
        for event in events:
            self._event_q.put_nowait(event)

    def _require_session(self, session: HarnessSession) -> None:
        if self._session is None:
            raise DomainError(ErrorCode.INVALID_STATE, "adapter has no active session")
        if self._closed:
            raise DomainError(ErrorCode.INVALID_STATE, "adapter is closed")
        if session.conversation_id != self._session.conversation_id:
            raise DomainError(ErrorCode.INVALID_STATE, "session conversation mismatch")
