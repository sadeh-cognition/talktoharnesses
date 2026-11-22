"""Grok HarnessAdapter — ACP stdio over a RuntimeManager-bound process."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import tomllib
from collections.abc import AsyncIterator
from typing import Any, Literal, cast
from uuid import UUID, uuid4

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
from tth_types.mcp import acp_mcp_servers
from tth_types.model_calls import TurnModelCallsReport, TurnModelCallsStatus
from tth_types.turn_model import TurnModels

from tth_grok import command_guard
from tth_grok.acp.connection import AcpConnection
from tth_grok.acp.grants import SessionGrants
from tth_grok.acp.jsonrpc import JsonRpcRemoteError, ProtocolCloseError
from tth_grok.acp.pending import (
    PendingAcpApproval,
    PendingAcpInteraction,
    PendingAcpQuestion,
)
from tth_grok.acp.protocol import grok_acp_protocol
from tth_grok.harness.argv import build_grok_argv
from tth_grok.harness.compatibility import (
    GrokReleaseRecord,
    enforce_published_operation,
)
from tth_grok.harness.control import (
    advertised_auth_methods,
    initialize_grok,
    request_with_authentication,
    validate_grok_initialize,
)
from tth_grok.harness.model_calls import (
    await_turn_model_calls,
    count_turns,
)
from tth_grok.harness.normalizer import GrokNormalizer
from tth_grok.harness.probe import probe_grok
from tth_grok.runtime.handle import ProcessHandle
from tth_grok.shared.command_check import command_check_url
from tth_grok.shared.model_calls import TurnIndexTracker
from tth_grok.shared.questions import canonical_answer_values, canonical_questions

logger = logging.getLogger(__name__)

# How long closing waits to switch the session back to its own model: well
# inside the split's graceful close timeout (5 s), so close still finishes.
_RESTORE_TIMEOUT = 2.0


def _exited(process: object) -> bool:
    """Whether the bound process has exited: a terminated session is not switched
    back, since nothing would answer before the restore timed out."""
    return getattr(process, "returncode", None) is not None


def _map_dict(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items()}


def _require_default_mode(mode: str | None) -> None:
    """Grok's argv has no mode, so only the default one is honest."""
    if mode not in {None, "", "default"}:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Grok does not apply a mode; recreate the harness without one",
            details={"mode": mode},
        )


def _require_command_guard(config: HarnessConfiguration) -> None:
    """Refuse a policy session this image cannot guard before its commands run.

    The proxy reports Grok's guard as ``pre_execution`` from the kind alone, so
    that holds only while every policy session runs with the hook: an image
    built before the hook, or a split started without the check URL, is refused.
    """
    if config.sandbox_policy is None:
        return
    if command_check_url() is None:
        raise DomainError(
            ErrorCode.SANDBOX_UNAVAILABLE,
            "A sandbox policy needs the command check; this split was started without its URL.",
        )
    if not _hook_registered():
        raise DomainError(
            ErrorCode.SANDBOX_UNAVAILABLE,
            "This Grok image does not register the command guard hook; rebuild the image.",
            details={"managed_config": str(command_guard.MANAGED_CONFIG)},
        )


def _hook_registered() -> bool:
    """Whether Grok's managed config runs the guard hook on its shell tool."""
    try:
        config = tomllib.loads(command_guard.MANAGED_CONFIG.read_text())
    except (OSError, ValueError):
        return False
    hooks = config.get("hooks")
    groups = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    return isinstance(groups, list) and any(
        isinstance(group, dict)
        and group.get("matcher") == command_guard.SHELL_MATCHER
        and any(
            isinstance(hook, dict)
            and hook.get("type") == "command"
            and tuple(hook.get("args") or ()) == command_guard.HOOK_ARGS
            for hook in group.get("hooks") or ()
        )
        for group in groups
    )


