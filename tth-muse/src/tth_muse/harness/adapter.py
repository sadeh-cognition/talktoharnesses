"""Muse Code HarnessAdapter using the official MSP command and event planes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import (
    ApprovalDecision,
    ErrorCode,
    FileOperation,
    HarnessKind,
    InteractionKind,
)
from tth_types.errors import DomainError
from tth_types.events import HarnessEvent, InteractionRequestedPayload
from tth_types.harness import (
    ApprovalAction,
    ApprovalRequestPayload,
    CanonicalQuestion,
    CommandApprovalAction,
    FileApprovalAction,
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
    StructuredQuestionPayload,
)
from tth_types.model_calls import TurnModelCallsReport, TurnModelCallsStatus
from tth_types.turn_model import TurnModels

from tth_muse.harness.config_dir import remove_config_dir, render_config_dir
from tth_muse.harness.connection import MuseConnection
from tth_muse.harness.model_calls import await_turn_model_calls
from tth_muse.harness.normalizer import MuseNormalizer
from tth_muse.harness.probe import build_argv, probe_muse, require_default_mode
from tth_muse.runtime.handle import ProcessHandle
from tth_muse.shared.questions import canonical_answer_values, canonical_questions

logger = logging.getLogger(__name__)

# How long closing waits to switch the session back to its own model: well
# inside the split's graceful close timeout (5 s), so close still finishes.
_RESTORE_TIMEOUT = 2.0


def _exited(process: object) -> bool:
    """Whether the bound process has exited: a terminated session is not switched
    back, since nothing would answer before the restore timed out."""
    return getattr(process, "returncode", None) is not None


_DECISIONS = {
    "approved": ApprovalDecision.ALLOW_ONCE,
    "approvedForSession": ApprovalDecision.ALLOW_SESSION,
    "denied": ApprovalDecision.DENY,
    "abort": ApprovalDecision.CANCEL,
}


def _dict(value: object) -> dict[str, Any]:
    """MSP serializes absent optionals as ``null``; treat those as empty."""
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return cast(list[Any], value) if isinstance(value, list) else []


# MSP ``fileAccess`` subjects carry ``access`` read/write. A write to an
# existing path modifies it; the proxy drops a modify action whose path does
# not exist, so a write that creates a file stays manual.
_FILE_ACCESS = {"read": FileOperation.READ, "write": FileOperation.MODIFY}


def _approval_action(subject: dict[str, Any]) -> ApprovalAction | None:
    """Typed action from the MSP approval ``subject`` only — never ``rawArgs``."""
    kind = subject.get("kind")
    if kind == "shell":
        command = subject.get("command")
        if isinstance(command, str) and command:
            return CommandApprovalAction.from_shell_line(command)
        if isinstance(command, list):
            raw_command = cast(list[object], command)
            if raw_command and all(isinstance(item, str) for item in raw_command):
                return CommandApprovalAction.from_argv(tuple(cast(list[str], raw_command)))
    elif kind == "fileAccess":
        path = subject.get("path")
        operation = _FILE_ACCESS.get(str(subject.get("access")))
        if isinstance(path, str) and path and operation is not None:
            return FileApprovalAction(path=path, operation=operation)
    return None


def _interaction_key(method: str, params: dict[str, Any]) -> str:
    native_id = params.get("approvalId" if method == "approval/requested" else "userInputId")
    requirement = _dict(params.get("currentRequirementId"))
    return f"{method}:{native_id}:{requirement.get('approvalId')}:{requirement.get('sourceIndex')}"


@dataclass(frozen=True, slots=True)
class _PendingApproval:
    approval_id: str
    requirement_id: Any
    choice_ids: dict[ApprovalDecision, str]


@dataclass(frozen=True, slots=True)
class _PendingQuestion:
    user_input_id: str
    questions: tuple[CanonicalQuestion, ...]


_PendingInteraction = _PendingApproval | _PendingQuestion


class MuseAdapter:
    kind = HarnessKind.MUSE

    def __init__(
        self,
        *,
        push_stall_probe: float = 20.0,
        push_poll_interval: float = 2.0,
        push_recovery_page_limit: int = 100,
        push_recovery_max_pages: int = 20,
    ) -> None:
        self._push_stall_probe = push_stall_probe
        self._push_poll_interval = push_poll_interval
        self._push_recovery_page_limit = push_recovery_page_limit
        self._push_recovery_max_pages = push_recovery_max_pages
        self._watchdog: asyncio.Task[None] | None = None
        self._notify_lock = asyncio.Lock()
        self.push_recoveries = 0
        # Once the host's push delivery has died for a turn it has not come
        # back (session/resume answers with projectionUnavailable), so after
        # the first confirmed stall the watchdog polls the view at the short
        # interval instead of waiting out the probe window each time.
        self.polling = False
        self._resubscribe_failed = False
        self._process: ProcessHandle | None = None
        self._connection: MuseConnection | None = None
        self._session: HarnessSession | None = None
        self._capabilities: HarnessCapabilities | None = None
        self._normalizer = MuseNormalizer()
        self._queue: asyncio.Queue[HarnessEvent | HarnessInteractionRequest | None] = (
            asyncio.Queue()
        )
        self._pending: dict[UUID, _PendingInteraction] = {}
        self._interaction_keys: set[str] = set()
        self._answer_tasks: dict[UUID, asyncio.Task[None]] = {}
        # Muse keeps a set model for later turns, so a per-turn override is
        # undone by setting the session's own model on the next turn.
        self._models = TurnModels("muse")
        self._closed = False
        self._config_dir: Path | None = None
        self._redaction_patterns: tuple[str, ...] = ()
        self._turn_run_ids: dict[UUID, list[str]] = {}

    def bind_process(self, process: ProcessHandle) -> None:
        self._process = process

    def build_argv(self, config: HarnessConfiguration) -> tuple[str, ...]:
        return build_argv(config)

    def build_environment(self, config: HarnessConfiguration) -> dict[str, str]:
        """Point the host at a per-process config dir carrying the MCP servers.

        Muse reads MCP servers from its settings file, not from the wire, so a
        harness with servers gets its own ``XDG_CONFIG_HOME`` whose settings
        merge the servers over the host's saved settings. Without servers the
        host uses its ordinary configuration.
        """
        if not config.mcp_servers:
            return {}
        self._config_dir = render_config_dir(config)
        return {"XDG_CONFIG_HOME": str(self._config_dir)}

    def set_redaction_patterns(self, patterns: tuple[str, ...]) -> None:
        self._normalizer.patterns = tuple(sorted(filter(None, patterns), key=len, reverse=True))
        self._redaction_patterns = patterns

    def import_seen(self, native_ids: frozenset[str], offsets: frozenset[str]) -> None:
        self._normalizer.import_seen(native_ids, offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return self._normalizer.export_seen()

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        self._capabilities = await probe_muse(config)
        return self._capabilities

    async def _connect(self) -> MuseConnection:
        if self._capabilities is None or self._process is None:
            raise DomainError(ErrorCode.INVALID_STATE, "Muse must be probed and bound before start")
        if self._connection is None:
            self._connection = MuseConnection(
                self._process,
                self._notification,
                self._disconnected,
                self._normalizer.redact,
            )
            await self._connection.initialize()
        return self._connection

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        require_default_mode(request.configuration.mode)
        connection = await self._connect()
        params: dict[str, Any] = {
            "workspaceRoot": request.launch.working_directory,
            "approvalMode": "allowAll" if request.configuration.yolo else "onRequest",
        }
        if request.configuration.model is not None:
            params["modelId"] = request.configuration.model
        result = await connection.command("session/start", **params)
        return self._bind_session(request, self._open_session(request, result, recorded=None))

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        require_default_mode(request.configuration.mode)
        connection = await self._connect()
        result = await connection.command(
            "session/resume", sessionId=request.native_session_id, excludeItems=True
        )
        native_session_id = self._open_session(request, result, recorded=request.session_model)
        if native_session_id != request.native_session_id:
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "Muse resumed a different session")
        await connection.command(
            "session/setApprovalMode",
            sessionId=native_session_id,
            mode="allowAll" if request.configuration.yolo else "onRequest",
        )
        if request.session_model:
            await self._models.switch_back(lambda model: self._set_model(native_session_id, model))
        elif request.configuration.model:
            # Nothing recorded to switch back to: Muse takes the configured model,
            # so a turn that names none switches back to it rather than to an
            # override the session reported. It may be an alias, so it is not
            # recorded.
            await self._set_model(native_session_id, request.configuration.model)
            self._models.settled(request.configuration.model, reported=False)
        session = self._bind_session(request, native_session_id)
        await self._release_orphaned_requests(connection, native_session_id)
        return session

    async def _release_orphaned_requests(
        self, connection: MuseConnection, native_session_id: str
    ) -> None:
        """Unblock host turns still waiting on approvals nobody can answer.

        The proxy terminalizes any in-flight turn before it resumes a session,
        so requests the host still lists as pending belong to a turn that no
        longer exists on the TTH side; there is no turn to re-issue them under.
        Interrupting their native turn settles them host-side instead of
        leaving the session wedged behind an unanswerable prompt.
        """
        pending = await connection.request("approval/listPending", sessionId=native_session_id)
        orphaned: set[str] = set()
        for rows in (pending.get("approvals"), pending.get("userInputs")):
            for row in _list(rows):
                native_turn_id = _dict(row).get("turnId")
                if isinstance(native_turn_id, str) and native_turn_id:
                    orphaned.add(native_turn_id)
        for native_turn_id in sorted(orphaned):
            await connection.command(
                "turn/interrupt", sessionId=native_session_id, turnId=native_turn_id
            )

    def _open_session(
        self,
        request: StartSessionRequest | ResumeSessionRequest,
        result: dict[str, Any],
        *,
        recorded: str | None,
    ) -> str:
        """Check a started or resumed session and take its model; returns its id."""
        native = result["session"]
        if not native.get("sessionId"):
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "Muse session response has no sessionId")
        if native.get("workspaceRoot") != request.launch.working_directory:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "Muse session workspace differs from the configured directory",
            )
        reported = native.get("modelId")
        reported = reported if isinstance(reported, str) and reported else None
        self._models.opened(
            configured=request.configuration.model, reported=reported, recorded=recorded
        )
        self._normalizer.session_id = native["sessionId"]
        logger.info(
            "muse session bound native_session_id=%s conversation=%s binding=%s model=%s",
            native["sessionId"],
            request.conversation_id,
            request.binding_id,
            reported,
        )
        return native["sessionId"]

    def _bind_session(
        self, request: StartSessionRequest | ResumeSessionRequest, native_session_id: str
    ) -> HarnessSession:
        self._session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=self.kind,
            native_session_id=native_session_id,
            model=request.configuration.model,
            session_model=self._models.session_model,
        )
        return self._session

    def _require(self, session: HarnessSession) -> MuseConnection:
        if self._session is None or self._closed or session.binding_id != self._session.binding_id:
            raise DomainError(ErrorCode.INVALID_STATE, "Muse session is not active")
        assert self._connection is not None
        return self._connection

    async def _set_model(self, native_session_id: str | None, model: str) -> None:
        assert self._connection is not None
        if self._models.active != model:
            try:
                await self._connection.command(
                    "session/setModel",
                    sessionId=native_session_id,
                    model={"modelId": model},
                )
            except DomainError as exc:
                # Only an error Muse answered with is a refusal; a lost host is not.
                if "native_error_code" not in exc.details:
                    raise
                raise DomainError(
                    ErrorCode.PROVIDER_INCOMPATIBLE,
                    f"muse rejected model {model}: {exc.message}",
                    details={**exc.details, "model": model},
                ) from exc
            self._models.applied(model)

    async def _restore_model(self) -> None:
        """Switch back to a baseline the proxy did not record, so a resume does not
        take an override left in place for the session's own model."""
        if self._connection is None or self._session is None:
            return
        model = self._models.restore(self._session.session_model)
        if model is None or self._normalizer.turn_id is not None or _exited(self._process):
            return
        # Best effort: the host may already be gone.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                self._set_model(self._session.native_session_id, model), _RESTORE_TIMEOUT
            )

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        connection = self._require(session)
        if self._normalizer.turn_id == request.turn_id:
            return
        if self._normalizer.turn_id is not None:
            raise DomainError(ErrorCode.CONVERSATION_BUSY, "Muse already has an active turn")
        model = self._models.target(request.model)
        if model is not None:
            await self._set_model(session.native_session_id, model)
        self._normalizer.begin_turn(request.turn_id)
        self.polling = False
        self._resubscribe_failed = False
        native_turn_id = connection.mint_command_id()
        self._normalizer.native_turn_id = native_turn_id
        try:
            result = await connection.command(
                "turn/start",
                commandId=native_turn_id,
                sessionId=session.native_session_id,
                input=[{"type": "text", "text": request.prompt}],
            )
            if result.get("status") != "accepted" or result.get("disposition") not in {
                "started",
                "queued",
            }:
                raise DomainError(ErrorCode.PROTOCOL_ERROR, "Muse did not admit a new turn")
            self._normalizer.mark_admitted(
                result["turnId"], queued=result["disposition"] == "queued"
            )
            self._turn_run_ids[request.turn_id] = [str(result["turnId"])]
        except BaseException:
            await self._disconnected("Muse turn submission outcome is unknown")
            raise
        self._start_watchdog(session, connection)

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        connection = self._require(session)
        if self._normalizer.turn_id != request.turn_id or not self._normalizer.native_turn_id:
            return False
        if self._normalizer.is_queued:
            return False
        command_id = connection.mint_command_id()
        # Before sending: the native turn can complete, holding the turn, before the reply.
        self._normalizer.steer_sent(command_id)
        try:
            result = await connection.command(
                "turn/steer",
                commandId=command_id,
                sessionId=session.native_session_id,
                expectedTurnId=self._normalizer.native_turn_id,
                input=[{"type": "text", "text": request.prompt}],
            )
        except BaseException:
            await self._forget_steer(command_id)
            raise
        if result.get("status") != "accepted":
            await self._forget_steer(command_id)
            return False
        run_ids = self._turn_run_ids.get(request.turn_id)
        if run_ids is not None:
            run_ids.append(command_id)
        return True

    async def turn_model_calls(
        self, session: HarnessSession, turn_id: UUID
    ) -> TurnModelCallsReport:
        """What Muse sent its model on each call of an ended turn, read from
        the session's journal (``ModelCallReader``)."""
        run_ids = self._turn_run_ids.get(turn_id)
        session_id = session.native_session_id
        if not run_ids or not session_id:
            return TurnModelCallsReport(
                status=TurnModelCallsStatus.UNAVAILABLE,
                reason="The turn is not one this Muse session ran.",
            )
        return await await_turn_model_calls(
            session_id=session_id,
            run_ids=tuple(run_ids),
            turn_id=turn_id,
            redaction_patterns=self._redaction_patterns,
        )

    async def _forget_steer(self, command_id: str) -> None:
        for event in self._normalizer.steer_rejected(command_id):
            await self._queue.put(event)

    async def interrupt(self, session: HarnessSession) -> None:
        connection = self._require(session)
        logger.info(
            "muse interrupt requested turn_id=%s native_turn_id=%s queued=%s",
            self._normalizer.turn_id,
            self._normalizer.native_turn_id,
            self._normalizer.is_queued,
        )
        if self._normalizer.turn_id is not None:
            await connection.command(
                "turn/unqueue" if self._normalizer.is_queued else "turn/interrupt",
                sessionId=session.native_session_id,
                turnId=self._normalizer.native_turn_id,
            )

    async def _notification(self, method: str, params: dict[str, Any]) -> None:
        # The reader loop and the push watchdog's replay both feed the
        # normalizer; serialize them so an item's state transitions in order.
        async with self._notify_lock:
            await self._apply_notification(method, params)

    async def _apply_notification(self, method: str, params: dict[str, Any]) -> None:
        if method in {"approval/requested", "userInput/requested"}:
            await self._interaction(method, params)
        else:
            events = self._normalizer.on_notification(method, params)
            if not events:
                # Not an error: the normalizer ignores frames for other
                # sessions/turns and unfamiliar methods. Logged because a
                # frame the host sent and nobody forwarded is exactly what a
                # stalled turn looks like from the proxy.
                self._log_drop("notification", method, params)
            for event in events:
                await self._queue.put(event)

    def _log_drop(self, what: str, method: str, params: dict[str, Any]) -> None:
        reason = self._normalizer.drop_reason(params)
        # A frame filtered out because of *which* session/turn it belongs to
        # is the interesting case. Methods with no TTH mapping and host
        # notifications between turns are routine and stay at DEBUG.
        level = logging.INFO if reason in {"other_session", "other_turn"} else logging.DEBUG
        logger.log(
            level,
            "muse %s not forwarded method=%s reason=%s turnId=%s sessionId=%s",
            what,
            method,
            reason,
            params.get("turnId"),
            params.get("sessionId"),
        )

    async def _interaction(self, method: str, params: dict[str, Any]) -> None:
        turn_id = self._normalizer.turn_id
        if turn_id is None or params.get("sessionId") != self._normalizer.session_id:
            self._log_drop("interaction", method, params)
            return
        if params.get("turnId") != self._normalizer.native_turn_id:
            self._log_drop("interaction", method, params)
            return
        approval = method == "approval/requested"
        native_id = params["approvalId" if approval else "userInputId"]
        key = _interaction_key(method, params)
        if key in self._interaction_keys:
            logger.info("muse interaction already forwarded key=%s", key)
            return
        logger.info(
            "muse interaction forwarded method=%s native_id=%s turnId=%s",
            method,
            native_id,
            params.get("turnId"),
        )
        payload: ApprovalRequestPayload | StructuredQuestionPayload
        pending_entry: _PendingInteraction
        if approval:
            choice_ids: dict[ApprovalDecision, str] = {}
            for row in map(_dict, _list(params.get("availableChoices"))):
                decision = _DECISIONS.get(str(row.get("decision")))
                if decision is not None and decision not in choice_ids:
                    choice_ids[decision] = str(row["choiceId"])
            decisions = tuple(choice_ids)
            action = _approval_action(_dict(params.get("subject")))
            payload = ApprovalRequestPayload(
                tool_name=self._normalizer.redact(str(params.get("toolName") or "tool")),
                command_args=action.argv if isinstance(action, CommandApprovalAction) else None,
                path=action.path if isinstance(action, FileApprovalAction) else None,
                operation=action.operation if isinstance(action, FileApprovalAction) else None,
                summary=self._normalizer.redact(str(params.get("rawArgs") or "")),
                action=action,
                available_decisions=decisions,
            )
            pending_entry = _PendingApproval(
                approval_id=str(params["approvalId"]),
                requirement_id=params["currentRequirementId"],
                choice_ids=choice_ids,
            )
        else:
            questions = canonical_questions(
                [
                    {
                        **row,
                        "multiSelect": _dict(row.get("selection")).get("mode") == "multiple",
                        "allowOther": True,
                    }
                    for row in map(_dict, _list(params.get("questions")))
                ]
            )
            payload = StructuredQuestionPayload(questions=questions)
            pending_entry = _PendingQuestion(
                user_input_id=str(params["userInputId"]),
                questions=questions,
            )
        identity = uuid4()
        self._pending[identity] = pending_entry
        self._interaction_keys.add(key)
        await self._queue.put(
            HarnessInteractionRequest(
                payload=InteractionRequestedPayload(
                    turn_id=turn_id,
                    interaction_id=identity,
                    kind=InteractionKind.APPROVAL
                    if approval
                    else InteractionKind.STRUCTURED_QUESTION,
                    request=payload,
                ),
                provider_correlation={"native_id": native_id},
            )
        )

    # -- push-subscription watchdog -------------------------------------------
    #
    # Muse's push delivery to a subscribed connection dies silently after a
    # few hundred view events in a busy turn (observed twice on 2026-09-06:
    # no view/gap, no error, the host keeps working and journals everything,
    # the connection stays usable for requests, but nothing is pushed again).
    # Paged reads of the same view keep working, so a stalled turn is checked
    # against them and, when the subscription is dead, re-established with
    # session/resume while the missed durable events are replayed.

    def _start_watchdog(self, session: HarnessSession, connection: MuseConnection) -> None:
        self._stop_watchdog()
        self._watchdog = asyncio.create_task(
            self._push_watchdog(session, connection), name="muse-push-watchdog"
        )

    def _stop_watchdog(self) -> None:
        task, self._watchdog = self._watchdog, None
        if task is not None and not task.done():
            task.cancel()

    def _turn_active(self) -> bool:
        # A method call rather than an inline check: the turn ends inside
        # awaits the type checker cannot see through.
        return not self._closed and self._normalizer.turn_id is not None

    async def _push_watchdog(self, session: HarnessSession, connection: MuseConnection) -> None:
        seen_frames = connection.frames_in
        self.polling = False
        try:
            while self._turn_active():
                await asyncio.sleep(
                    self._push_poll_interval if self.polling else self._push_stall_probe
                )
                if not self._turn_active():
                    return
                if connection.frames_in != seen_frames:
                    seen_frames = connection.frames_in
                    if self.polling:
                        # A frame arrived on its own: push delivery is back.
                        logger.info(
                            "muse push delivery resumed on turn %s; leaving polling mode",
                            self._normalizer.native_turn_id,
                        )
                        self.polling = False
                    continue
                try:
                    recovered = await self._recover_push(session, connection)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - a failed probe must not end the turn
                    logger.exception("muse push watchdog probe failed")
                    continue
                seen_frames = connection.frames_in
                if recovered:
                    self.push_recoveries += 1
        except asyncio.CancelledError:
            return

    async def _page_backward(
        self, connection: MuseConnection, native_session_id: str
    ) -> list[tuple[str, dict[str, Any]]]:
        """Newest-first pages of the view until an already-forwarded event.

        Returns the unseen events in delivery order; empty when the view holds
        nothing beyond what push delivery already brought.
        """
        unseen: list[tuple[str, dict[str, Any]]] = []
        cursor: str | None = None
        for _ in range(self._push_recovery_max_pages):
            params: dict[str, Any] = {
                "sessionId": native_session_id,
                "direction": "backward",
                "limit": self._push_recovery_page_limit,
            }
            if cursor is not None:
                params["cursor"] = cursor
            result = await connection.request("view/page", **params)
            events = [
                (str(row["method"]), _dict(row.get("params")))
                for row in map(_dict, _list(result.get("events")))
                if isinstance(row.get("method"), str)
            ]
            if not events:
                break
            page_unseen: list[tuple[str, dict[str, Any]]] = []
            hit_known = False
            for method, event_params in reversed(events):
                verdict = self._classify_event(method, event_params)
                if verdict == "new":
                    page_unseen.append((method, event_params))
                elif verdict == "known":
                    hit_known = True
                    break
                # "irrelevant" (other turns, unmapped item kinds, the fold's
                # provisional rendering of the open turn) neither proves nor
                # disproves delivery of what lies beneath it.
            unseen = list(reversed(page_unseen)) + unseen
            next_cursor = result.get("nextCursor")
            if hit_known or not isinstance(next_cursor, str) or next_cursor == cursor:
                break
            cursor = next_cursor
        return unseen

    def _classify_event(self, method: str, params: dict[str, Any]) -> str:
        if method in {"approval/requested", "userInput/requested"}:
            if self._normalizer.turn_id is None:
                return "irrelevant"
            if params.get("sessionId") != self._normalizer.session_id:
                return "irrelevant"
            if params.get("turnId") != self._normalizer.native_turn_id:
                return "irrelevant"
            if _interaction_key(method, params) in self._interaction_keys:
                return "known"
            return "new"
        return self._normalizer.classify(method, params)

    async def _recover_push(self, session: HarnessSession, connection: MuseConnection) -> bool:
        native_session_id = session.native_session_id
        if not native_session_id:
            return False
        unseen = await self._page_backward(connection, native_session_id)
        if not unseen:
            if not self.polling:
                logger.info(
                    "muse turn %s quiet for %.0fs; view has nothing new (push subscription alive)",
                    self._normalizer.native_turn_id,
                    self._push_stall_probe,
                )
            return False
        methods = [method for method, _ in unseen]
        if self.polling:
            logger.info(
                "muse turn %s: polled %d view events (%s)",
                self._normalizer.native_turn_id,
                len(unseen),
                ", ".join(sorted(set(methods))),
            )
        else:
            logger.warning(
                "muse push subscription stalled on turn %s: view holds %d undelivered events "
                "(%s); replaying and polling every %.0fs",
                self._normalizer.native_turn_id,
                len(unseen),
                ", ".join(sorted(set(methods))),
                self._push_poll_interval,
            )
            self.polling = True
            if not self._resubscribe_failed:
                # Worth one try per turn: cheap, and it does restore push on a
                # healthy host. It has not been seen to revive a dead one.
                self._resubscribe_failed = not await self._resubscribe(
                    connection, native_session_id
                )
        for method, params in unseen:
            replay = {key: value for key, value in params.items() if key != "viewCursor"}
            await self._notification(method, replay)
        return True

    async def _resubscribe(self, connection: MuseConnection, native_session_id: str) -> bool:
        """Re-attach this connection to the session's view subscription.

        ``session/resume`` on an already-loaded session is accepted by the host
        and subscribes the connection after the given cursor; it serves no
        history for a cursor resume, which is why the gap is replayed from
        paged reads instead. Best effort: a refused resume leaves the turn on
        paged polling, which the watchdog keeps doing every probe interval.
        """
        params: dict[str, Any] = {"sessionId": native_session_id, "excludeItems": True}
        cursor = self._normalizer.last_view_cursor
        if cursor:
            params["cursor"] = cursor
        try:
            result = await connection.command("session/resume", **params)
        except DomainError as exc:
            # A cursor last observed on an ephemeral push (item/started,
            # deltas) is not always an anchor the host accepts; the
            # subscription matters more than the anchor, so retry from the
            # head. The gap is replayed from paged reads regardless.
            if cursor and exc.details.get("native_error_reason") == "missingAnchor":
                logger.info("muse session/resume rejected cursor %s; resuming from head", cursor)
                del params["cursor"]
                try:
                    result = await connection.command("session/resume", **params)
                except DomainError as retry_exc:
                    logger.warning("muse session/resume for re-subscription refused: %s", retry_exc)
                    return False
            else:
                logger.warning("muse session/resume for re-subscription refused: %s", exc)
                return False
        native = _dict(result.get("session"))
        if native.get("sessionId") != native_session_id:
            logger.warning("muse session/resume re-subscribed a different session; ignoring")
            return False
        history = _dict(result.get("history"))
        logger.info(
            "muse re-subscribed session %s after cursor %s (active turn %s, history %s)",
            native_session_id,
            self._normalizer.last_view_cursor,
            native.get("activeTurnId"),
            history.get("noneReason") or history.get("mode"),
        )
        # ``projectionUnavailable`` is what a host whose view projection has
        # died answers; the subscription it grants never delivers.
        return history.get("noneReason") != "projectionUnavailable"

    async def answer_interaction(self, session: HarnessSession, answer: InteractionAnswer) -> None:
        self._require(session)
        task = self._answer_tasks.get(answer.interaction_id)
        if task is None:
            # Like the SDK approval router, claim the decision before awaiting
            # IO. Concurrent delivery and replay share the original outcome,
            # including failures whose native settlement may be unknown.
            task = asyncio.create_task(self._send_answer(session, answer))
            self._answer_tasks[answer.interaction_id] = task
        await asyncio.shield(task)

    async def _send_answer(self, session: HarnessSession, answer: InteractionAnswer) -> None:
        connection = self._require(session)
        pending = self._pending.get(answer.interaction_id)
        if pending is None:
            raise DomainError(ErrorCode.INVALID_STATE, "Muse has no matching pending interaction")
        if isinstance(pending, _PendingApproval):
            choice_id = (
                pending.choice_ids.get(answer.decision) if answer.decision is not None else None
            )
            if choice_id is None:
                raise DomainError(ErrorCode.INVALID_STATE, "Muse approval decision is unavailable")
            await connection.command(
                "approval/decide",
                sessionId=session.native_session_id,
                approvalId=pending.approval_id,
                requirementId=pending.requirement_id,
                choiceId=choice_id,
            )
        else:
            values = canonical_answer_values(answer, pending.questions)
            answers: list[dict[str, Any]] = []
            for question in pending.questions:
                selected = values[question.id]
                native: dict[str, Any] = {"questionId": question.id}
                if any(
                    value not in {option.value for option in question.options} for value in selected
                ):
                    native["freeText"] = "\n".join(selected)
                elif question.multi_select:
                    native["selectedLabels"] = selected
                else:
                    native["selectedLabel"] = selected[0]
                answers.append(native)
            await connection.command(
                "userInput/answer",
                sessionId=session.native_session_id,
                userInputId=pending.user_input_id,
                answers=answers,
            )
        del self._pending[answer.interaction_id]
        if answer.decision is ApprovalDecision.CANCEL:
            # MSP's ``abort`` choice refuses only this request and the turn
            # carries on; cancel means deny and end the turn.
            await self._interrupt_after_cancel(session)

    async def _interrupt_after_cancel(self, session: HarnessSession) -> None:
        """Best effort: Muse already has the decision, so the answer succeeded.

        A failure here (the turn may have ended on its own) must not fail the
        cached answer outcome, which every replay of this answer shares.
        """
        try:
            await self.interrupt(session)
        except Exception:  # noqa: BLE001
            logger.warning(
                "muse interrupt after a cancelled interaction failed turn_id=%s",
                self._normalizer.turn_id,
                exc_info=True,
            )

    async def _disconnected(self, message: str) -> None:
        if not self._closed:
            for event in self._normalizer.disconnected(message):
                await self._queue.put(event)

    def events(
        self, session: HarnessSession
    ) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
        self._require(session)

        async def stream() -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
            while (item := await self._queue.get()) is not None:
                yield item

        return stream()

    async def close(self, session: HarnessSession) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_watchdog()
        await self._restore_model()
        if self._connection is not None:
            await self._connection.close()
        await asyncio.gather(*self._answer_tasks.values(), return_exceptions=True)
        await self._queue.put(None)
        if self._config_dir is not None:
            remove_config_dir(self._config_dir)
            self._config_dir = None
