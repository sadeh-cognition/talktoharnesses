"""Antigravity HarnessAdapter — ``agy acp`` stdio over a supervised process."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass, field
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
from tth_types.enums import ApprovalDecision, ErrorCode, HarnessKind, HarnessSetting
from tth_types.errors import DomainError, unsupported_setting
from tth_types.events import HarnessEvent, InteractionRequestedPayload
from tth_types.harness import (
    CanonicalQuestion,
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
)
from tth_types.mcp import acp_mcp_servers
from tth_types.model_calls import TurnModelCallsReport, TurnModelCallsStatus
from tth_types.offered_settings import selected_mode
from tth_types.turn_model import TurnModels

from tth_antigravity.acp.connection import AcpConnection
from tth_antigravity.acp.grants import SessionGrants
from tth_antigravity.acp.jsonrpc import JsonRpcNotification, JsonRpcRemoteError, ProtocolCloseError
from tth_antigravity.acp.pending import PendingAcpApproval
from tth_antigravity.acp.protocol import antigravity_acp_protocol
from tth_antigravity.acp.schemas.antigravity_ext import (
    ANTIGRAVITY_CONTROL_NOTIFICATIONS,
    AntigravityConfigUpdateParams,
    AntigravitySelectConfigOption,
    ElicitationCreateParams,
    parse_antigravity_config_options,
)
from tth_antigravity.harness.argv import build_antigravity_argv
from tth_antigravity.harness.compatibility import (
    AntigravityReleaseRecord,
    enforce_published_operation,
)
from tth_antigravity.harness.control import (
    _map_dict,
    auth_methods,
    close_session,
    find_config_option,
    initialize_antigravity,
    request_with_authentication,
    require_model_option,
    require_session_id,
    set_config_option,
    supports_resume_session,
    thought_level_option,
)
from tth_antigravity.harness.model_calls import (
    await_turn_model_calls,
    count_turns,
)
from tth_antigravity.harness.normalizer import AntigravityNormalizer
from tth_antigravity.harness.probe import probe_antigravity
from tth_antigravity.runtime.handle import ProcessHandle
from tth_antigravity.shared.model_calls import TurnIndexTracker
from tth_antigravity.shared.questions import canonical_answer_values, canonical_questions

logger = logging.getLogger(__name__)

_OTHER_SUFFIX = "_other"
_RESTORE_TIMEOUT = 5.0
_CONFIGURATION_TIMEOUT = 30.0


def _observe_admission(task: asyncio.Task[None]) -> None:
    # Admission outlives cancelled submit waiters; retrieve orphaned failures.
    if not task.cancelled():
        task.exception()


@dataclass(frozen=True, slots=True)
class PendingElicitation:
    """An ``elicitation/create`` form waiting for the proxy's answer.

    Each question's id is its schema property key (``q1``); ``other_keys``
    maps a question that accepts a free-form answer to that answer's key.
    """

    rpc_id: str | int
    questions: tuple[CanonicalQuestion, ...]
    other_keys: tuple[tuple[str, str], ...]


_Pending = PendingAcpApproval | PendingElicitation


@dataclass(eq=False, slots=True)
class _TurnReservation:
    turn_id: UUID
    admission: asyncio.Task[None] = field(init=False)
    prompt: asyncio.Task[None] | None = None
    interrupt: asyncio.Task[None] | None = None
    delivering: bool = False

    @classmethod
    def open(
        cls,
        turn_id: UUID,
        admit: Callable[[_TurnReservation], Coroutine[Any, Any, None]],
    ) -> _TurnReservation:
        reservation = cls(turn_id=turn_id)
        reservation.admission = asyncio.create_task(
            admit(reservation),
            name=f"antigravity-admission-{turn_id}",
        )
        reservation.admission.add_done_callback(_observe_admission)
        return reservation

    @property
    def cancelled(self) -> bool:
        return self.interrupt is not None


class AntigravityAdapter:
    """Process-bound Antigravity adapter. One instance per conversation runtime."""

    kind: HarnessKind = HarnessKind.ANTIGRAVITY

    def __init__(self) -> None:
        self._process: ProcessHandle | None = None
        self._connection: (
            AcpConnection[JsonRpcNotification | AntigravityConfigUpdateParams] | None
        ) = None
        self._normalizer = AntigravityNormalizer()
        self._release: AntigravityReleaseRecord | None = None
        self._capabilities: HarnessCapabilities | None = None
        self._session: HarnessSession | None = None
        self._event_q: asyncio.Queue[HarnessEvent | HarnessInteractionRequest | None] = (
            asyncio.Queue()
        )
        self._turn: _TurnReservation | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._pending_interactions: dict[UUID, _Pending] = {}
        # ``allow_session`` grants, held here: agy offers no session-wide option.
        self._grants = SessionGrants()
        self._config_options: tuple[AntigravitySelectConfigOption, ...] = ()
        # The session's own model and the one a turn override left active.
        self._models = TurnModels("Antigravity")
        self._effort: str | None = None
        self._redaction_patterns: tuple[str, ...] = ()
        self._turns = TurnIndexTracker()

    @property
    def _closed(self) -> bool:
        return self._close_task is not None

    def bind_process(self, process: ProcessHandle) -> None:
        self._process = process

    def set_redaction_patterns(self, patterns: tuple[str, ...]) -> None:
        self._normalizer.set_redaction_patterns(patterns)
        self._redaction_patterns = patterns

    def import_seen(self, native_ids: frozenset[str], stream_offsets: frozenset[str]) -> None:
        self._normalizer.import_seen(native_ids, stream_offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return self._normalizer.export_seen()

    def build_argv(self, config: HarnessConfiguration) -> tuple[str, ...]:
        return build_antigravity_argv(yolo=config.yolo)

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        caps, release = await probe_antigravity(config)
        self._capabilities = caps
        self._release = release
        return caps

    def preflight_operation(self, mode: Literal["create", "resume"]) -> None:
        if self._release is None:
            raise DomainError(
                ErrorCode.INVALID_STATE, "antigravity adapter must be probed before operation"
            )
        enforce_published_operation(self._release, mode=mode)

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        self.preflight_operation("create")
        init_result = await self._open()
        cwd = request.launch.working_directory or request.configuration.working_directory
        assert self._connection is not None
        result = await request_with_authentication(
            self._connection,
            "session/new",
            {"cwd": cwd, "mcpServers": acp_mcp_servers(request.configuration)},
            methods=auth_methods(init_result),
        )
        session_id = require_session_id(result)
        self._normalizer.set_session(session_id)
        await self._apply_session_configuration(
            session_id=session_id,
            session_result=result,
            configuration=request.configuration,
            set_model=True,
        )
        # What the session reports after the configured model is what it runs.
        self._models.opened(configured=request.configuration.model, reported=self._current_model())
        self._turns.reset()
        return self._bind_session(request, session_id)

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        self.preflight_operation("resume")
        init_result = await self._open()
        if not supports_resume_session(init_result):
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "initialize result does not advertise session resuming",
                details={"release_id": self._release.id if self._release is not None else None},
            )
        cwd = request.launch.working_directory or request.configuration.working_directory
        assert self._connection is not None
        # session/resume reattaches without replaying prior turns as
        # session/update frames (agy streams session/load replay asynchronously
        # past its response, racing the normalizer and later turns).
        self._normalizer.set_session(request.native_session_id)
        result = await request_with_authentication(
            self._connection,
            "session/resume",
            {
                "sessionId": request.native_session_id,
                "cwd": cwd,
                "mcpServers": acp_mcp_servers(request.configuration),
            },
            methods=auth_methods(init_result),
        )
        session_id = require_session_id(result, fallback=request.native_session_id)
        self._normalizer.set_session(session_id)
        # agy keeps a resumed conversation's model; a resume switches back to
        # the baseline the proxy recorded rather than re-applying the
        # configured model over a session that already runs its own.
        await self._apply_session_configuration(
            session_id=session_id,
            session_result=result,
            configuration=request.configuration,
            set_model=not request.session_model,
        )
        self._models.opened(
            configured=request.configuration.model,
            reported=self._current_model(),
            recorded=request.session_model,
        )
        await self._models.switch_back(lambda model: self._set_model(session_id, model))
        self._turns.reset()
        self._turns.seed(await asyncio.to_thread(count_turns, session_id))
        return self._bind_session(request, session_id)

    def _bind_session(
        self, request: StartSessionRequest | ResumeSessionRequest, session_id: str
    ) -> HarnessSession:
        session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.ANTIGRAVITY,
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
        reservation = self._turn
        if reservation is not None:
            if request.turn_id == reservation.turn_id:
                await asyncio.shield(reservation.admission)
                return
            raise DomainError(
                ErrorCode.CONVERSATION_BUSY,
                "turn already active",
                details={
                    "active_turn_id": str(reservation.turn_id),
                    "requested_turn_id": str(request.turn_id),
                },
            )
        reservation = _TurnReservation.open(
            request.turn_id,
            lambda res: self._admit_turn(res, session.native_session_id or "", request),
        )
        self._turn = reservation
        await asyncio.shield(reservation.admission)

    async def _admit_turn(
        self, reservation: _TurnReservation, session_id: str, request: TurnRequest
    ) -> None:
        assert self._connection is not None
        try:
            target = self._models.target(request.model)
            if target is not None:
                try:
                    # Cancellation marks the reservation; it cannot abandon a
                    # delivered configuration before response and bookkeeping.
                    async with asyncio.timeout(_CONFIGURATION_TIMEOUT):
                        await self._set_model(session_id, target)
                except BaseException:
                    # A missing or invalid response leaves provider state uncertain.
                    # Retire the connection before releasing admission for reuse.
                    await self._connection.close()
                    self._connection = None
                    raise
            if reservation.cancelled:
                raise asyncio.CancelledError
            self._turns.begin(request.turn_id)
            self._normalizer.begin_turn(request.turn_id)
            reservation.delivering = True
            future, _delivered = await self._connection.request(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": request.prompt}],
                },
            )
            reservation.prompt = asyncio.create_task(
                self._watch_turn(reservation, future),
                name=f"antigravity-prompt-{request.turn_id}",
            )
        except BaseException:
            self._turns.rollback(request.turn_id)
            self._normalizer.end_turn_context()
            self._release_if_settled(reservation, finishing="admission")
            raise

    async def _watch_turn(self, reservation: _TurnReservation, future: asyncio.Future[Any]) -> None:
        try:
            await self._watch_prompt(future)
        finally:
            self._normalizer.end_turn_context()
            self._release_if_settled(reservation, finishing="prompt")

    def _release_if_settled(
        self,
        reservation: _TurnReservation,
        *,
        finishing: Literal["admission", "prompt", "interrupt"],
    ) -> None:
        prompt_settled = finishing in {"admission", "prompt"} or (
            reservation.prompt is None or reservation.prompt.done()
        )
        interrupt_settled = finishing == "interrupt" or (
            reservation.interrupt is None or reservation.interrupt.done()
        )
        if prompt_settled and interrupt_settled and self._turn is reservation:
            self._turn = None

    def _release_turn(self, reservation: _TurnReservation) -> None:
        if self._turn is reservation:
            self._turn = None

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        self._require_session(session)
        # ACP has no mid-turn user message; agy's ACP server offers none either.
        if self._release is None or not self._release.capabilities.supports_steer:
            return False
        enforce_published_operation(self._release, mode="steer")
        return False

    async def turn_model_calls(
        self, session: HarnessSession, turn_id: UUID
    ) -> TurnModelCallsReport:
        """What Antigravity sent its model on each call of an ended turn, read
        from the conversation's SQLite store (``ModelCallReader``)."""
        turn_index = self._turns.index_of(turn_id)
        session_id = session.native_session_id
        if turn_index is None or not session_id:
            return TurnModelCallsReport(
                status=TurnModelCallsStatus.UNAVAILABLE,
                reason="The turn is not one this Antigravity session ran.",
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
        # Capture ownership before scheduling. Idle interruption is a no-op.
        reservation = self._turn
        if reservation is None:
            return
        await asyncio.shield(self._start_interrupt(reservation, session))

    def _start_interrupt(
        self, reservation: _TurnReservation, session: HarnessSession
    ) -> asyncio.Task[None]:
        if reservation.interrupt is None:
            reservation.interrupt = asyncio.create_task(
                self._interrupt_turn(reservation, session), name="antigravity-interrupt"
            )
            reservation.interrupt.add_done_callback(_observe_admission)
        return reservation.interrupt

    async def _interrupt_turn(self, reservation: _TurnReservation, session: HarnessSession) -> None:
        try:
            # Configuration and writes already underway settle under the
            # captured owner before cancellation is delivered.
            await asyncio.gather(asyncio.shield(reservation.admission), return_exceptions=True)
            if not reservation.delivering:
                self._normalizer.begin_turn(reservation.turn_id)
                await self._emit_many(self._normalizer.on_prompt_terminal("cancelled"))
                self._normalizer.end_turn_context()
            if session.native_session_id and self._connection is not None:
                await self._connection.notify(
                    "session/cancel", {"sessionId": session.native_session_id}
                )
        finally:
            for interaction_id, pending in list(self._pending_interactions.items()):
                with contextlib.suppress(Exception):
                    await self._settle_interaction(interaction_id, _cancelled(pending), None)
            self._release_if_settled(reservation, finishing="interrupt")

    async def _settle_interaction(
        self, interaction_id: UUID, result: dict[str, Any], decision: ApprovalDecision | None
    ) -> None:
        # Claim and bookkeeping are synchronous: answer and interrupt have one
        # winner even when the transport yields or fails.
        pending = self._pending_interactions.pop(interaction_id, None)
        if pending is None:
            return
        self._grants.answered(interaction_id, decision)
        self._normalizer.on_approval_answered(interaction_id, decision)
        assert self._connection is not None
        await self._connection.respond(pending.rpc_id, result)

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
        if isinstance(pending, PendingElicitation):
            if answer.decision is ApprovalDecision.CANCEL:
                await self.interrupt(session)
                return
            content = elicitation_content(answer, pending)
            await self._settle_interaction(
                answer.interaction_id, {"action": "accept", "content": content}, None
            )
            return
        result = self._normalizer.map_approval_decision(answer.decision, pending.options)
        outcome_map = _map_dict(result.get("outcome"))
        # Reject unmapped decisions before popping the native waiter.
        if (
            answer.decision is not None
            and outcome_map.get("outcome") == "cancelled"
            and answer.decision is not ApprovalDecision.CANCEL
        ):
            raise DomainError(
                ErrorCode.INVALID_STATE,
                f"decision {answer.decision.value} not available on native request",
                details={"interaction_id": str(answer.interaction_id)},
            )
        if answer.decision is ApprovalDecision.CANCEL:
            # A cancelled permission alone reads as a rejection and the turn
            # goes on; cancel is the turn's, so cancel the prompt.
            await self.interrupt(session)
            return
        await self._settle_interaction(answer.interaction_id, result, answer.decision)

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
        if self._close_task is None:
            reservation = self._turn
            if reservation is not None:
                self._start_interrupt(reservation, session)
            self._close_task = asyncio.create_task(
                self._close(session, reservation), name="antigravity-close"
            )
        cancelled = False
        while not self._close_task.done():
            try:
                await asyncio.shield(self._close_task)
            except asyncio.CancelledError:
                cancelled = True
        self._close_task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _close(self, session: HarnessSession, reservation: _TurnReservation | None) -> None:
        if reservation is not None:
            assert reservation.interrupt is not None
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reservation.interrupt
            if reservation.prompt is not None and not reservation.prompt.done():
                reservation.prompt.cancel()
                await asyncio.gather(reservation.prompt, return_exceptions=True)
            self._release_turn(reservation)
        turn_active = reservation is not None and reservation.delivering
        if self._connection is not None:
            native_id = self._session.native_session_id if self._session is not None else None
            if native_id and not turn_active:
                await self._restore_model(native_id)
            if native_id:
                with contextlib.suppress(Exception):
                    await close_session(self._connection, native_id)
            await self._connection.close()
            self._connection = None
        with contextlib.suppress(asyncio.QueueFull):
            self._event_q.put_nowait(None)

    async def _open(self) -> dict[str, Any]:
        if self._process is None:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "AntigravityAdapter has no bound process; the split must bind_process first",
            )
        if self._connection is None:
            conn = AcpConnection(self._process, protocol=antigravity_acp_protocol())
            conn.set_session_update_handler(self._on_session_update)
            for method in ANTIGRAVITY_CONTROL_NOTIFICATIONS:
                conn.set_notification_handler(method, self._on_control_notification)
            conn.set_request_handler("session/request_permission", self._on_permission_request)
            conn.set_request_handler("elicitation/create", self._on_elicitation_request)
            await conn.start()
            self._connection = conn
        assert self._release is not None
        return await initialize_antigravity(self._connection, self._release)

    async def _apply_session_configuration(
        self,
        *,
        session_id: str,
        session_result: object,
        configuration: HarnessConfiguration,
        set_model: bool,
    ) -> None:
        options = parse_antigravity_config_options(session_result)
        require_model_option(options)
        self._normalizer.set_mcp_servers(server.name for server in configuration.mcp_servers)
        self._config_options = options
        self._effort = configuration.effort
        if set_model and configuration.model is not None:
            await self._set_option(session_id, "model", configuration.model)
        await self._apply_effort(session_id)
        requested_mode = selected_mode(configuration.mode)
        if requested_mode is not None:
            await self._set_option(session_id, "mode", requested_mode)

    async def _apply_effort(self, session_id: str, *, force: bool = False) -> None:
        """Keep the configured thinking level across model switches."""
        if self._effort is None:
            return
        thought = thought_level_option(self._config_options)
        if thought is None:
            raise unsupported_setting(
                HarnessKind.ANTIGRAVITY,
                HarnessSetting.EFFORT,
                self._effort,
                supported=(),
                model=self._current_model(),
            )
        await self._set_option(session_id, thought.id, self._effort, force=force)

    async def _set_model(self, session_id: str, model: str) -> None:
        # Always send the switch rather than trusting cached currentValue:
        # agy delivers config_option_update notifications asynchronously and
        # an older one can overwrite self._config_options out of order.
        await self._set_option(session_id, "model", model, force=True)
        self._models.applied(model)
        await self._apply_effort(session_id, force=True)

    async def _restore_model(self, session_id: str) -> None:
        """Switch back to a baseline the proxy did not record, so a resume does not
        take an override left in place for the session's own model."""
        assert self._session is not None
        model = self._models.restore(self._session.session_model)
        if model is None:
            return
        # Best effort: the process may already be gone.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._set_model(session_id, model), _RESTORE_TIMEOUT)

    def _current_model(self) -> str | None:
        model = find_config_option(self._config_options, "model")
        return model.currentValue if model is not None else None

    async def _set_option(
        self, session_id: str, config_id: str, value: str, *, force: bool = False
    ) -> None:
        assert self._connection is not None
        self._config_options = await set_config_option(
            self._connection,
            session_id=session_id,
            config_id=config_id,
            value=value,
            options=self._config_options,
            skip_if_current=not force,
        )

    async def _watch_prompt(self, future: asyncio.Future[Any]) -> None:
        try:
            result = await future
        except asyncio.CancelledError:
            return
        except ProtocolCloseError as exc:
            await self._emit_prompt_outcome_unknown_and_close(exc.message)
            return
        except JsonRpcRemoteError as exc:
            await self._emit_many(self._normalizer.on_prompt_terminal("error", remote_error=exc))
            return
        except DomainError as exc:
            await self._emit_prompt_outcome_unknown_and_close(exc.message)
            return
        except Exception as exc:
            await self._emit_many(
                self._normalizer.on_prompt_terminal("error", error_message=str(exc))
            )
            return

        stop_reason = "end_turn"
        usage: object = None
        if isinstance(result, dict):
            result_map = _map_dict(cast(object, result))
            raw = result_map.get("stopReason") or result_map.get("stop_reason")
            if isinstance(raw, str):
                stop_reason = raw
            # agy reports the turn's tokens on the prompt response.
            usage = result_map.get("usage")
        await self._emit_many(self._normalizer.on_prompt_terminal(stop_reason, usage=usage))

    async def _emit_prompt_outcome_unknown_and_close(self, message: str) -> None:
        # The ACP connection has stopped accepting writes. Persist the
        # uncertain outcome before closing only this adapter's event stream.
        await self._emit_many(self._normalizer.on_prompt_outcome_unknown(message))
        await self._event_q.put(None)

    async def _on_session_update(
        self, notification: JsonRpcNotification | AntigravityConfigUpdateParams
    ) -> None:
        if isinstance(notification, AntigravityConfigUpdateParams):
            self._normalizer.validate_session(notification.sessionId)
            self._config_options = tuple(notification.update.configOptions)
            return
        await self._emit_many(
            self._normalizer.on_session_update(
                notification.params if isinstance(notification.params, dict) else {}
            )
        )

    async def _on_control_notification(self, notification: Any) -> None:
        logger.debug("ignoring Antigravity control notification %s", notification.method)

    async def _on_permission_request(self, request: Any) -> Any | None:
        params = _map_dict(request.params)
        interaction_id = uuid4()
        options = tuple(
            mapped for item in _as_list(params.get("options")) if (mapped := _map_dict(item))
        )
        reported = _grant_input(self._normalizer.reported_input(params))
        grant_params = _grant_view(params)
        if self._grants.covers(grant_params, reported):
            allowed = self._normalizer.map_approval_decision(ApprovalDecision.ALLOW_ONCE, options)
            if _map_dict(allowed.get("outcome")).get("outcome") == "selected":
                # Allowed for the session already: answered here, nothing to ask.
                return allowed
        self._pending_interactions[interaction_id] = PendingAcpApproval(
            rpc_id=request.id, options=options
        )
        self._grants.asked(interaction_id, grant_params, reported)
        events = self._normalizer.on_permission_request(params, interaction_id=interaction_id)
        correlation = {"json_rpc_request_id": str(request.id)}
        tool_call_id = _map_dict(params.get("toolCall")).get("toolCallId")
        if isinstance(tool_call_id, str):
            correlation["tool_call_id"] = tool_call_id
        session_id = params.get("sessionId")
        if isinstance(session_id, str):
            correlation["native_session_id"] = session_id
        await self._emit_interaction(events, correlation)
        return None

    async def _on_elicitation_request(self, request: Any) -> Any | None:
        params = ElicitationCreateParams.model_validate(request.params)
        questions, other_keys = elicitation_questions(params)
        interaction_id = uuid4()
        self._pending_interactions[interaction_id] = PendingElicitation(
            rpc_id=request.id, questions=questions, other_keys=other_keys
        )
        events = self._normalizer.on_question(questions, interaction_id=interaction_id)
        correlation = {
            "json_rpc_request_id": str(request.id),
            "tool_call_id": params.toolCallId or "",
        }
        await self._emit_interaction(events, correlation)
        return None

    async def _emit_interaction(
        self, events: list[HarnessEvent], correlation: dict[str, str]
    ) -> None:
        for event in events:
            if isinstance(event, InteractionRequestedPayload):
                await self._event_q.put(
                    HarnessInteractionRequest(payload=event, provider_correlation=correlation)
                )
            else:
                await self._event_q.put(event)

    async def _emit_many(self, events: list[HarnessEvent]) -> None:
        for event in events:
            await self._event_q.put(event)

    def _require_session(self, session: HarnessSession) -> None:
        if self._session is None:
            raise DomainError(ErrorCode.INVALID_STATE, "adapter has no active session")
        if self._closed or self._connection is None:
            raise DomainError(
                ErrorCode.INVALID_STATE, "adapter is closed or connection is unavailable"
            )