class GrokAdapter:
    """Process-bound Grok adapter. One instance per conversation runtime."""

    kind: HarnessKind = HarnessKind.GROK

    def __init__(self) -> None:
        self._process: ProcessHandle | None = None
        self._connection: AcpConnection[Any] | None = None
        self._normalizer = GrokNormalizer()
        self._release: GrokReleaseRecord | None = None
        self._capabilities: HarnessCapabilities | None = None
        self._auth_methods: frozenset[str] = frozenset()
        self._session: HarnessSession | None = None
        self._event_q: asyncio.Queue[HarnessEvent | HarnessInteractionRequest | None] = (
            asyncio.Queue()
        )
        self._prompt_task: asyncio.Task[None] | None = None
        self._pending_interactions: dict[UUID, PendingAcpInteraction] = {}
        # ``allow_session`` grants, held here rather than in provider settings.
        self._grants = SessionGrants()
        self._closed = False
        self._active_turn_id: UUID | None = None
        # The session's own model and the one it is set to now; a per-turn
        # override switches it and the next turn without one switches back.
        self._models = TurnModels("grok")
        self._redaction_patterns: tuple[str, ...] = ()
        self._turns = TurnIndexTracker()

    def bind_process(self, process: ProcessHandle) -> None:
        self._process = process

    def set_redaction_patterns(self, patterns: tuple[str, ...]) -> None:
        self._normalizer.set_redaction_patterns(patterns)
        self._redaction_patterns = patterns

    def import_seen(
        self,
        native_ids: frozenset[str],
        stream_offsets: frozenset[str],
    ) -> None:
        self._normalizer.import_seen(native_ids, stream_offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return self._normalizer.export_seen()

    def build_argv(self, config: HarnessConfiguration) -> tuple[str, ...]:
        return build_grok_argv(model=config.model, effort=config.effort, yolo=config.yolo)

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        _require_default_mode(config.mode)
        _require_command_guard(config)
        caps, release = await probe_grok(config)
        self._capabilities = caps
        self._release = release
        return caps

    def preflight_operation(self, mode: Literal["create", "resume"]) -> None:
        if self._release is None:
            raise DomainError(ErrorCode.INVALID_STATE, "grok adapter must be probed before start")
        enforce_published_operation(self._release, mode=mode)

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        _require_default_mode(request.configuration.mode)
        _require_command_guard(request.configuration)
        self.preflight_operation("create")
        await self._ensure_connection()
        assert self._connection is not None
        await self._initialize(require_load_session=False)
        cwd = request.launch.working_directory or request.configuration.working_directory
        result = await request_with_authentication(
            self._connection,
            "session/new",
            {"cwd": cwd, "mcpServers": acp_mcp_servers(request.configuration)},
            auth_methods=self._auth_methods,
        )
        session_id = _require_session_id(result)
        # What the session reports is what it runs, after resolving the
        # configured --model; switching back names that id.
        self._models.opened(
            configured=request.configuration.model, reported=_current_model_id(result)
        )
        self._normalizer.set_session(session_id, resync=False)
        self._turns.reset()
        session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.GROK,
            native_session_id=session_id,
            model=request.configuration.model,
            mode=request.configuration.mode,
            effort=request.configuration.effort,
            session_model=self._models.session_model,
        )
        self._session = session
        return session

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        _require_default_mode(request.configuration.mode)
        _require_command_guard(request.configuration)
        self.preflight_operation("resume")
        await self._ensure_connection()
        assert self._connection is not None
        await self._initialize(require_load_session=True)
        cwd = request.launch.working_directory or request.configuration.working_directory
        self._normalizer.set_session(request.native_session_id, resync=True)
        result = await request_with_authentication(
            self._connection,
            "session/load",
            {
                "sessionId": request.native_session_id,
                "cwd": cwd,
                "mcpServers": acp_mcp_servers(request.configuration),
            },
            auth_methods=self._auth_methods,
        )
        session_id = _session_id_or_none(result) or request.native_session_id
        if not session_id:
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "session result missing sessionId")
        self._models.opened(
            configured=request.configuration.model,
            reported=_current_model_id(result),
            recorded=request.session_model,
        )
        await self._models.switch_back(lambda model: self._set_model(session_id, model))
        self._normalizer.set_session(session_id, resync=False)
        self._turns.reset()
        self._turns.seed(await asyncio.to_thread(count_turns, session_id))
        session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.GROK,
            native_session_id=session_id,
            model=request.configuration.model,
            mode=request.configuration.mode,
            effort=request.configuration.effort,
            session_model=self._models.session_model,
        )
        self._session = session
        return session

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        self._require_session(session)
        assert self._connection is not None
        if not session.native_session_id:
            raise DomainError(ErrorCode.INVALID_STATE, "session has no native_session_id")
        if self._prompt_task is not None and not self._prompt_task.done():
            # A second session/prompt would make the agent cancel the one in
            # flight, so duplicates for the same turn are acknowledged as
            # already submitted and anything else is rejected.
            if request.turn_id == self._active_turn_id:
                return
            raise DomainError(
                ErrorCode.CONVERSATION_BUSY,
                "turn already active",
                details={
                    "active_turn_id": str(self._active_turn_id),
                    "requested_turn_id": str(request.turn_id),
                },
            )
        model = self._models.target(request.model)
        if model is not None:
            await self._set_model(session.native_session_id, model)
        self._turns.begin(request.turn_id)
        self._normalizer.begin_turn(request.turn_id)
        self._active_turn_id = request.turn_id
        try:
            future, _delivered = await self._connection.request(
                "session/prompt",
                {
                    "sessionId": session.native_session_id,
                    "prompt": [{"type": "text", "text": request.prompt}],
                },
            )
        except BaseException:
            self._turns.rollback(request.turn_id)
            raise
        # Return after frame drain (request() already drained). Watch response.
        self._prompt_task = asyncio.create_task(
            self._watch_prompt(future),
            name=f"grok-prompt-{request.turn_id}",
        )

    async def _set_model(self, session_id: str, target: str) -> None:
        assert self._connection is not None
        future, _delivered = await self._connection.request(
            "session/set_model",
            {"sessionId": session_id, "modelId": target},
        )
        try:
            await future
        except JsonRpcRemoteError as exc:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                f"grok rejected model {target}: {exc.message}",
                details={"model": target, "remote_code": exc.code},
            ) from exc
        self._models.applied(target)

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        self._require_session(session)
        # Interject extension not proven for 1.0.0 fixtures yet.
        if self._release is None or not self._release.capabilities.supports_steer:
            return False
        enforce_published_operation(self._release, mode="steer")
        return False

    async def turn_model_calls(
        self, session: HarnessSession, turn_id: UUID
    ) -> TurnModelCallsReport:
        """What Grok sent its model on each call of an ended turn, read from
        the session's files (``ModelCallReader``)."""
        turn_index = self._turns.index_of(turn_id)
        session_id = session.native_session_id
        if turn_index is None or not session_id:
            return TurnModelCallsReport(
                status=TurnModelCallsStatus.UNAVAILABLE,
                reason="The turn is not one this Grok session ran.",
            )
        return await await_turn_model_calls(
            session_id=session_id,
            turn_index=turn_index,
            turn_id=turn_id,
            redaction_patterns=self._redaction_patterns,
        )

    async def interrupt(self, session: HarnessSession) -> None:
        self._require_session(session)
        if self._release is not None and self._release.capabilities.supports_interrupt:
            enforce_published_operation(self._release, mode="interrupt")
        assert self._connection is not None
        # Cancel pending permission waiters as cancelled outcomes.
        for interaction_id, pending in list(self._pending_interactions.items()):
            with contextlib.suppress(Exception):
                await self._connection.respond(
                    pending.rpc_id,
                    {"outcome": {"outcome": "cancelled"}}
                    if isinstance(pending, PendingAcpApproval)
                    else {"outcome": "cancelled"},
                )
            del self._pending_interactions[interaction_id]
            self._grants.answered(interaction_id, None)
        if session.native_session_id:
            await self._connection.notify(
                "session/cancel",
                {"sessionId": session.native_session_id},
            )

    async def answer_interaction(
        self,
        session: HarnessSession,
        answer: InteractionAnswer,
    ) -> None:
        self._require_session(session)
        assert self._connection is not None
        pending = self._pending_interactions.get(answer.interaction_id)
        if pending is None:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "no pending interaction for answer",
                details={"interaction_id": str(answer.interaction_id)},
            )
        if isinstance(pending, PendingAcpQuestion):
            values = canonical_answer_values(answer, pending.questions)
            native_answers = {
                question.question: (selected if question.multi_select else selected[0])
                for question in pending.questions
                for selected in [values[question.id]]
            }
            del self._pending_interactions[answer.interaction_id]
            await self._connection.respond(
                pending.rpc_id,
                {"outcome": "accepted", "answers": native_answers, "annotations": {}},
            )
            return
        result = self._normalizer.map_approval_decision(answer.decision, pending.options)
        outcome = result.get("outcome")
        outcome_map = _map_dict(outcome)
        # Reject unmapped decisions before popping the native waiter.
        if (
            answer.decision is not None
            and outcome_map.get("outcome") == "cancelled"
            and answer.decision.value != "cancel"
        ):
            raise DomainError(
                ErrorCode.INVALID_STATE,
                f"decision {answer.decision.value} not available on native request",
                details={"interaction_id": str(answer.interaction_id)},
            )
        del self._pending_interactions[answer.interaction_id]
        self._grants.answered(answer.interaction_id, answer.decision)
        await self._connection.respond(pending.rpc_id, result)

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
        # Cancelling the prompt does not stop Grok's turn, so a switch back
        # would land on top of it; only an idle session is switched back.
        prompt_task = self._prompt_task
        turn_active = prompt_task is not None and not prompt_task.done()
        if prompt_task is not None and turn_active and prompt_task is not asyncio.current_task():
            prompt_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await prompt_task
        if self._connection is not None:
            if not turn_active:
                await self._restore_model()
            await self._connection.close()
            self._connection = None
        with contextlib.suppress(asyncio.QueueFull):
            self._event_q.put_nowait(None)

    async def _restore_model(self) -> None:
        """Switch back to a baseline the proxy did not record, so a resume does not
        take an override left in place for the session's own model."""
        if self._session is None or not self._session.native_session_id:
            return
        model = self._models.restore(self._session.session_model)
        if model is None or _exited(self._process):
            return
        # Best effort: the process may already be gone.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                self._set_model(self._session.native_session_id, model), _RESTORE_TIMEOUT
            )

    async def _ensure_connection(self) -> None:
        if self._process is None:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "GrokAdapter has no bound process; RuntimeManager must bind_process first",
            )
        if self._connection is None:
            conn = AcpConnection(self._process, protocol=grok_acp_protocol())
            conn.set_session_update_handler(self._on_session_update)
            conn.set_notification_handler(
                "_x.ai/session_notification",
                self._on_xai_session_notification,
            )
            for method in (
                "_x.ai/mcp/servers_updated",
                "_x.ai/settings/update",
                "_x.ai/announcements/update",
                "_x.ai/models/update",
                "_x.ai/mcp_initialized",
            ):
                conn.set_notification_handler(method, self._on_control_notification)
            conn.set_request_handler(
                "session/request_permission",
                self._on_permission_request,
            )
            conn.set_request_handler(
                "_x.ai/ask_user_question",
                self._on_question_request,
            )
            await conn.start()
            self._connection = conn

    async def _initialize(self, *, require_load_session: bool = False) -> None:
        assert self._connection is not None
        assert self._release is not None
        result = await initialize_grok(
            self._connection,
            self._release,
            require_load_session=require_load_session,
        )
        self._auth_methods = advertised_auth_methods(result)

    def _validate_initialize_identity(
        self, result: dict[str, Any], *, require_load_session: bool = False
    ) -> None:
        assert self._release is not None
        validate_grok_initialize(
            result,
            self._release,
            require_load_session=require_load_session,
        )

    async def _watch_prompt(self, future: asyncio.Future[Any]) -> None:
        try:
            result = await future
        except asyncio.CancelledError:
            return
        except ProtocolCloseError as exc:
            await self._emit_prompt_outcome_unknown(exc.message)
            return
        except JsonRpcRemoteError as exc:
            events = self._normalizer.on_prompt_terminal("error", remote_error=exc)
            await self._emit_many(events)
            return
        except DomainError as exc:
            await self._emit_prompt_outcome_unknown(exc.message)
            return
        except Exception as exc:
            events = self._normalizer.on_prompt_terminal("error", error_message=str(exc))
            await self._emit_many(events)
            return

        stop_reason = "end_turn"
        if isinstance(result, dict):
            result_map = _map_dict(cast(object, result))
            raw = result_map.get("stopReason") or result_map.get("stop_reason")
            if isinstance(raw, str):
                stop_reason = raw
        events = self._normalizer.on_prompt_terminal(stop_reason)
        await self._emit_many(events)

    async def _emit_prompt_outcome_unknown(self, message: str) -> None:
        events = self._normalizer.on_prompt_outcome_unknown(message)
        await self._emit_many(events)
        await self._event_q.put(None)

    async def _on_session_update(self, notification: Any) -> None:
        params = _map_dict(cast(object, notification.params))
        events = self._normalizer.on_session_update(params)
        await self._emit_many(events)

    async def _on_xai_session_notification(self, notification: Any) -> None:
        params = _map_dict(cast(object, notification.params))
        events = self._normalizer.on_xai_session_notification(params)
        await self._emit_many(events)

    async def _on_control_notification(self, notification: Any) -> None:
        # Strictly decoded at the connection layer; intentionally ignored for transcript.
        logger.debug("ignoring Grok control notification %s", notification.method)

    async def _on_permission_request(self, request: Any) -> Any | None:
        params = _map_dict(request.params)
        interaction_id = uuid4()
        options_obj = params.get("options")
        options: list[dict[str, Any]] = []
        if isinstance(options_obj, list):
            for item in cast(list[object], options_obj):
                mapped = _map_dict(item)
                if mapped:
                    options.append(mapped)
        if self._grants.covers(params):
            allowed = self._normalizer.map_approval_decision(ApprovalDecision.ALLOW_ONCE, options)
            if _map_dict(allowed.get("outcome")).get("outcome") == "selected":
                # Allowed for the session already: answered here, nothing to ask.
                return allowed
        self._pending_interactions[interaction_id] = PendingAcpApproval(
            rpc_id=request.id,
            options=tuple(options),
        )
        self._grants.asked(interaction_id, params)
        events = self._normalizer.on_permission_request(
            params,
            interaction_id=interaction_id,
        )
        correlation = {"json_rpc_request_id": str(request.id)}
        tool_call = _map_dict(params.get("toolCall"))
        tool_call_id = tool_call.get("toolCallId")
        if isinstance(tool_call_id, str):
            correlation["tool_call_id"] = tool_call_id
        session_id = params.get("sessionId")
        if isinstance(session_id, str):
            correlation["native_session_id"] = session_id
        for event in events:
            if isinstance(event, InteractionRequestedPayload):
                await self._event_q.put(
                    HarnessInteractionRequest(
                        payload=event,
                        provider_correlation=correlation,
                    )
                )
            else:
                await self._event_q.put(event)
        # Respond later via answer_interaction.
        return None

    async def _on_question_request(self, request: Any) -> Any | None:
        params = _map_dict(request.params)
        questions_obj = params.get("questions")
        questions: list[dict[str, Any]] = []
        if isinstance(questions_obj, list):
            for item in cast(list[object], questions_obj):
                mapped = _map_dict(item)
                if mapped:
                    questions.append(mapped)
        canonical = canonical_questions(questions)
        interaction_id = uuid4()
        self._pending_interactions[interaction_id] = PendingAcpQuestion(
            rpc_id=request.id,
            questions=canonical,
        )
        events = self._normalizer.on_question(canonical, interaction_id=interaction_id)
        correlation = {
            "json_rpc_request_id": str(request.id),
            "tool_call_id": str(params.get("toolCallId") or ""),
        }
        for event in events:
            if isinstance(event, InteractionRequestedPayload):
                await self._event_q.put(
                    HarnessInteractionRequest(
                        payload=event,
                        provider_correlation=correlation,
                    )
                )
            else:
                await self._event_q.put(event)
        return None

    async def _emit_many(self, events: list[HarnessEvent]) -> None:
        for event in events:
            await self._event_q.put(event)

    def _require_session(self, session: HarnessSession) -> None:
        if self._session is None:
            raise DomainError(ErrorCode.INVALID_STATE, "adapter has no active session")
        if self._closed:
            raise DomainError(ErrorCode.INVALID_STATE, "adapter is closed")


def _current_model_id(result: object) -> str | None:
    """``models.currentModelId`` from a session/new or session/load result."""
    models = _map_dict(_map_dict(result).get("models"))
    current = models.get("currentModelId")
    return current if isinstance(current, str) and current else None


def _session_id_or_none(result: Any) -> str | None:
    if not isinstance(result, dict):
        return None
    result_map = _map_dict(cast(object, result))
    session_id = result_map.get("sessionId") or result_map.get("session_id")
    if isinstance(session_id, str) and session_id:
        return session_id
    return None


def _require_session_id(result: Any) -> str:
    session_id = _session_id_or_none(result)
    if session_id is None:
        raise DomainError(ErrorCode.PROTOCOL_ERROR, "session result missing sessionId")
    return session_id
