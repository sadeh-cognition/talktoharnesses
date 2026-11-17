"""Claude Agent SDK messages → canonical HarnessEvent normalization."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from math import isfinite
from pathlib import PurePosixPath
from typing import Any, Literal, cast
from uuid import UUID, uuid4, uuid5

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
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    ToolCompletedPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
)
from tth_types.harness import (
    ApprovalRequestPayload,
    CanonicalQuestion,
    CanonicalToolResult,
    CommandApprovalAction,
    FileApprovalAction,
    StructuredQuestionPayload,
)
from tth_types.turn_failures import provider_failure_code
from tth_types.usage import TurnUsage, UsageFields

from tth_claude.harness.schemas import (
    ClaudeAssistantMessage,
    ClaudeResultMessage,
    ClaudeStreamEvent,
    ClaudeSystemMessage,
    ClaudeTextBlock,
    ClaudeThinkingBlock,
    ClaudeToolResultBlock,
    ClaudeToolUseBlock,
    ClaudeUserMessage,
    parse_claude_message,
)
from tth_claude.shared.redaction import StreamingTextRedactor

_NS = UUID("c9e5a1b3-4d6f-508b-ac2e-3f4a5b6c7d8e")
# What a redacted secret reads as in everything this adapter publishes.
_REDACTED = "***"

# Claude's file-writing tools: the input field naming the target and the
# operation requested. Write's is decided per call (see ``_write_operation``).
_FILE_TOOL_TARGETS: dict[str, tuple[str, FileOperation]] = {
    "Write": ("file_path", FileOperation.CREATE),
    "Edit": ("file_path", FileOperation.MODIFY),
    "MultiEdit": ("file_path", FileOperation.MODIFY),
    "NotebookEdit": ("notebook_path", FileOperation.MODIFY),
}


# What a turn carries besides its result, which only ``finish_turn`` takes.
TurnMessage = ClaudeSystemMessage | ClaudeAssistantMessage | ClaudeUserMessage | ClaudeStreamEvent
_BlockKind = Literal["text", "thinking"]


def _stable_uuid(native_key: str) -> UUID:
    return uuid5(_NS, native_key)


@dataclass
class _StreamedBlock:
    """A text or thinking block as far as its stream events told it.

    ``raw`` is what its deltas carried, to compare with the complete block the
    ``assistant`` message delivers afterwards. ``parts`` are the places of
    its published deltas in the turn's message or reasoning text. ``settled``
    blocks take no more deltas: completed, flushed at the turn's end, or left
    unfinished by a request that failed.
    """

    index: int
    kind: _BlockKind
    redactor: StreamingTextRedactor
    raw: str = ""
    parts: list[int] = field(default_factory=list[int])
    stopped: bool = False
    settled: bool = False


class ClaudeNormalizer:
    def __init__(self) -> None:
        self._native_session_id: str | None = None
        self._active_turn_id: UUID | None = None
        self._resync_mode = False
        self._message_id: UUID | None = None
        # The open message's and reasoning's text: each delta published, in order.
        self._message_parts: list[str] = []
        self._message_model: str | None = None
        self._message_seq = 0
        self._has_assistant_message = False
        self._reasoning_id: UUID | None = None
        self._reasoning_parts: list[str] = []
        # The main thread's message the model is writing: its id, model and
        # streamed blocks by index. None until a message starts in the turn.
        self._stream_message_id: str | None = None
        self._stream_model = ""
        self._stream_blocks: dict[int, _StreamedBlock] | None = None
        self._tools: dict[str, UUID] = {}
        self._tool_names: dict[str, str] = {}
        self._seen_native_ids: set[str] = set()
        self._seen_offsets: set[str] = set()
        self._redaction_patterns: tuple[str, ...] = ()
        self._usage = TurnUsage()
        # Usage of the turn's earlier queries, when a steer continued the turn.
        self._carried: UsageFields | None = None

    def set_redaction_patterns(self, patterns: Sequence[str]) -> None:
        self._redaction_patterns = tuple(sorted((p for p in patterns if p), key=len, reverse=True))

    def set_session(self, native_session_id: str, *, resync: bool = False) -> None:
        self._native_session_id = native_session_id
        self._resync_mode = resync

    def begin_turn(self, turn_id: UUID) -> None:
        self._active_turn_id = turn_id
        self._message_id = None
        self._message_parts = []
        self._message_model = None
        self._message_seq = 0
        self._has_assistant_message = False
        self._reasoning_id = None
        self._reasoning_parts = []
        self._stream_message_id = None
        self._stream_model = ""
        self._stream_blocks = None
        self._usage.reset()
        self._carried = None

    @property
    def active_turn_id(self) -> UUID | None:
        """The turn being normalized; ``TurnLifecycle`` alone asks."""
        return self._active_turn_id

    def continue_after(self, msg: ClaudeResultMessage) -> list[HarnessEvent]:
        """Close a query's result without ending the turn: a steer runs as the next query.

        Each result reports its own query's usage, so the turn's usage is the
        sum of its queries'. The cost is the session's running total, so only
        the last result's is reported.
        """
        assert self._active_turn_id is not None
        self._check_session(msg)
        events = self._close_open_streams()
        self._carried = _summed(self._carried, _normalized_usage(msg))
        if self._carried is not None:
            events.extend(self._usage.replace(self._active_turn_id, final=False, **self._carried))
        return events

    def close_streams(self) -> list[HarnessEvent]:
        """Complete the turn's open message and reasoning, as a native turn's end does.

        For a result the adapter holds: the turn's next native turn, or its
        end, follows, and completes nothing twice.
        """
        if self._active_turn_id is None:
            return []
        return self._close_open_streams()

    def import_seen(
        self,
        native_ids: frozenset[str],
        stream_offsets: frozenset[str],
    ) -> None:
        self._seen_native_ids.update(native_ids)
        self._seen_offsets.update(stream_offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(self._seen_native_ids), frozenset(self._seen_offsets)

    def on_message(self, raw: dict[str, Any] | TurnMessage) -> list[HarnessEvent]:
        """Normalize a message within a turn; a result ends it through ``finish_turn``."""
        msg = raw if not isinstance(raw, dict) else parse_claude_message(raw)
        if isinstance(msg, ClaudeSystemMessage):
            return []
        if isinstance(msg, ClaudeStreamEvent):
            return self._stream_event(msg)
        if isinstance(msg, ClaudeAssistantMessage):
            return self._assistant(msg)
        if isinstance(msg, ClaudeUserMessage):
            if self._active_turn_id is None or self._resync_mode or isinstance(msg.content, str):
                return []
            return [
                event
                for block in msg.content
                if isinstance(block, ClaudeToolResultBlock)
                for event in self._tool_result(block)
            ]
        # Only the lifecycle knows whether the user interrupted the turn.
        raise DomainError(ErrorCode.INVALID_STATE, "results end turns through finish_turn")

    def on_permission_request(
        self,
        *,
        tool_name: str,
        tool_input: dict[str, Any],
        interaction_id: UUID,
        tool_use_id: str | None = None,
    ) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            raise DomainError(ErrorCode.INVALID_STATE, "permission without active turn")
        del tool_use_id
        path = tool_input.get("file_path")
        operation = None
        if tool_name == "Read":
            operation = FileOperation.READ
        elif tool_name in {"Glob", "Grep"}:
            path = tool_input.get("path", ".")
            operation = FileOperation.READ
            # A glob that escapes its search root cannot be scoped by path alone.
            if tool_name == "Glob":
                pattern = tool_input.get("pattern")
                if (
                    not isinstance(pattern, str)
                    or PurePosixPath(pattern).is_absolute()
                    or ".." in PurePosixPath(pattern).parts
                ):
                    operation = None
        action = _approval_action(tool_name, tool_input)
        command_args: tuple[str, ...] | None = None
        if isinstance(action, CommandApprovalAction):
            command_args = action.argv
        elif isinstance(action, FileApprovalAction):
            path = action.path
            operation = action.operation
        # The command is the line after PreToolUse rewrites such as rtk.
        summary = f"Claude tool permission: {tool_name}"
        command = tool_input.get("command") if tool_name == "Bash" else None
        if isinstance(command, str) and command.strip():
            summary = f"{summary}: {command.strip()}"
        return [
            InteractionRequestedPayload(
                turn_id=self._active_turn_id,
                interaction_id=interaction_id,
                kind=InteractionKind.APPROVAL,
                request=ApprovalRequestPayload(
                    tool_name=tool_name,
                    command_args=command_args,
                    path=path if isinstance(path, str) and path.strip() else None,
                    operation=operation,
                    summary=summary,
                    action=action,
                    available_decisions=(
                        ApprovalDecision.ALLOW_ONCE,
                        ApprovalDecision.ALLOW_SESSION,
                        ApprovalDecision.DENY,
                        ApprovalDecision.CANCEL,
                    ),
                ),
            )
        ]

    def on_question_request(
        self,
        *,
        questions: tuple[CanonicalQuestion, ...],
        interaction_id: UUID,
    ) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            raise DomainError(ErrorCode.INVALID_STATE, "question without active turn")
        return [
            InteractionRequestedPayload(
                turn_id=self._active_turn_id,
                interaction_id=interaction_id,
                kind=InteractionKind.STRUCTURED_QUESTION,
                request=StructuredQuestionPayload(questions=questions),
            )
        ]

    def fail_active_turn(
        self, *, error_code: str, message: str, interrupted: bool
    ) -> list[HarnessEvent]:
        """Close open streams and fail the active turn, or end it as ``interrupted``."""
        if self._active_turn_id is None:
            return []
        events = self._close_open_streams()
        if interrupted:
            events.append(
                TurnInterruptedPayload(turn_id=self._active_turn_id, reason="interrupted")
            )
        else:
            events.append(
                TurnFailedPayload(
                    turn_id=self._active_turn_id,
                    error_code=error_code,
                    message=self._redact(message),
                )
            )
        self._active_turn_id = None
        return events

    def _assistant(self, msg: ClaudeAssistantMessage) -> list[HarnessEvent]:
        if self._active_turn_id is None or self._resync_mode:
            return []
        events: list[HarnessEvent] = list(self._assistant_usage(msg))
        streamed = self._streamed_blocks(msg)
        for block in msg.content:
            if isinstance(block, ClaudeTextBlock):
                events.extend(self._open_message(msg.message_id, msg.model))
                events.extend(self._complete_block("text", block.text, streamed))
            elif isinstance(block, ClaudeThinkingBlock):
                events.extend(self._open_reasoning())
                events.extend(self._complete_block("thinking", block.thinking, streamed))
            elif isinstance(block, ClaudeToolUseBlock):
                events.extend(self._tool_use(block))
            else:
                events.extend(self._tool_result(block))
        return events

    def _assistant_usage(self, msg: ClaudeAssistantMessage) -> list[HarnessEvent]:
        """Report the turn's tokens so far from this request's usage.

        Claude reports what each request spent, so a long turn's cost is only
        visible while it runs if the requests are added up as they arrive. The
        terminal result carries the turn's authoritative total and replaces
        this running one. The Anthropic usage block carries no total, so the
        running reports omit that category rather than inventing it.
        """
        assert self._active_turn_id is not None
        if not msg.usage:
            return []
        return list(
            self._usage.add(
                self._active_turn_id,
                frame_id=msg.message_id,
                **_message_usage(msg.usage),
            )
        )

    def _stream_event(self, event: ClaudeStreamEvent) -> list[HarnessEvent]:
        """Publish a block's text as the model writes it.

        Only a block whose message and own start arrived in this turn
        streams. Anything else (a stream joined halfway) waits for its
        complete ``assistant`` message, which publishes it whole.
        """
        if self._active_turn_id is None or self._resync_mode:
            return []
        if event.step == "message_start":
            # A new request: blocks the last one left unfinished never complete.
            self._abandon_streamed()
            self._stream_message_id = event.message_id
            self._stream_model = event.model
            self._stream_blocks = {}
            return []
        blocks = self._stream_blocks
        if blocks is None:
            return []
        if event.step == "block_start" and event.block is not None and event.index not in blocks:
            before = blocks.get(event.index - 1)
            if before is not None and before.kind == event.block and not before.settled:
                # Adjacent blocks of a kind can complete as one (``_complete_block``):
                # a secret that runs from one into the next is redacted as in one text.
                redactor = before.redactor
            else:
                redactor = StreamingTextRedactor(self._redaction_patterns, replacement=_REDACTED)
            blocks[event.index] = _StreamedBlock(event.index, event.block, redactor)
        block = blocks.get(event.index)
        if block is None or block.settled or block.stopped:
            return []
        if event.step == "block_stop":
            # What the redactor still holds waits for the complete block, or the turn's end.
            block.stopped = True
            return []
        if event.block != block.kind:
            return []
        block.raw += event.text
        return self._publish(block, block.redactor.feed(event.text))

    def _publish(self, block: _StreamedBlock, text: str) -> list[HarnessEvent]:
        """A streamed block's next delta, opening its message or reasoning first."""
        if not text:
            return []
        if block.kind == "text":
            events = self._open_message(self._stream_message_id, self._stream_model)
        else:
            events = self._open_reasoning()
        events.append(self._delta(block.kind, text, block))
        return events

    def _streamed_blocks(self, msg: ClaudeAssistantMessage) -> list[_StreamedBlock]:
        """The blocks of ``msg`` its stream events already told, in order.

        None for a subagent's message, which never streams. A main-thread
        message other than the one streaming answers a request that failed
        mid-stream (the CLI asks again without streaming): the blocks that
        request left unfinished never complete.
        """
        if msg.parent_tool_use_id is not None or self._stream_blocks is None:
            return []
        if msg.message_id != self._stream_message_id:
            self._abandon_streamed()
            return []
        return [block for block in self._stream_blocks.values() if not block.settled]

    def _complete_block(
        self, kind: _BlockKind, text: str, streamed: list[_StreamedBlock]
    ) -> list[HarnessEvent]:
        """Publish a complete block: whole, or only what its stream left out.

        The complete text wins over a stream that told it differently. Deltas
        cannot take text back, so the streamed text's place in the item's
        text is given to the complete one and the item's completion carries it.
        """
        pending = [block for block in streamed if block.kind == kind]
        if not pending:
            redacted = self._redact(text)
            return [self._delta(kind, redacted)] if redacted else []
        # The CLI can send a run of adjacent text blocks as one block, their
        # texts joined (CLI 2.1.316, with web search citations on).
        run, raw = pending[:1], pending[0].raw
        for block in pending[1:]:
            adjacent = block.index == run[-1].index + 1
            if raw == text or not adjacent or not text.startswith(raw + block.raw):
                break
            run.append(block)
            raw += block.raw
        for block in run:
            streamed.remove(block)
            block.settled = True
        last = run[-1]
        if text.startswith(raw) and (text == raw or not last.stopped):
            # Nothing more as a rule; a stream that lost its tail gets it now.
            rest = last.redactor.feed(text[len(raw) :]) + last.redactor.flush()
            return [self._delta(kind, rest, last)] if rest else []
        redacted = self._redact(text)
        places = [part for block in run for part in block.parts]
        if not places:
            return [self._delta(kind, redacted, last)] if redacted else []
        self._replace(kind, places, redacted)
        return []

    def _abandon_streamed(self) -> None:
        """Leave the blocks a failed request never finished out of the completed text.

        The model answers again in another message. What the deltas already
        published cannot be taken back; the item's completion replaces it.
        """
        for block in (self._stream_blocks or {}).values():
            if not block.settled:
                block.settled = True
                self._replace(block.kind, block.parts, "")

    def _replace(self, kind: _BlockKind, places: list[int], text: str) -> None:
        """Put ``text`` where the first of the deltas at ``places`` stands in the item's text."""
        parts = self._parts(kind)
        for position, place in enumerate(places):
            parts[place] = "" if position else text

    def _flush_streamed(self) -> list[HarnessEvent]:
        """End the stream with its items, publishing what unfinished blocks still hold.

        A block whose complete message never came (an interrupt, a failed
        stream) ends as far as it streamed.
        """
        events: list[HarnessEvent] = []
        for block in (self._stream_blocks or {}).values():
            if not block.settled:
                block.settled = True
                events.extend(self._publish(block, block.redactor.flush()))
        self._stream_message_id = None
        self._stream_model = ""
        self._stream_blocks = None
        return events

    def _open_message(self, message_id: str | None, model: str) -> list[HarnessEvent]:
        """Start the turn's assistant message unless it is open; note who writes it."""
        assert self._active_turn_id is not None
        self._message_model = model or self._message_model
        if self._message_id is not None:
            return []
        self._message_id = _stable_uuid(f"msg:{message_id or 'assistant'}")
        self._has_assistant_message = True
        return [
            AssistantMessageStartedPayload(
                turn_id=self._active_turn_id,
                message_id=self._message_id,
            )
        ]

    def _open_reasoning(self) -> list[HarnessEvent]:
        assert self._active_turn_id is not None
        if self._reasoning_id is not None:
            return []
        self._reasoning_id = uuid4()
        return [
            ReasoningStartedPayload(
                turn_id=self._active_turn_id,
                reasoning_id=self._reasoning_id,
            )
        ]

    def _parts(self, kind: _BlockKind) -> list[str]:
        return self._message_parts if kind == "text" else self._reasoning_parts

    def _delta(
        self, kind: _BlockKind, text: str, block: _StreamedBlock | None = None
    ) -> HarnessEvent:
        """Add ``text`` to the open item of ``kind`` and word it as its next delta.

        The item's text keeps the order its deltas were published in, so that
        appending them gives the completed text; a streamed block remembers
        which of them are its own.
        """
        assert self._active_turn_id is not None
        parts = self._parts(kind)
        if block is not None:
            block.parts.append(len(parts))
        parts.append(text)
        if kind == "text":
            assert self._message_id is not None
            self._message_seq += 1
            return AssistantMessageDeltaPayload(
                turn_id=self._active_turn_id,
                message_id=self._message_id,
                sequence=self._message_seq,
                text=text,
            )
        assert self._reasoning_id is not None
        return ReasoningDeltaPayload(
            turn_id=self._active_turn_id,
            reasoning_id=self._reasoning_id,
            text=text,
        )

    def _tool_use(self, block: ClaudeToolUseBlock) -> list[HarnessEvent]:
        assert self._active_turn_id is not None
        tool_id = _stable_uuid(f"tool:{block.id}")
        self._tools[block.id] = tool_id
        self._tool_names[block.id] = block.name
        return [
            ToolRequestedPayload(
                turn_id=self._active_turn_id,
                tool_id=tool_id,
                tool_name=block.name,
                arguments=dict(block.input),
            ),
            ToolStartedPayload(
                turn_id=self._active_turn_id,
                tool_id=tool_id,
                tool_name=block.name,
            ),
        ]

    def _tool_result(self, block: ClaudeToolResultBlock) -> list[HarnessEvent]:
        assert self._active_turn_id is not None
        tool_id = self._tools.get(block.tool_use_id)
        if tool_id is None:
            return []
        name = self._tool_names.get(block.tool_use_id, "tool")
        outcome = ToolOutcome.FAILURE if block.is_error else ToolOutcome.SUCCESS
        output_tail = CanonicalToolResult(
            turn_id=self._active_turn_id,
            tool_name=name,
            outcome=outcome,
            output_tail=self._redact(block.text or ""),
        ).output_tail
        return [
            ToolCompletedPayload(
                turn_id=self._active_turn_id,
                tool_id=tool_id,
                tool_name=name,
                outcome=outcome,
                output_tail=output_tail,
            )
        ]

    def finish_turn(self, msg: ClaudeResultMessage, *, interrupted: bool) -> list[HarnessEvent]:
        """End the active turn on its result, as ``interrupted`` when the user stopped it."""
        if self._active_turn_id is None:
            raise DomainError(ErrorCode.INVALID_STATE, "result without active turn")
        self._check_session(msg)
        events = self._close_open_streams()
        usage = _normalized_usage(msg)
        if self._carried is not None:
            usage = _summed(self._carried, usage)
            self._carried = None
        if usage is not None:
            # The result reports the turn's own figures; they supersede what
            # the assistant messages added up to rather than adding to it.
            events.extend(self._usage.replace(self._active_turn_id, **usage))
        if (
            msg.total_cost_usd is not None
            and isfinite(msg.total_cost_usd)
            and msg.total_cost_usd >= 0
        ):
            events.append(
                CostUpdatedPayload(
                    turn_id=self._active_turn_id,
                    cost=str(msg.total_cost_usd),
                    currency="USD",
                )
            )
        if interrupted:
            events.append(
                TurnInterruptedPayload(turn_id=self._active_turn_id, reason="interrupted")
            )
        elif msg.is_error:
            reason = _failure_reason(msg)
            events.append(
                TurnFailedPayload(
                    turn_id=self._active_turn_id,
                    # The result names the provider's HTTP status when the
                    # provider's answer ended the turn.
                    error_code=provider_failure_code(reason, http_status=msg.api_error_status),
                    message=self._redact(reason or _unworded_failure(msg)),
                )
            )
        else:
            events.append(
                TurnCompletedPayload(
                    turn_id=self._active_turn_id,
                    terminal_reason=msg.stop_reason or msg.subtype,
                    has_assistant_message=self._has_assistant_message or bool(msg.result),
                )
            )
        self._active_turn_id = None
        return events

    def _check_session(self, msg: ClaudeResultMessage) -> None:
        if self._native_session_id and msg.session_id != self._native_session_id:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                "claude result session_id mismatch",
                details={"expected": self._native_session_id, "got": msg.session_id},
            )

    def _close_open_streams(self) -> list[HarnessEvent]:
        assert self._active_turn_id is not None
        events = self._flush_streamed()
        if self._reasoning_id is not None:
            events.append(
                ReasoningCompletedPayload(
                    turn_id=self._active_turn_id,
                    reasoning_id=self._reasoning_id,
                    text="".join(self._reasoning_parts),
                )
            )
            self._reasoning_id = None
            self._reasoning_parts = []
        if self._message_id is not None:
            events.append(
                AssistantMessageCompletedPayload(
                    turn_id=self._active_turn_id,
                    message_id=self._message_id,
                    text="".join(self._message_parts),
                    model=self._message_model,
                )
            )
            self._message_id = None
            self._message_parts = []
            self._message_model = None
        return events

    def _redact(self, text: str) -> str:
        out = text
        for pattern in self._redaction_patterns:
            if pattern:
                out = out.replace(pattern, _REDACTED)
        return out


