"""Stateful ACP native → canonical HarnessEvent normalization."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from typing import Any, cast
from uuid import UUID, uuid4, uuid5

from tth_types.enums import (
    ApprovalDecision,
    ErrorCode,
    InteractionKind,
    ToolOutcome,
)
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    HarnessEvent,
    InteractionRequestedPayload,
    PlanCreatedPayload,
    PlanUpdatedPayload,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolOutputDeltaPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
    TurnOutcomeUnknownPayload,
)
from tth_types.harness import (
    ApprovalRequestPayload,
    CanonicalQuestion,
    PlanItem,
    StructuredQuestionPayload,
    limit_tool_output_tail,
)
from tth_types.usage import TurnUsage

from tth_antigravity.shared.redaction import StreamingTextRedactor

# Namespace for deriving stable UUIDs from native IDs within a session.
_NS = UUID("a7c3e9f1-2b4d-4e6f-8a0c-1d2e3f4a5b6c")


def _stable_uuid(native_key: str) -> UUID:
    return uuid5(_NS, native_key)


def _as_dict(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    raw = cast(dict[object, object], value)
    return {str(k): v for k, v in raw.items()}


def _as_str(value: object, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _as_list(value: object) -> list[object]:
    if not isinstance(value, list):
        return []
    return cast(list[object], value)


class AcpSessionNormalizer:
    """One normalizer instance per adapter/runtime."""

    def __init__(self) -> None:
        self._native_session_id: str | None = None
        self._active_turn_id: UUID | None = None
        self._resync_mode = False
        self._stream_offset = 0
        # Offsets count this process's update stream. A resumed session runs
        # in a new process whose ``session/load`` replay need not match the old
        # stream's length, so its offsets get their own epoch rather than
        # colliding with (and being dropped as) the old process's seen offsets.
        self._offset_epoch = uuid4().hex[:12]
        self._message_id: UUID | None = None
        self._message_native_key: str | None = None
        self._message_text = ""
        self._message_seq = 0
        self._reasoning_id: UUID | None = None
        self._reasoning_text = ""
        self._plan_id: UUID | None = None
        self._tools: dict[str, UUID] = {}
        self._tool_names: dict[str, str] = {}
        # Each tool call's raw input, unredacted, keyed by tool call id: the
        # permission request's own copy may be missing or partial.
        self._tool_inputs: dict[str, dict[str, Any]] = {}
        # The tool call each open permission request asks about, and the tool
        # calls an answer rejected: a rejected call may still be reported
        # ``completed``.
        self._asked_tool_calls: dict[UUID, str] = {}
        self._rejected_tool_calls: set[str] = set()
        # Each tool call's output so far, unredacted, and the redactor its
        # streamed deltas pass through: a secret split across two updates is
        # held back until it can be redacted whole.
        self._tool_outputs: dict[str, str] = {}
        self._tool_redactors: dict[str, StreamingTextRedactor] = {}
        self._tool_seqs: dict[str, int] = {}
        self._seen_native_ids: set[str] = set()
        self._seen_offsets: set[str] = set()
        self._redaction_patterns: tuple[str, ...] = ()
        self._usage = TurnUsage()

    def set_redaction_patterns(self, patterns: Sequence[str]) -> None:
        self._redaction_patterns = tuple(sorted((p for p in patterns if p), key=len, reverse=True))

    def set_session(self, native_session_id: str, *, resync: bool = False) -> None:
        self._native_session_id = native_session_id
        self._resync_mode = resync

    def begin_turn(self, turn_id: UUID) -> None:
        self._active_turn_id = turn_id
        self._resync_mode = False
        self._close_open_streams_state_only()
        self._plan_id = None
        self._usage.reset()

    def on_question(
        self,
        questions: tuple[CanonicalQuestion, ...],
        *,
        interaction_id: UUID,
    ) -> list[HarnessEvent]:
        turn_id = self._require_turn()
        return [
            InteractionRequestedPayload(
                turn_id=turn_id,
                interaction_id=interaction_id,
                kind=InteractionKind.STRUCTURED_QUESTION,
                request=StructuredQuestionPayload(questions=questions),
            )
        ]

    def end_turn_context(self) -> None:
        self._active_turn_id = None
        self._close_open_streams_state_only()

    def _close_open_streams_state_only(self) -> None:
        self._message_id = None
        self._message_native_key = None
        self._message_text = ""
        self._message_seq = 0
        self._reasoning_id = None
        self._reasoning_text = ""

    def note_seen_native(self, native_id: str) -> bool:
        """Return True if this native id was already seen (duplicate)."""
        if native_id in self._seen_native_ids:
            return True
        self._seen_native_ids.add(native_id)
        return False

    def note_seen_offset(self, offset: str) -> bool:
        if offset in self._seen_offsets:
            return True
        self._seen_offsets.add(offset)
        return False

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(self._seen_native_ids), frozenset(self._seen_offsets)

    def import_seen(
        self,
        native_ids: Iterable[str] = (),
        stream_offsets: Iterable[str] = (),
    ) -> None:
        self._seen_native_ids.update(native_ids)
        self._seen_offsets.update(stream_offsets)

    def on_session_update(
        self,
        params: dict[str, Any],
    ) -> list[HarnessEvent]:
        self._validate_session(params, "session/update")
        update = _as_dict(params.get("update"))
        if update is None:
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "session/update missing update object")
        kind_obj = update.get("sessionUpdate")
        if not isinstance(kind_obj, str):
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "session/update missing sessionUpdate")
        kind = kind_obj

        self._stream_offset += 1
        offset_key = f"{self._native_session_id}:{self._offset_epoch}:{self._stream_offset}"
        if self.note_seen_offset(offset_key):
            return []

        if self._resync_mode:
            # History replay on load: record ids/offsets only, no canonical events.
            self._record_resync(update)
            return []

        if kind in {
            "session_info_update",
            "available_commands_update",
            "current_mode_update",
            "config_option_update",
            "user_message_chunk",
        }:
            return []

        if self._active_turn_id is None:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                "session/update without an active turn",
                details={"kind": kind},
            )

        if kind == "agent_message_chunk":
            return self._message_chunk(update)
        if kind == "agent_thought_chunk":
            return self._thought_chunk(update)
        if kind == "tool_call":
            return self._tool_call(update)
        if kind == "tool_call_update":
            return self._tool_call_update(update)
        if kind == "plan":
            return self._plan(update)
        if kind == "usage_update":
            return self._usage_update(update)
        raise DomainError(
            ErrorCode.UNSUPPORTED_NATIVE_EVENT,
            f"unsupported sessionUpdate: {kind}",
            details={"kind": kind},
        )

    def _validate_session(self, params: dict[str, Any], method: str) -> None:
        session_id = params.get("sessionId")
        if self._native_session_id and session_id not in (None, self._native_session_id):
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                f"{method} for mismatched session",
                details={"expected": self._native_session_id, "got": session_id},
            )

    def _record_resync(self, update: dict[str, Any]) -> None:
        native = update.get("toolCallId") or update.get("messageId")
        if isinstance(native, str):
            self.note_seen_native(native)

    def _require_turn(self) -> UUID:
        if self._active_turn_id is None:
            raise DomainError(ErrorCode.NO_ACTIVE_TURN, "no active turn")
        return self._active_turn_id

    def _extract_text(self, update: dict[str, Any]) -> str:
        content = update.get("content")
        if isinstance(content, str):
            return content
        content_dict = _as_dict(content)
        if content_dict is not None:
            text_val = content_dict.get("text")
            if isinstance(text_val, str):
                return text_val
            inner = content_dict.get("content")
            if isinstance(inner, list):
                parts: list[str] = []
                for block_obj in _as_list(cast(object, inner)):
                    block = _as_dict(block_obj)
                    if block is not None and block.get("type") == "text":
                        text = block.get("text")
                        if isinstance(text, str):
                            parts.append(text)
                return "".join(parts)
            thought = content_dict.get("thought")
            if isinstance(thought, str):
                return thought
        text = update.get("text")
        if isinstance(text, str):
            return text
        return ""

    def _message_chunk(self, update: dict[str, Any]) -> list[HarnessEvent]:
        turn_id = self._require_turn()
        text = self._extract_text(update)
        native_key = update.get("messageId")
        events: list[HarnessEvent] = []
        if isinstance(native_key, str):
            if self._message_native_key is not None and native_key != self._message_native_key:
                events.extend(self._complete_message())
            if self._message_id is None:
                self._message_id = _stable_uuid(f"msg:{self._native_session_id}:{native_key}")
                self._message_native_key = native_key
                self.note_seen_native(native_key)
                events.append(
                    AssistantMessageStartedPayload(turn_id=turn_id, message_id=self._message_id)
                )
        elif self._message_id is None:
            # Epoch-scoped like the dedup key: a resumed process restarts its
            # offsets, and reusing the old process's id would move an earlier
            # turn's assistant message onto this turn.
            offset_id = (
                f"msg-offset:{self._native_session_id}:{self._offset_epoch}:{self._stream_offset}"
            )
            self._message_id = _stable_uuid(offset_id)
            events.append(
                AssistantMessageStartedPayload(turn_id=turn_id, message_id=self._message_id)
            )

        assert self._message_id is not None
        self._message_seq += 1
        self._message_text += text
        if text:
            events.append(
                AssistantMessageDeltaPayload(
                    turn_id=turn_id,
                    message_id=self._message_id,
                    sequence=self._message_seq,
                    text=text,
                )
            )
        return events

    def _complete_message(self) -> list[HarnessEvent]:
        if self._message_id is None or self._active_turn_id is None:
            self._close_open_streams_state_only()
            return []
        event = AssistantMessageCompletedPayload(
            turn_id=self._active_turn_id,
            message_id=self._message_id,
            text=self._message_text,
        )
        self._message_id = None
        self._message_native_key = None
        self._message_text = ""
        self._message_seq = 0
        return [event]

    def _thought_chunk(self, update: dict[str, Any]) -> list[HarnessEvent]:
        turn_id = self._require_turn()
        text = self._extract_text(update)
        events: list[HarnessEvent] = []
        if self._reasoning_id is None:
            self._reasoning_id = uuid4()
            events.append(ReasoningStartedPayload(turn_id=turn_id, reasoning_id=self._reasoning_id))
        self._reasoning_text += text
        if text:
            events.append(
                ReasoningDeltaPayload(
                    turn_id=turn_id,
                    reasoning_id=self._reasoning_id,
                    text=text,
                )
            )
        return events

    def _complete_reasoning(self) -> list[HarnessEvent]:
        if self._reasoning_id is None or self._active_turn_id is None:
            self._reasoning_id = None
            self._reasoning_text = ""
            return []
        event = ReasoningCompletedPayload(
            turn_id=self._active_turn_id,
            reasoning_id=self._reasoning_id,
            text=self._reasoning_text,
        )
        self._reasoning_id = None
        self._reasoning_text = ""
        return [event]

    def _tool_call(self, update: dict[str, Any]) -> list[HarnessEvent]:
        turn_id = self._require_turn()
        tool_call_id = update.get("toolCallId")
        if not isinstance(tool_call_id, str):
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "tool_call missing toolCallId")
        if self.note_seen_native(tool_call_id) and tool_call_id in self._tools:
            return []
        tool_id = _stable_uuid(f"tool:{self._native_session_id}:{tool_call_id}")
        self._tools[tool_call_id] = tool_id
        # agy names its tool (``run_command``, ``write_file``) next to an ACP
        # title that is a summary (the command line, "File notes.txt").
        name = str(update.get("name") or update.get("title") or update.get("kind") or "tool")
        self._tool_names[tool_call_id] = name
        raw_input = update.get("rawInput") or update.get("arguments")
        arguments: dict[str, Any] | None = _as_dict(raw_input) if raw_input is not None else {}
        if arguments:
            self._tool_inputs[tool_call_id] = arguments
        if arguments is None:
            arguments = {"value": raw_input}
        arguments = self._redact(arguments)
        events: list[HarnessEvent] = [
            ToolRequestedPayload(
                turn_id=turn_id,
                tool_id=tool_id,
                tool_name=name,
                arguments=arguments,
            )
        ]
        status = update.get("status")
        if status in ("in_progress", "running", "pending"):
            events.append(ToolStartedPayload(turn_id=turn_id, tool_id=tool_id, tool_name=name))
        return events

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            for pattern in self._redaction_patterns:
                value = value.replace(pattern, "[REDACTED]")
            return value
        if isinstance(value, dict):
            mapping = cast(dict[object, object], value)
            return {str(self._redact(key)): self._redact(item) for key, item in mapping.items()}
        if isinstance(value, list):
            return [self._redact(item) for item in cast(list[object], value)]
        return value

    def _tool_call_update(self, update: dict[str, Any]) -> list[HarnessEvent]:
        turn_id = self._require_turn()
        tool_call_id = update.get("toolCallId")
        if not isinstance(tool_call_id, str):
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "tool_call_update missing toolCallId")
        tool_id = self._tools.get(tool_call_id)
        if tool_id is None:
            tool_id = _stable_uuid(f"tool:{self._native_session_id}:{tool_call_id}")
            self._tools[tool_call_id] = tool_id
        name = self._tool_names.get(
            tool_call_id, str(update.get("name") or update.get("title") or "tool")
        )
        raw_input = _as_dict(update.get("rawInput"))
        if raw_input:
            self._tool_inputs[tool_call_id] = raw_input
        events: list[HarnessEvent] = []
        status = update.get("status")
        content = _tool_content_text(update.get("content"))
        if content:
            # An ACP tool_call_update's content replaces the call's content, so
            # each one carries the whole output so far; only what extends the
            # output already reported is a delta.
            prev = self._tool_outputs.get(tool_call_id, "")
            self._tool_outputs[tool_call_id] = content
            self._emit_tool_delta(
                events, turn_id, tool_id, tool_call_id, content[_overlap(prev, content) :]
            )
        terminal = status in ("completed", "success", "failed", "error")
        if terminal:
            self._emit_tool_delta(events, turn_id, tool_id, tool_call_id, None)
        full = self._redact(self._tool_outputs.get(tool_call_id, "")) if terminal else ""
        if status in ("completed", "success"):
            tail = limit_tool_output_tail(full)
            raw_output = _as_dict(update.get("rawOutput")) or {}
            # A rejected call never ran, like a declined Codex command.
            rejected = (
                tool_call_id in self._rejected_tool_calls or raw_output.get("rejected") is True
            )
            events.append(
                ToolCompletedPayload(
                    turn_id=turn_id,
                    tool_id=tool_id,
                    tool_name=name,
                    outcome=ToolOutcome.FAILURE if rejected else ToolOutcome.SUCCESS,
                    output_tail=tail,
                )
            )
        elif status in ("failed", "error"):
            events.append(
                ToolFailedPayload(
                    turn_id=turn_id,
                    tool_id=tool_id,
                    tool_name=name,
                    message=self._failure_message(update, full),
                )
            )
        elif status in ("in_progress", "running"):
            events.append(ToolStartedPayload(turn_id=turn_id, tool_id=tool_id, tool_name=name))
        return events

    def _emit_tool_delta(
        self,
        events: list[HarnessEvent],
        turn_id: UUID,
        tool_id: UUID,
        tool_call_id: str,
        delta: str | None,
    ) -> None:
        """Stream ``delta`` through the call's redactor; ``None`` flushes it."""
        redactor = self._tool_redactors.get(tool_call_id)
        if redactor is None:
            if delta is None:
                return
            redactor = StreamingTextRedactor(self._redaction_patterns)
            self._tool_redactors[tool_call_id] = redactor
        if delta is None:
            text = redactor.flush()
            del self._tool_redactors[tool_call_id]
        else:
            text = redactor.feed(delta)
        if not text:
            return
        seq = self._tool_seqs.get(tool_call_id, 0) + 1
        self._tool_seqs[tool_call_id] = seq
        events.append(
            ToolOutputDeltaPayload(turn_id=turn_id, tool_id=tool_id, sequence=seq, text=text)
        )

    def _failure_message(self, update: dict[str, Any], output: str) -> str:
        """A failed call's error, else the tail of its (redacted) output."""
        error = update.get("error") or (_as_dict(update.get("rawOutput")) or {}).get("error")
        if isinstance(error, dict):
            error_map = cast(dict[str, Any], error)
            error = error_map.get("message") or json.dumps(error_map, sort_keys=True)
        message = str(error) if error else output
        return limit_tool_output_tail(self._redact(message)) or "tool failed"

    def _plan(self, update: dict[str, Any]) -> list[HarnessEvent]:
        turn_id = self._require_turn()
        raw_entries = _as_list(update.get("entries") or update.get("items") or [])
        items: list[PlanItem] = []
        for index, entry_obj in enumerate(raw_entries):
            entry = _as_dict(entry_obj)
            if entry is None:
                continue
            status_val = entry.get("status")
            detail_val = entry.get("detail")
            items.append(
                PlanItem(
                    id=_as_str(entry.get("id"), str(index)),
                    title=_as_str(entry.get("title") or entry.get("content")),
                    status=_as_str(status_val) if status_val is not None else None,
                    detail=_as_str(detail_val) if detail_val is not None else None,
                )
            )
        if self._plan_id is None:
            self._plan_id = uuid4()
            return [
                PlanCreatedPayload(
                    turn_id=turn_id,
                    plan_id=self._plan_id,
                    items=tuple(items),
                )
            ]
        return [
            PlanUpdatedPayload(
                turn_id=turn_id,
                plan_id=self._plan_id,
                items=tuple(items),
            )
        ]

    def _usage_update(self, update: dict[str, Any]) -> list[HarnessEvent]:
        """Report an ACP usage update as the turn's figures so far.

        The protocol reports the turn's current usage, not what one request
        spent, so each update supersedes the one before it and the turn keeps
        reporting. An update trailing a subclass's terminal figures is ignored.
        """
        turn_id = self._require_turn()
        return list(
            self._usage.replace(
                turn_id,
                final=False,
                input_tokens=_optional_int(_first(update, "inputTokens", "input_tokens")),
                output_tokens=_optional_int(_first(update, "outputTokens", "output_tokens")),
                total_tokens=_optional_int(_first(update, "totalTokens", "total_tokens")),
                cached_input_tokens=_optional_int(
                    _first(update, "cachedReadTokens", "cachedInputTokens", "cached_input_tokens")
                ),
            )
        )

    def on_permission_request(
        self,
        params: dict[str, Any],
        *,
        interaction_id: UUID,
    ) -> list[HarnessEvent]:
        turn_id = self._require_turn()
        tool_name: str | None = None
        tool_call = _as_dict(params.get("toolCall"))
        if tool_call is not None:
            tool_name = _as_str(
                tool_call.get("name") or tool_call.get("title") or tool_call.get("kind"), "tool"
            )
            tool_call_id = tool_call.get("toolCallId")
            if isinstance(tool_call_id, str):
                self._asked_tool_calls[interaction_id] = tool_call_id
        summary_raw = (
            params.get("description")
            or params.get("summary")
            or (tool_call.get("title") if tool_call is not None else None)
            or ""
        )
        options_obj = params.get("options")
        options: list[dict[str, Any]] = []
        if isinstance(options_obj, list):
            for item in cast(list[object], options_obj):
                mapped = _as_dict(item)
                if mapped:
                    options.append(mapped)
        available = self._available_decisions(options)
        action = self._normalize_approval_action(params, tool_call)
        command_args: tuple[str, ...] | None = None
        path: str | None = None
        operation = None
        if action is not None:
            from tth_types.harness import (
                CommandApprovalAction,
                FileApprovalAction,
            )

            if isinstance(action, CommandApprovalAction):
                command_args = action.argv
            elif isinstance(action, FileApprovalAction):
                path = action.path
                operation = action.operation
        request = ApprovalRequestPayload(
            tool_name=tool_name,
            command_args=command_args,
            path=path,
            operation=operation,
            summary=_as_str(summary_raw) or None,
            action=action,
            available_decisions=available,
        )
        return [
            InteractionRequestedPayload(
                turn_id=turn_id,
                interaction_id=interaction_id,
                kind=InteractionKind.APPROVAL,
                request=request,
            )
        ]

    def on_approval_answered(self, interaction_id: UUID, decision: ApprovalDecision | None) -> None:
        """Note how a permission request was answered; ``None`` if it never was."""
        tool_call_id = self._asked_tool_calls.pop(interaction_id, None)
        if tool_call_id is not None and decision is ApprovalDecision.DENY:
            self._rejected_tool_calls.add(tool_call_id)

    def _available_decisions(
        self, options: Sequence[dict[str, Any]]
    ) -> tuple[ApprovalDecision, ...]:
        found: list[ApprovalDecision] = []
        for decision in ApprovalDecision:
            mapped = self.map_approval_decision(decision, options)
            outcome = mapped.get("outcome")
            outcome_map = _as_dict(outcome)
            if outcome_map is not None and outcome_map.get("outcome") == "selected":
                found.append(decision)
        found.append(ApprovalDecision.CANCEL)
        return tuple(found)

    def reported_input(self, params: dict[str, Any]) -> dict[str, Any] | None:
        """The input the permission request's tool call reported before it, if any."""
        tool_call = _as_dict(params.get("toolCall"))
        tool_call_id = tool_call.get("toolCallId") if tool_call is not None else None
        return self._tool_inputs.get(tool_call_id) if isinstance(tool_call_id, str) else None

    def _normalize_approval_action(
        self,
        params: dict[str, Any],
        tool_call: dict[str, Any] | None,
    ) -> Any:
        """Extract typed action only from structured fields — never parse summaries."""
        from tth_types.enums import FileOperation
        from tth_types.harness import (
            CommandApprovalAction,
            FileApprovalAction,
            NetworkApprovalAction,
        )

        if params.get("networkAccess") is True or params.get("network") is True:
            return NetworkApprovalAction()

        if tool_call is not None:
            raw_input = tool_call.get("rawInput")
            input_map = _as_dict(raw_input) if raw_input is not None else None
            tool_call_id = tool_call.get("toolCallId")
            reported = (
                self._tool_inputs.get(tool_call_id) if isinstance(tool_call_id, str) else None
            )
            if reported:
                # The input the tool call itself reported, still structured,
                # under the request's own copy, which may be missing or partial.
                input_map = {**reported, **(input_map or {})}
            tool_name = tool_call.get("name")
            if tool_name in _NETWORK_TOOLS:
                return NetworkApprovalAction()
            if input_map is not None:
                if input_map.get("network") is True:
                    return NetworkApprovalAction()
                # agy's run_command input: one shell command line.
                command_line = input_map.get("CommandLine")
                if isinstance(command_line, str) and command_line:
                    return CommandApprovalAction(argv=(command_line,))
                file_operation = _FILE_TOOL_OPERATIONS.get(str(tool_name))
                file_path = input_map.get("Path")
                if file_operation is not None and isinstance(file_path, str) and file_path:
                    return FileApprovalAction(
                        path=file_path, operation=FileOperation(file_operation)
                    )
                cmd = input_map.get("command")
                if isinstance(cmd, str) and cmd:
                    return CommandApprovalAction(argv=(cmd,))
                if isinstance(cmd, list):
                    raw_cmd = cast(list[object], cmd)
                    if raw_cmd and all(isinstance(item, str) for item in raw_cmd):
                        return CommandApprovalAction(argv=tuple(cast(list[str], raw_cmd)))
                path = input_map.get("path")
                op_raw = input_map.get("operation")
                if isinstance(path, str) and isinstance(op_raw, str):
                    try:
                        op = FileOperation(op_raw.lower())
                    except ValueError:
                        op = None
                    if op is not None:
                        return FileApprovalAction(path=path, operation=op)

        return None

    def on_prompt_terminal(
        self,
        stop_reason: str,
        *,
        error_message: str | None = None,
        usage: object = None,
    ) -> list[HarnessEvent]:
        turn_id = self._require_turn()
        events: list[HarnessEvent] = []
        usage_map = _as_dict(usage)
        if usage_map is not None:
            events.extend(self._usage_update(usage_map))
        events.extend(self._complete_reasoning())
        events.extend(self._complete_message())
        has_assistant = any(isinstance(e, AssistantMessageCompletedPayload) for e in events)
        if stop_reason in {"end_turn", "max_tokens", "max_turn_requests"}:
            events.append(
                TurnCompletedPayload(
                    turn_id=turn_id,
                    terminal_reason=stop_reason,
                    has_assistant_message=has_assistant or bool(self._message_text),
                )
            )
        elif stop_reason == "cancelled":
            events.append(TurnInterruptedPayload(turn_id=turn_id, reason=stop_reason))
        elif stop_reason == "refusal":
            events.append(
                TurnFailedPayload(
                    turn_id=turn_id,
                    error_code="refusal",
                    message=error_message or "model refused",
                )
            )
        else:
            events.append(
                TurnFailedPayload(
                    turn_id=turn_id,
                    error_code="prompt_error",
                    message=error_message or stop_reason,
                )
            )
        self.end_turn_context()
        return events

    def on_prompt_outcome_unknown(self, message: str) -> list[HarnessEvent]:
        turn_id = self._require_turn()
        events: list[HarnessEvent] = []
        events.extend(self._complete_reasoning())
        events.extend(self._complete_message())
        events.append(
            TurnOutcomeUnknownPayload(
                turn_id=turn_id,
                delivery_phase="delivered",
                message=message,
            )
        )
        self.end_turn_context()
        return events

    def map_approval_decision(
        self,
        decision: ApprovalDecision | None,
        options: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        """Map canonical approval decision to ACP permission outcome."""
        # Only one-time options: an "always" option reaches the provider's own
        # settings (see acp/grants.py). ``allow_session`` is answered once and
        # the adapter holds the grant for the rest of the session.
        by_decision: dict[ApprovalDecision, set[str]] = {
            ApprovalDecision.ALLOW_ONCE: {"allow_once", "allow-once"},
            ApprovalDecision.ALLOW_SESSION: {"allow_once", "allow-once"},
            ApprovalDecision.DENY: {"reject_once", "reject-once", "deny_once", "deny-once"},
        }
        kinds: set[str] = by_decision.get(decision, set()) if decision is not None else set()
        for option in options:
            option_id = option.get("optionId") or option.get("option_id")
            kind = option.get("kind")
            if isinstance(option_id, str) and (
                (isinstance(kind, str) and kind.lower() in kinds) or option_id.lower() in kinds
            ):
                return {"outcome": {"outcome": "selected", "optionId": option_id}}
        return {"outcome": {"outcome": "cancelled"}}


# agy tools whose input is a URL or a web query: approving one grants network use.
_NETWORK_TOOLS: frozenset[str] = frozenset({"read_url_content", "search_web"})

# agy file tools whose operation is unambiguous from the tool alone. ``write_file``
# both creates and overwrites, so it carries no typed action and is resolved by hand.
_FILE_TOOL_OPERATIONS: dict[str, str] = {
    "view_file": "read",
    "edit_file": "modify",
    "delete_file": "delete",
}


def _overlap(reported: str, current: str) -> int:
    """How much of ``current`` repeats the end of what was ``reported``.

    The whole of ``reported`` when ``current`` extends it; otherwise the longest
    suffix of ``reported`` that ``current`` starts with, so output whose head
    was trimmed is not reported twice.
    """
    if current.startswith(reported):
        return len(reported)
    # Longest prefix of ``current`` that is a suffix of ``reported``: the
    # prefix function of current + separator + the end of reported.
    window = reported[-len(current) :]
    joined = current + "\0" + window
    border = [0] * len(joined)
    for index in range(1, len(joined)):
        k = border[index - 1]
        while k and joined[index] != joined[k]:
            k = border[k - 1]
        if joined[index] == joined[k]:
            k += 1
        border[index] = k
    return border[-1]


def _tool_content_text(content: object) -> str:
    """Text of a tool update's ``content``: a string, or ACP content blocks.

    agy reports command output as ``[{"type": "content", "content": {"type":
    "text", "text": ...}}]`` and file edits as ``{"type": "diff", ...}`` blocks,
    which carry no output text.
    """
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block_obj in _as_list(content):
        block = _as_dict(block_obj)
        if block is None:
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(cast(str, block["text"]))
            continue
        inner = _as_dict(block.get("content"))
        if block.get("type") == "content" and inner is not None:
            text = inner.get("text")
            if inner.get("type") == "text" and isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def _first(mapping: dict[str, Any], *keys: str) -> Any:
    """The value of the first of ``keys`` present (not None): a count of 0 is a count."""
    return next((mapping[key] for key in keys if mapping.get(key) is not None), None)


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