def elicitation_questions(
    params: ElicitationCreateParams,
) -> tuple[tuple[CanonicalQuestion, ...], tuple[tuple[str, str], ...]]:
    """Canonical questions from an agy elicitation form, and their free-form keys."""
    properties = params.requestedSchema.properties
    raw_questions: list[dict[str, Any]] = []
    other_keys: list[tuple[str, str]] = []
    for key, prop in properties.items():
        if key.endswith(_OTHER_SUFFIX) and key.removesuffix(_OTHER_SUFFIX) in properties:
            continue
        other_key = f"{key}{_OTHER_SUFFIX}"
        allow_other = other_key in properties
        if allow_other:
            other_keys.append((key, other_key))
        raw_questions.append(
            {
                "id": key,
                "question": prop.title or prop.description or params.message or key,
                "options": [
                    {"label": choice.title, "value": choice.const} for choice in prop.choices()
                ],
                "multiSelect": prop.type == "array",
                "allowOther": allow_other,
            }
        )
    return canonical_questions(raw_questions), tuple(other_keys)


def elicitation_content(answer: InteractionAnswer, pending: PendingElicitation) -> dict[str, Any]:
    """The form ``content`` for an answer: option values, else the free-form key.

    A question with no options is a free-text field: its text is its value.
    """
    values = canonical_answer_values(answer, pending.questions)
    other_keys = dict(pending.other_keys)
    content: dict[str, Any] = {}
    for question in pending.questions:
        option_values = {option.value for option in question.options}
        selected = values[question.id]
        if not option_values:
            content[question.id] = selected if question.multi_select else selected[0]
            continue
        chosen = [value for value in selected if value in option_values]
        written = [value for value in selected if value not in option_values]
        if chosen:
            content[question.id] = chosen if question.multi_select else chosen[0]
        if written:
            other_key = other_keys.get(question.id)
            if other_key is None:
                raise DomainError(
                    ErrorCode.INVALID_STATE,
                    f"structured question {question.id!r} received an invalid option",
                )
            content[other_key] = "\n".join(written)
    return content


# agy's per-call commentary in a tool input: the model's summary of the call and
# how long to wait before backgrounding it. Neither is part of what was approved.
_UNGRANTED_INPUT_KEYS: frozenset[str] = frozenset({"toolSummary", "WaitMsBeforeAsync"})


def _grant_input(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    return {
        key: value
        for key, value in cast(dict[str, Any], raw).items()
        if key not in _UNGRANTED_INPUT_KEYS
    }


def _grant_view(params: dict[str, Any]) -> dict[str, Any]:
    """The permission request as an allow-for-session grant identifies it.

    The same command asked again carries a new ``toolSummary``, so a grant keyed
    on the whole input would never cover it.
    """
    tool_call = _map_dict(params.get("toolCall"))
    if not tool_call:
        return params
    view = dict(tool_call)
    view["rawInput"] = _grant_input(tool_call.get("rawInput"))
    return {**params, "toolCall": view}


def _cancelled(pending: _Pending) -> dict[str, Any]:
    if isinstance(pending, PendingElicitation):
        return {"action": "cancel"}
    return {"outcome": {"outcome": "cancelled"}}


def _as_list(value: object) -> list[object]:
    return cast(list[object], value) if isinstance(value, list) else []
