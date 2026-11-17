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
from tth_claude.shared.redaction import redact
from tth_claude.shared.streamed_text import StreamedText

_NS = UUID("c9e5a1b3-4d6f-508b-ac2e-3f4a5b6c7d8e")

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
class _Run:
    """Adjacent text or thinking blocks of one message, as their stream told them.

    The run's blocks stream into one ``text``, so a secret that runs from one
    block into the next is redacted as in one text, and the CLI may complete
    them as one block, their texts joined (CLI 2.1.316, with web search
    citations on), or one by one. ``raws`` is what each block streamed, by
    index; ``told`` what the complete blocks said of the run so far, of
    ``completed`` of its blocks. The run ends with the complete block of its
    last block, at the turn's end, or abandoned by a request that failed.
    """

    kind: _BlockKind
    text: StreamedText
    raws: dict[int, str] = field(default_factory=dict[int, str])
    stopped: set[int] = field(default_factory=set[int])
    completed: int = 0
    told: str = ""

    def takes(self, index: int, kind: _BlockKind) -> bool:
        """Whether a block starting at ``index`` continues this run."""
        return not self.text.completed and kind == self.kind and index - 1 in self.raws

    def told_by(self, whole: str) -> bool:
        """Note a complete block of the run; whether it was the run's last.

        The complete block stands for the next of the run's blocks, and for
        the ones after it whose streamed texts it goes on with.
        """
        raws = list(self.raws.values())[self.completed :]
        taken, joined = 1, raws[0]
        while taken < len(raws) and joined != whole and whole.startswith(joined + raws[taken]):
            joined += raws[taken]
            taken += 1
        self.completed += taken
        self.told += whole
        return self.completed == len(self.raws)


class ClaudeNormalizer:
    def __init__(self) -> None:
        self._native_session_id: str | None = None
        self._active_turn_id: UUID | None = None
        self._resync_mode = False
        self._message_id: UUID | None = None
        # The open message's and reasoning's texts, a block or run of blocks
        # apiece, in the order they started: they complete as one text.
        self._message_texts: list[StreamedText] = []
        self._message_model: str | None = None
        self._message_seq = 0
        self._has_assistant_message = False
        self._reasoning_id: UUID | None = None
        self._reasoning_texts: list[StreamedText] = []
        # The main thread's message the model is writing: its id, model and
        # runs of streamed blocks, in order. None until a message starts in
        # the turn.
        self._stream_message_id: str | None = None
        self._stream_model = ""
        self._stream_runs: list[_Run] | None = None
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
        self._message_texts = []
        self._message_model = None
        self._message_seq = 0
        self._has_assistant_message = False
        self._reasoning_id = None
        self._reasoning_texts = []
        self._stream_message_id = None
        self._stream_model = ""
        self._stream_runs = None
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
        streamed = self._streamed_runs(msg)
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
            self._stream_runs = []
            return []
        runs = self._stream_runs
        if runs is None:
            return []
        if (
            event.step == "block_start"
            and event.block is not None
            and not any(event.index in run.raws for run in runs)
        ):
            self._start_block(runs, event.index, event.block)
        run = next((run for run in runs if event.index in run.raws), None)
        if run is None or run.text.completed or event.index in run.stopped:
            return []
        if event.step == "block_stop":
            # What is held back waits for the complete block, or the turn's end.
            run.stopped.add(event.index)
            return []
        if event.block != run.kind:
            return []
        run.raws[event.index] += event.text
        return self._publish(run.kind, run.text.feed(event.text))

    def _start_block(self, runs: list[_Run], index: int, kind: _BlockKind) -> None:
        """A block starts streaming: in the run it continues, or in a run of its own."""
        before = runs[-1] if runs else None
        if before is not None and before.takes(index, kind):
            before.raws[index] = ""
            return
        text = StreamedText(self._redaction_patterns)
        runs.append(_Run(kind, text, {index: ""}))
        self._texts(kind).append(text)

    def _publish(self, kind: _BlockKind, text: str) -> list[HarnessEvent]:
        """A streamed block's next delta, opening its message or reasoning first."""
        if not text:
            return []
        if kind == "text":
            events = self._open_message(self._stream_message_id, self._stream_model)
        else:
            events = self._open_reasoning()
        events.append(self._delta(kind, text))
        return events

    def _streamed_runs(self, msg: ClaudeAssistantMessage) -> list[_Run]:
        """The runs of ``msg``'s blocks its stream events told and no complete block ended.

        None for a subagent's message, which never streams and is published
        whole. A main-thread
        message other than the one streaming answers a request that failed
        mid-stream (the CLI asks again without streaming): the blocks that
        request left unfinished never complete.
        """
        if msg.parent_tool_use_id is not None or self._stream_runs is None:
            return []
        if msg.message_id != self._stream_message_id:
            self._abandon_streamed()
            return []
        return [run for run in self._stream_runs if not run.text.completed]

    def _complete_block(
        self, kind: _BlockKind, whole: str, streamed: list[_Run]
    ) -> list[HarnessEvent]:
        """Publish a complete block: whole, or only what its stream left out.

        A run of blocks completes once the complete blocks told all of them
        (``StreamedText.complete``): what they say goes on from what streamed
        and only the rest is published, or it says something else and the
        item's completion carries it.
        """
        run = next((run for run in streamed if run.kind == kind), None)
        if run is None:
            text = StreamedText(self._redaction_patterns)
            self._texts(kind).append(text)
            return self._published(kind, text.complete(whole))
        if not run.told_by(whole):
            return []
        streamed.remove(run)
        return self._published(kind, run.text.complete(run.told))

    def _abandon_streamed(self) -> None:
        """Leave the blocks a failed request never finished out of the completed text.

        The model answers again in another message. What the deltas already
        published cannot be taken back; the item's completion replaces it.
        """
        for run in self._stream_runs or ():
            if not run.text.completed:
                run.text.abandon()

    def _flush_streamed(self) -> list[HarnessEvent]:
        """End the stream with its items, publishing what unfinished blocks still hold.

        A block whose complete message never came (an interrupt, a failed
        stream) ends as far as it streamed.
        """
        events: list[HarnessEvent] = []
        for run in self._stream_runs or ():
            if not run.text.completed:
                events.extend(self._publish(run.kind, run.text.complete()))
        self._stream_message_id = None
        self._stream_model = ""
        self._stream_runs = None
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

    def _texts(self, kind: _BlockKind) -> list[StreamedText]:
        return self._message_texts if kind == "text" else self._reasoning_texts

    def _published(self, kind: _BlockKind, text: str) -> list[HarnessEvent]:
        """The open item's next delta, if ``text`` says anything."""
        return [self._delta(kind, text)] if text else []

    def _delta(self, kind: _BlockKind, text: str) -> HarnessEvent:
        """Word ``text`` as the next delta of the open item of ``kind``."""
        assert self._active_turn_id is not None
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
                    text="".join(text.text for text in self._reasoning_texts),
                )
            )
            self._reasoning_id = None
            self._reasoning_texts = []
        if self._message_id is not None:
            events.append(
                AssistantMessageCompletedPayload(
                    turn_id=self._active_turn_id,
                    message_id=self._message_id,
                    text="".join(text.text for text in self._message_texts),
                    model=self._message_model,
                )
            )
            self._message_id = None
            self._message_texts = []
            self._message_model = None
        return events

    def _redact(self, text: str) -> str:
        return redact(text, self._redaction_patterns)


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
