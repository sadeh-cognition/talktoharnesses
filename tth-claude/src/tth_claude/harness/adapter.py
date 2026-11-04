"""Claude Code HarnessAdapter — SDK-managed ClaudeSDKClient per conversation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast
from uuid import UUID, uuid4

from claude_agent_sdk import ClaudeSDKClient, PermissionUpdate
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
from tth_claude.harness.lifecycle import TurnLifecycle
from tth_claude.harness.native_frames import NativeMessage, parse_native_frame
from tth_claude.harness.normalizer import ClaudeNormalizer
from tth_claude.harness.probe import CLAUDE_MODES, probe_claude
from tth_claude.harness.rtk_hook import build_pre_tool_use_hook
from tth_claude.harness.schemas import (
    ClaudeCommandLifecycle,
    ClaudeResultMessage,
    ClaudeSystemMessage,
)
from tth_claude.shared.questions import canonical_answer_values, canonical_questions

if TYPE_CHECKING:
    from claude_agent_sdk.types import McpServerConfig

logger = logging.getLogger(__name__)

ClientFactory = Callable[[Any], Any]
_ClaudeEffort = Literal["low", "medium", "high", "max"]
_PermissionMode = Literal["default", "acceptEdits", "plan", "bypassPermissions"]
_MODE_IDS = frozenset(mode.id for mode in CLAUDE_MODES)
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
        self._close_task: asyncio.Task[None] | None = None
        self._native_session_id: str | None = None
        # The model the SDK client is currently set to; a per-turn override
        # switches it and the next turn without one switches back.
        self._active_model: str | None = None
        self._lifecycle = TurnLifecycle(
            self._normalizer,
            self._emit_now,
            self._retire,
            lambda: self._start_interrupt(quiet=True),
        )
        self._interrupt_tasks: set[asyncio.Task[None]] = set()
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
        try:
            await self._lifecycle.await_drain()
        except DomainError:
            await self.close(session)
            raise
        # A stop may still be in flight after its lifecycle reports ended.
        # It must settle before a new prompt can reach the same client.
        while self._interrupt_tasks:
            await asyncio.gather(*(asyncio.shield(t) for t in self._interrupt_tasks))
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
        self._lifecycle.begin(command)
        try:
            await self._send(request.prompt, command, verbatim=False)
        except BaseException:
            self._lifecycle.reject_prompt(command)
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
        self._lifecycle.add(command)
        await self._send(request.prompt, command, verbatim=True)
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

        offered = False

        async def _one() -> AsyncIterator[dict[str, Any]]:
            nonlocal offered
            offered = True
            yield message

        try:
            await self._client.query(_one())
        except BaseException:
            # Only a rejection before the transport consumes the message proves
            # it unsent. Once offered, a failed/cancelled send may have queued it.
            if not offered:
                self._lifecycle.unsent(command)
            raise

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
        if self._lifecycle.held is not None:
            # Between native turns nothing runs for the CLI to stop, and the
            # turn's steers would start one: the turn ends on its last result.
            self._lifecycle.finish_turn(self._lifecycle.held)
        if self._client is not None:
            try:
                await self._start_interrupt()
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
        self._begin_close()
        assert self._close_task is not None
        await asyncio.shield(self._close_task)

    def _retire(self, error: DomainError) -> None:
        """All fatal validation paths close admission before yielding to cleanup."""
        if self._closed:
            return
        logger.warning("claude response rejected: %s", error.message)
        self._lifecycle.end_turn(
            self._normalizer.fail_active_turn(error_code=error.code.value, message=error.message)
        )
        self._begin_close()

    def _begin_close(self) -> None:
        if self._close_task is not None:
            return
        self._closed = True
        self._lifecycle.close()
        self._close_task = asyncio.create_task(self._close_resources(), name="claude-close")

    async def _close_resources(self) -> None:
        if (
            self._reader_task is not None
            and self._reader_task is not asyncio.current_task()
            and not self._reader_task.done()
        ):
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
        self._reader_task = None
        tasks = tuple(self._interrupt_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._interrupt_tasks.clear()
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
                        if self._closed:
                            return
                except DomainError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    failures += 1
                    logger.warning("claude message stream failed: %s", exc)
                    self._lifecycle.end_turn(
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
            self._retire(exc)

    async def _native_messages(self) -> AsyncIterator[NativeMessage]:
        """Read raw frames, including lifecycle reports the SDK's parser drops."""
        client = self._client
        if client is None:
            raise DomainError(ErrorCode.INVALID_STATE, "claude client not connected")
        if isinstance(client, ClaudeSDKClient):
            transport = client._query
            if transport is None:
                raise DomainError(
                    ErrorCode.PROVIDER_INCOMPATIBLE, "claude SDK client exposes no message stream"
                )
        else:
            transport = client
        async for raw in transport.receive_messages():
            parsed = parse_native_frame(raw)
            if parsed is not None:
                yield parsed

    async def _on_native(self, parsed: NativeMessage) -> None:
        if isinstance(parsed, ClaudeCommandLifecycle):
            await self._lifecycle.on_lifecycle(parsed)
            return
        if not self._normalizer.turn_active:
            # A leftover's native turn (interrupted as it starts), or what
            # trails a turn that ended early. Its end lets the next one be
            # interrupted too.
            if isinstance(parsed, ClaudeResultMessage):
                self._lifecycle.native_result_drained()
            return
        if self._lifecycle.held is not None and not isinstance(parsed, ClaudeSystemMessage):
            # Another native turn of the turn runs: the held result was not its last.
            self._lifecycle.continue_held()
        if isinstance(parsed, ClaudeResultMessage):
            self._lifecycle.on_result(parsed)
            return
        await self._emit_many(self._normalizer.on_message(parsed))

    def _start_interrupt(self, *, quiet: bool = False) -> asyncio.Task[None]:
        """Every stop is session-owned, including stops initiated by the reader."""

        async def run() -> None:
            if self._client is None:
                return
            try:
                await self._client.interrupt()
            except Exception:
                if not quiet:
                    raise
                logger.warning("claude leftover native turn not interrupted")

        task = asyncio.create_task(run(), name="claude-interrupt")
        self._interrupt_tasks.add(task)
        task.add_done_callback(self._interrupt_tasks.discard)
        return task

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