def _failure_reason(msg: ClaudeResultMessage) -> str:
    """What a failed result words as its reason, or nothing.

    The CLI lists the prose of its own terminal errors (``error_max_turns``,
    ``error_during_execution``) in ``errors``. A request the provider turned
    away (a 404 for the model, say) ends in a ``success`` result that lists
    none and words the reason as its text. Blank entries name no reason.
    """
    errors = [error.strip() for error in msg.errors or [] if error.strip()]
    return "; ".join(errors) or (msg.result or "").strip()


def _unworded_failure(msg: ClaudeResultMessage) -> str:
    """The message of a failed result that words no reason: its subtype says why."""
    if msg.subtype and msg.subtype != "success":
        return f"claude turn failed: {msg.subtype}"
    return "claude turn failed"


def _approval_action(
    tool_name: str, tool_input: dict[str, Any]
) -> CommandApprovalAction | FileApprovalAction | None:
    """The action approval rules match, taken from structured input fields only.

    Claude hands Bash a shell line, not an argv; it is kept whole as the one
    argv element rather than split. Other tools stay manual-only.
    """
    if tool_name == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str) and command.strip():
            return CommandApprovalAction(argv=(command,))
        return None
    target = _FILE_TOOL_TARGETS.get(tool_name)
    if target is None:
        return None
    field, operation = target
    file_path = tool_input.get(field)
    if not isinstance(file_path, str) or not file_path.strip():
        return None
    if tool_name == "Write":
        operation = _write_operation(file_path)
    return FileApprovalAction(path=file_path, operation=operation)


