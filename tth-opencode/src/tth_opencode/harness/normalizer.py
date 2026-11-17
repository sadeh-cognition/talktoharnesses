"""OpenCode SSE/HTTP events → canonical HarnessEvent normalization."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid5

from tth_types.enums import (
    ApprovalDecision,
    ErrorCode,
    FileOperation,
    InteractionKind,
    ToolOutcome,
)
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    CostUpdatedPayload,
    HarnessEvent,
    InteractionRequestedPayload,
    ProviderWarningPayload,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
    TurnOutcomeUnknownPayload,
)
from tth_types.harness import (
    ApprovalAction,
    ApprovalRequestPayload,
    CanonicalQuestion,
    CommandApprovalAction,
    FileApprovalAction,
    StructuredQuestionPayload,
    limit_tool_output_tail,
)
from tth_types.turn_failures import provider_failure_code
from tth_types.usage import TurnUsage

from tth_opencode.harness.schemas import OpenCodeStepFinishPart, parse_server_event
from tth_opencode.shared.redaction import StreamingTextRedactor

_NS = UUID("d0f6b2c4-5e7a-619c-bd3f-4a5b6c7d8e9f")
# What a redacted secret reads as in everything this adapter publishes.
_REDACTED = "***"
# apply_patch reports each file's change in ``metadata.files[].type``.
_PATCH_OPERATIONS = {
    "add": FileOperation.CREATE,
    "update": FileOperation.MODIFY,
    "delete": FileOperation.DELETE,
}


def _stable_uuid(native_key: str) -> UUID:
    return uuid5(_NS, native_key)


@dataclass
class _ReasoningPart:
    """A reasoning part OpenCode announced, as far as its deltas told it.

    ``raw`` is what the deltas carried, to compare with the whole part
    OpenCode sends when it ends; ``text`` is what was published of it.
    """

    reasoning_id: UUID
    redactor: StreamingTextRedactor
    raw: str = ""
    text: str = ""
    started: bool = False
    completed: bool = False


class OpenCodeNormalizer:
    def __init__(self) -> None:
        self._native_session_id: str | None = None
        self._active_turn_id: UUID | None = None
        self._resync_mode = False
        self._message_id: UUID | None = None
        self._message_text = ""
        self._message_redactor = StreamingTextRedactor()
        self._message_model: str | None = None
        # Counts the message deltas OpenCode sent this turn; a published
        # delta carries its count as its sequence.
        self._message_seq = 0
        self._has_assistant_message = False
        # The turn's reasoning parts by part id. A delta names only its part,
        # so the part's announcement is what tells reasoning from the answer.
        self._reasoning: dict[str, _ReasoningPart] = {}
        self._seen_native_ids: set[str] = set()
        self._seen_offsets: set[str] = set()
        self._redaction_patterns: tuple[str, ...] = ()
        self._child_sessions: set[str] = set()
        self._turn_child_sessions: set[str] = set()
        self._root_message_id: str | None = None
        self._usage = TurnUsage()
        self._cost = Decimal(0)
        # Steer messages sent for the active turn that no assistant message answers yet.
        self._steers: set[str] = set()
        self._held = False

    @property
    def turn_active(self) -> bool:
        return self._active_turn_id is not None

    def steer_sent(self, message_id: str) -> None:
        """Keep the turn open until OpenCode answers the steer message ``message_id``.

        OpenCode answers a message posted while the session is busy in the same
        busy period, with an assistant message whose parent is the steer; one
        that lands as the session goes idle starts another busy period.
        """
        if self._active_turn_id is not None:
            self._steers.add(message_id)

    def steer_rejected(self, message_id: str) -> list[HarnessEvent]:
        """Forget a steer OpenCode refused; end the turn if only it held the turn open."""
        self._steers.discard(message_id)
        if self._held and not self._steers:
            self._held = False
            return self._session_status({"status": "idle"})
        return []

    def set_redaction_patterns(self, patterns: Sequence[str]) -> None:
        self._redaction_patterns = tuple(sorted((p for p in patterns if p), key=len, reverse=True))

    def set_session(self, native_session_id: str, *, resync: bool = False) -> None:
        self._native_session_id = native_session_id
        self._resync_mode = resync

    def begin_turn(self, turn_id: UUID, *, root_message_id: str | None = None) -> None:
        self._active_turn_id = turn_id
        self._message_id = None
        self._message_text = ""
        self._message_model = None
        self._message_seq = 0
        self._has_assistant_message = False
        self._reasoning = {}
        self._turn_child_sessions.clear()
        self._root_message_id = root_message_id
        self._usage.reset()
        self._cost = Decimal(0)
        self._steers.clear()
        self._held = False

    def import_seen(
        self,
        native_ids: frozenset[str],
        stream_offsets: frozenset[str],
    ) -> None:
        self._seen_native_ids.update(native_ids)
        self._seen_offsets.update(stream_offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(self._seen_native_ids), frozenset(self._seen_offsets)

    def on_server_event(self, raw: dict[str, Any]) -> list[HarnessEvent]:
        event = parse_server_event(raw)
        props = event.properties
        # Child discovery must run before session filtering so parentID events
        # whose sessionID is the new child are not dropped as foreign.
        session_info = _mapping(props.get("info"))
        parent_id = props.get("parentID") or session_info.get("parentID")
        if event.type.startswith("session.") and parent_id == self._native_session_id:
            child = props.get("sessionID") or session_info.get("id")
            if isinstance(child, str):
                self._child_sessions.add(child)
                if self._active_turn_id is not None:
                    self._turn_child_sessions.add(child)
            return []
        session_id = props.get("sessionID") or props.get("session_id")
        if isinstance(session_id, str) and not self.accepts_session(session_id):
            return []
        if event.type in {"session.status", "session.idle"} and (
            not isinstance(session_id, str) or not self.accepts_terminal_session(session_id)
        ):
            return []
        if event.type in {
            "server.connected",
            "server.heartbeat",
            "permission.asked",
            "permission.replied",
            "question.asked",
            "question.replied",
            "question.rejected",
        }:
            return []
        if event.type == "message.part.delta":
            return self._part_delta(props)
        if event.type == "message.part.updated":
            return self._part_updated(props)
        if event.type == "message.updated":
            self._record_message_model(props)
            self._steer_answered(props)
            return []
        if event.type == "session.error":
            return self._session_error(props)
        if event.type == "session.status":
            return self._session_status(props)
        if event.type == "session.idle":
            return self._session_status({**props, "status": props.get("status") or "idle"})
        # Unknown event types fail the runtime.
        if event.type not in {
            "catalog.updated",
            "integration.updated",
            "message.updated",
            "plugin.added",
            "reference.updated",
            "session.created",
            "session.updated",
            "session.diff",
            "todo.updated",
        }:
            raise DomainError(
                ErrorCode.UNSUPPORTED_NATIVE_EVENT,
                f"unsupported opencode event type: {event.type}",
            )
        return []

    def _session_error(self, props: dict[str, Any]) -> list[HarnessEvent]:
        """End the turn a root ``session.error`` reports: an abort as interrupted.

        OpenCode follows it with ``session.idle``, which then finds no active
        turn. A child session's error stays inside that subagent.
        """
        session_id = props.get("sessionID")
        if isinstance(session_id, str) and not self.accepts_terminal_session(session_id):
            return []
        error = props.get("error")
        typed: dict[str, object] = cast(dict[str, object], error) if isinstance(error, dict) else {}
        name = str(typed.get("name") or "UnknownError")
        if name == "MessageAbortedError":
            return self._session_status({"status": "aborted"})
        # An ``APIError`` carries the provider's answer: the HTTP status and
        # the response body beside OpenCode's own wording of it.
        data = _mapping(typed.get("data"))
        detail = data.get("message")
        status = data.get("statusCode")
        return self._session_status(
            {"status": "error"},
            failure=f"{name}: {detail}" if detail else name,
            # The provider's words without OpenCode's error name before them.
            failure_detail=[detail, data.get("responseBody")],
            http_status=status
            if isinstance(status, int) and not isinstance(status, bool)
            else None,
        )

    def _record_message_model(self, props: dict[str, Any]) -> None:
        """Note which model wrote the root session's assistant message.

        OpenCode names it ``providerID/modelID``, the form a harness or turn
        selects a model with.
        """
        if self._active_turn_id is None or self._resync_mode:
            return
        info = props.get("info")
        if not isinstance(info, dict):
            return
        typed = cast(dict[str, object], info)
        session_id = typed.get("sessionID")
        provider_id = typed.get("providerID")
        model_id = typed.get("modelID")
        if (
            typed.get("role") == "assistant"
            and isinstance(session_id, str)
            and self.accepts_terminal_session(session_id)
            and isinstance(provider_id, str)
            and provider_id
            and isinstance(model_id, str)
            and model_id
        ):
            self._message_model = f"{provider_id}/{model_id}"

    def _steer_answered(self, props: dict[str, Any]) -> None:
        info = _mapping(props.get("info"))
        if info.get("role") == "assistant" and info.get("parentID") in self._steers:
            self._steers.discard(cast(str, info["parentID"]))
            self._held = False

    def accepts_session(self, session_id: str) -> bool:
        return session_id == self._native_session_id or session_id in self._child_sessions

    def accepts_terminal_session(self, session_id: str) -> bool:
        return session_id == self._native_session_id

    def usage_history_requests(self) -> tuple[tuple[str, str | None], ...]:
        if self._native_session_id is None:
            return ()
        children = tuple((session_id, None) for session_id in sorted(self._turn_child_sessions))
        return ((self._native_session_id, self._root_message_id), *children)

    def on_message_history(
        self,
        session_id: str,
        messages: list[object],
        *,
        after_message_id: str | None,
    ) -> None:
        include = after_message_id is None
        for item in messages:
            message = _mapping(item)
            info = _mapping(message.get("info"))
            if not include and info.get("id") == after_message_id:
                include = True
            if not include:
                continue
            parts = message.get("parts")
            if not isinstance(parts, list):
                continue
            for part_obj in cast(list[object], parts):
                part = _mapping(part_obj)
                if part.get("type") == "step-finish":
                    self._record_usage(OpenCodeStepFinishPart.model_validate(part), session_id)

    def on_permission(
        self,
        *,
        permission_id: str,
        tool: str | None,
        title: str | None,
        interaction_id: UUID,
        permission: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            raise DomainError(ErrorCode.INVALID_STATE, "permission without active turn")
        del permission_id
        action = _approval_action(permission, metadata or {})
        command_args: tuple[str, ...] | None = None
        path: str | None = None
        operation: FileOperation | None = None
        if isinstance(action, CommandApprovalAction):
            command_args = action.argv
        elif isinstance(action, FileApprovalAction):
            path = action.path
            operation = action.operation
        return [
            InteractionRequestedPayload(
                turn_id=self._active_turn_id,
                interaction_id=interaction_id,
                kind=InteractionKind.APPROVAL,
                request=ApprovalRequestPayload(
                    tool_name=tool,
                    command_args=command_args,
                    path=path,
                    operation=operation,
                    summary=title or tool,
                    action=action,
                    available_decisions=(
                        ApprovalDecision.ALLOW_ONCE,
                        ApprovalDecision.DENY,
                        ApprovalDecision.CANCEL,
                    ),
                ),
            )
        ]

    def on_question(
        self,
        *,
        question_id: str,
        questions: tuple[CanonicalQuestion, ...],
        interaction_id: UUID,
    ) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            raise DomainError(ErrorCode.INVALID_STATE, "question without active turn")
        del question_id
        return [
            InteractionRequestedPayload(
                turn_id=self._active_turn_id,
                interaction_id=interaction_id,
                kind=InteractionKind.STRUCTURED_QUESTION,
                request=StructuredQuestionPayload(questions=questions),
            )
        ]

    def on_outcome_unknown(self, message: str) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        events: list[HarnessEvent] = [
            TurnOutcomeUnknownPayload(
                turn_id=self._active_turn_id,
                message=message,
            )
        ]
        self._active_turn_id = None
        return events

    def _part_delta(self, props: dict[str, Any]) -> list[HarnessEvent]:
        if self._active_turn_id is None or self._resync_mode:
            return []
        message_id = str(props.get("messageID") or "")
        part_id = str(props.get("partID") or "")
        field = str(props.get("field") or "")
        delta = str(props.get("delta") or "")
        if field not in {"text", "content"} or not delta:
            return []
        reasoning = self._reasoning.get(part_id)
        if reasoning is not None:
            if reasoning.completed:
                return []
            reasoning.raw += delta
            return self._reasoning_text(reasoning, reasoning.redactor.feed(delta))
        key = f"{message_id}:{part_id}:{self._message_seq + 1}"
        if key in self._seen_offsets:
            return []
        events: list[HarnessEvent] = []
        if self._message_id is None:
            self._message_id = _stable_uuid(f"msg:{message_id or part_id}")
            self._message_redactor = self._redactor()
            self._has_assistant_message = True
            events.append(
                AssistantMessageStartedPayload(
                    turn_id=self._active_turn_id,
                    message_id=self._message_id,
                )
            )
        self._message_seq += 1
        self._seen_offsets.add(key)
        events.extend(self._message_delta(self._message_redactor.feed(delta), self._message_seq))
        return events

    def _message_delta(self, text: str, sequence: int) -> list[HarnessEvent]:
        """The open message's next delta; none while the redactor holds the text back."""
        assert self._active_turn_id is not None and self._message_id is not None
        if not text:
            return []
        self._message_text += text
        return [
            AssistantMessageDeltaPayload(
                turn_id=self._active_turn_id,
                message_id=self._message_id,
                sequence=sequence,
                text=text,
            )
        ]

    def _part_updated(self, props: dict[str, Any]) -> list[HarnessEvent]:
        part = _mapping(props.get("part"))
        if part.get("type") == "tool":
            return self._tool_updated(part)
        if part.get("type") == "reasoning":
            return self._reasoning_updated(part)
        if part.get("type") != "step-finish":
            return []
        parsed = OpenCodeStepFinishPart.model_validate(part)
        self._record_usage(parsed, parsed.sessionID)
        return []

    def _reasoning_updated(self, part: dict[str, Any]) -> list[HarnessEvent]:
        """Note a reasoning part, and complete it once OpenCode says it ended.

        OpenCode announces the part before its text streams and sends it
        again, whole, when it ends (``time.end``).
        """
        session_id = part.get("sessionID")
        part_id = part.get("id")
        if (
            self._active_turn_id is None
            or self._resync_mode
            or not isinstance(session_id, str)
            or not self.accepts_session(session_id)
            or not isinstance(part_id, str)
        ):
            return []
        reasoning = self._reasoning.get(part_id)
        if reasoning is None:
            reasoning = self._reasoning[part_id] = _ReasoningPart(
                _stable_uuid(f"reasoning:{session_id}:{part_id}"), self._redactor()
            )
        if reasoning.completed or _mapping(part.get("time")).get("end") is None:
            return []
        return self._complete_reasoning(reasoning, str(part.get("text") or ""))

    def _reasoning_text(self, reasoning: _ReasoningPart, text: str) -> list[HarnessEvent]:
        """The part's next delta, starting its reasoning first; none for no text."""
        assert self._active_turn_id is not None
        if not text:
            return []
        events: list[HarnessEvent] = []
        if not reasoning.started:
            reasoning.started = True
            events.append(
                ReasoningStartedPayload(
                    turn_id=self._active_turn_id, reasoning_id=reasoning.reasoning_id
                )
            )
        reasoning.text += text
        events.append(
            ReasoningDeltaPayload(
                turn_id=self._active_turn_id, reasoning_id=reasoning.reasoning_id, text=text
            )
        )
        return events

    def _complete_reasoning(
        self, reasoning: _ReasoningPart, whole: str | None
    ) -> list[HarnessEvent]:
        """Complete a reasoning part on its whole text, or as far as it streamed.

        Deltas publish what the stream left out. A whole text that differs
        from what streamed wins: the completion carries it. A part that never
        had text publishes nothing.
        """
        assert self._active_turn_id is not None
        reasoning.completed = True
        events: list[HarnessEvent] = []
        if whole is None or whole.startswith(reasoning.raw):
            rest = "" if whole is None else whole[len(reasoning.raw) :]
            tail = reasoning.redactor.feed(rest) + reasoning.redactor.flush()
            events = self._reasoning_text(reasoning, tail)
        elif reasoning.started:
            reasoning.text = str(self._redact(whole))
        else:
            events = self._reasoning_text(reasoning, str(self._redact(whole)))
        if reasoning.started:
            events.append(
                ReasoningCompletedPayload(
                    turn_id=self._active_turn_id,
                    reasoning_id=reasoning.reasoning_id,
                    text=reasoning.text,
                )
            )
        return events

    def _close_streams(self) -> list[HarnessEvent]:
        """Complete the turn's open reasoning and message, publishing what was held back."""
        assert self._active_turn_id is not None
        events: list[HarnessEvent] = []
        for reasoning in self._reasoning.values():
            if not reasoning.completed:
                events.extend(self._complete_reasoning(reasoning, None))
        if self._message_id is not None:
            events.extend(
                self._message_delta(self._message_redactor.flush(), self._message_seq + 1)
            )
            events.append(
                AssistantMessageCompletedPayload(
                    turn_id=self._active_turn_id,
                    message_id=self._message_id,
                    text=self._message_text,
                    model=self._message_model,
                )
            )
            self._message_id = None
            self._message_text = ""
            self._message_model = None
        return events

    def _redactor(self) -> StreamingTextRedactor:
        """Redacts a stream chunk by chunk, a secret split across chunks included."""
        return StreamingTextRedactor(self._redaction_patterns, replacement=_REDACTED)

    def _tool_updated(self, part: dict[str, Any]) -> list[HarnessEvent]:
        session_id = part.get("sessionID")
        if (
            self._active_turn_id is None
            or self._resync_mode
            or not isinstance(session_id, str)
            or not self.accepts_session(session_id)
        ):
            return []
        state = _mapping(part.get("state"))
        status = state.get("status")
        if status not in {"running", "completed", "error"}:
            return []
        native_key = f"opencode-tool:{session_id}:{part['callID']}"
        if f"{native_key}:finished" in self._seen_native_ids:
            return []
        tool_id = _stable_uuid(native_key)
        tool_name = self._redact(str(part["tool"]))
        turn_id = self._active_turn_id
        events: list[HarnessEvent] = []
        if f"{native_key}:started" not in self._seen_native_ids:
            events.extend(
                [
                    ToolRequestedPayload(
                        turn_id=turn_id,
                        tool_id=tool_id,
                        tool_name=tool_name,
                        arguments=self._redact(_mapping(state.get("input"))),
                    ),
                    ToolStartedPayload(turn_id=turn_id, tool_id=tool_id, tool_name=tool_name),
                ]
            )
            self._seen_native_ids.add(f"{native_key}:started")
        if status == "completed":
            events.append(
                ToolCompletedPayload(
                    turn_id=turn_id,
                    tool_id=tool_id,
                    tool_name=tool_name,
                    outcome=ToolOutcome.SUCCESS,
                    output_tail=limit_tool_output_tail(self._redact(str(state.get("output", "")))),
                )
            )
        elif status == "error":
            events.append(
                ToolFailedPayload(
                    turn_id=turn_id,
                    tool_id=tool_id,
                    tool_name=tool_name,
                    message=self._redact(str(state.get("error", "tool failed"))),
                )
            )
        if status in {"completed", "error"}:
            self._seen_native_ids.add(f"{native_key}:finished")
        return events

    def _record_usage(self, part: OpenCodeStepFinishPart, session_id: str) -> None:
        if (
            self._active_turn_id is None
            or self._resync_mode
            or not self.accepts_session(session_id)
        ):
            return
        native_key = f"opencode-step:{session_id}:{part.id}"
        if native_key in self._seen_native_ids:
            return
        self._seen_native_ids.add(native_key)
        self._cost += Decimal(str(part.cost))
        # A step that reports no total leaves the turn without one: a sum of
        # only the steps that did report would understate it.
        self._usage.add(
            self._active_turn_id,
            input_tokens=part.tokens.input,
            output_tokens=part.tokens.output,
            total_tokens=part.tokens.total,
            cached_input_tokens=part.tokens.cache.read,
        )

    def _session_status(
        self,
        props: dict[str, Any],
        *,
        failure: str = "opencode session status failed",
        failure_detail: object = None,
        http_status: int | None = None,
    ) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        status_obj = props.get("status")
        if isinstance(status_obj, dict):
            typed = cast(dict[str, object], status_obj)
            status = str(typed.get("type") or "").lower()
        else:
            status = str(status_obj or "").lower()
        if status == "retry":
            return self._retry(_mapping(status_obj))
        if status in {"idle", "completed", "done"} and self._steers and not self._held:
            # A steer posted as the session went idle runs in the next busy
            # period, whose idle ends the turn.
            self._held = True
            return []
        self._steers.clear()
        self._held = False
        events = self._close_streams()
        if status in {"idle", "completed", "done"}:
            if self._usage.reported:
                events.extend(self._usage.report(self._active_turn_id))
                # OpenCode qualifies its native message/step costs as USD in ACP usage.
                events.append(
                    CostUpdatedPayload(
                        turn_id=self._active_turn_id, cost=str(self._cost), currency="USD"
                    )
                )
            events.append(
                TurnCompletedPayload(
                    turn_id=self._active_turn_id,
                    terminal_reason=status,
                    has_assistant_message=self._has_assistant_message,
                )
            )
            self._active_turn_id = None
        elif status in {"aborted", "interrupted", "cancelled"}:
            events.append(
                TurnInterruptedPayload(
                    turn_id=self._active_turn_id,
                    reason=status,
                )
            )
            self._active_turn_id = None
        elif status in {"error", "failed"}:
            events.append(
                TurnFailedPayload(
                    turn_id=self._active_turn_id,
                    error_code=provider_failure_code(
                        failure, detail=failure_detail, http_status=http_status
                    ),
                    message=str(self._redact(failure)),
                )
            )
            self._active_turn_id = None
        return events

    def _retry(self, status: dict[str, Any]) -> list[HarnessEvent]:
        """Surface a request OpenCode retries itself; the turn goes on.

        OpenCode backs off and retries a failed model request (a rate limit,
        an upstream error) with no other event, so without the warning a
        retrying turn looks stalled.
        """
        attempt = status.get("attempt")
        reason = str(status.get("message") or "the model request failed")
        prefix = f"OpenCode retry {attempt}" if isinstance(attempt, int) else "OpenCode retry"
        message = str(self._redact(f"{prefix}: {reason}"))
        return [ProviderWarningPayload(message=message, code="provider_retry")]

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            for pattern in self._redaction_patterns:
                if pattern:
                    value = value.replace(pattern, _REDACTED)
        elif isinstance(value, dict):
            return {
                self._redact(key): self._redact(item)
                for key, item in cast(dict[str, Any], value).items()
            }
        elif isinstance(value, list):
            return [self._redact(item) for item in cast(list[Any], value)]
        return value