def _write_operation(file_path: str) -> FileOperation:
    """CREATE only when nothing is at the target yet; otherwise Write replaces it.

    The split sees the workspace at the paths the proxy does, so the check is
    the proxy's view too. Anything already there, a symlink included (dangling
    or not), is a MODIFY: approval rules then match the fully resolved file it
    would write through, not a create rule on the unresolved name. A relative
    path cannot be checked here and stays CREATE; the proxy resolves it.
    """
    if os.path.isabs(file_path) and os.path.lexists(file_path):
        return FileOperation.MODIFY
    return FileOperation.CREATE


def _as_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _message_usage(usage: dict[str, Any]) -> UsageFields:
    """The canonical fields an Anthropic usage block carries.

    Used for both an assistant message's own usage and the terminal result's
    top-level fallback; the two blocks have the same shape.
    """
    return {
        "input_tokens": _as_int(usage.get("input_tokens")),
        "output_tokens": _as_int(usage.get("output_tokens")),
        "total_tokens": _as_int(usage.get("total_tokens")),
        "cached_input_tokens": _first_int(
            usage.get("cache_read_input_tokens"),
            usage.get("cached_input_tokens"),
        ),
    }


def _normalized_usage(msg: ClaudeResultMessage) -> UsageFields | None:
    buckets: list[dict[str, Any]] = []
    for value in (msg.model_usage or {}).values():
        if isinstance(value, dict):
            buckets.append(
                {str(key): item for key, item in cast(dict[object, object], value).items()}
            )
    if buckets:
        normalized = _reported_usage(
            {
                "input_tokens": _sum_reported(buckets, "inputTokens"),
                "output_tokens": _sum_reported(buckets, "outputTokens"),
                "total_tokens": _sum_if_complete(buckets, "totalTokens"),
                "cached_input_tokens": _sum_reported(buckets, "cacheReadInputTokens"),
            }
        )
        if normalized is not None:
            return normalized
    if not msg.usage:
        return None
    return _reported_usage(_message_usage(msg.usage))