def _approval_action(permission: str | None, metadata: dict[str, Any]) -> ApprovalAction | None:
    """Extract a typed action only from structured permission fields — never titles.

    The shell tool asks ``bash`` with the whole command in ``metadata.command``.
    The edit and write tools both ask ``edit`` with ``metadata.filepath``, so
    the event cannot tell a new file from an existing one; MODIFY is reported
    and the proxy's strict path resolution drops the action (manual approval)
    when the file does not exist yet. apply_patch also asks ``edit``, joins its
    relative paths into ``filepath`` and lists each change in ``files``; only
    a single-file patch maps.
    """
    if permission == "bash":
        command = metadata.get("command")
        if isinstance(command, str) and command:
            return CommandApprovalAction(argv=(command,))
        return None
    if permission != "edit":
        return None
    files = metadata.get("files")
    if files is not None:
        if not isinstance(files, list) or len(cast(list[object], files)) != 1:
            return None
        entry = _mapping(cast(list[object], files)[0])
        file_path = entry.get("filePath")
        operation = _PATCH_OPERATIONS.get(str(entry.get("type")))
        if not isinstance(file_path, str) or not file_path or operation is None:
            return None
        if entry.get("movePath") is not None:
            return None
        return FileApprovalAction(path=file_path, operation=operation)
    file_path = metadata.get("filepath")
    if isinstance(file_path, str) and file_path:
        return FileApprovalAction(path=file_path, operation=FileOperation.MODIFY)
    return None


def _mapping(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in cast(dict[object, object], value).items()}