def _summed(left: UsageFields | None, right: UsageFields | None) -> UsageFields | None:
    """Two queries' usage added up; a field one of them lacks stays absent."""
    if left is None or right is None:
        return left if right is None else right
    return _reported_usage(
        {
            "input_tokens": _added(left.get("input_tokens"), right.get("input_tokens")),
            "output_tokens": _added(left.get("output_tokens"), right.get("output_tokens")),
            "total_tokens": _added(left.get("total_tokens"), right.get("total_tokens")),
            "cached_input_tokens": _added(
                left.get("cached_input_tokens"), right.get("cached_input_tokens")
            ),
        }
    )


def _added(first: int | None, second: int | None) -> int | None:
    return None if first is None or second is None else first + second


def _reported_usage(usage: UsageFields) -> UsageFields | None:
    return usage if any(value is not None for value in usage.values()) else None


def _sum_reported(buckets: list[dict[str, Any]], key: str) -> int | None:
    values = [_as_int(bucket.get(key)) for bucket in buckets]
    reported = [value for value in values if value is not None]
    return sum(reported) if reported else None


def _sum_if_complete(buckets: list[dict[str, Any]], key: str) -> int | None:
    values = [_as_int(bucket.get(key)) for bucket in buckets]
    if any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def _first_int(*values: object) -> int | None:
    for value in values:
        parsed = _as_int(value)
        if parsed is not None:
            return parsed
    return None
