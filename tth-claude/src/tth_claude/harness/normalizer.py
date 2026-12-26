"""Claude Agent SDK messages → canonical HarnessEvent normalization."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, cast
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
    CostUpdatedPayload,
    HarnessEvent,
    InteractionRequestedPayload,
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
from tth_types.usage import (
    SessionUsageBaseline,
    SessionUsageTotals,
    TurnUsage,
    UsageFields,
    input_with_cache_reads,
)

from tth_claude.harness.schemas import (
    ClaudeAssistantMessage,
    ClaudeBlockStart,
    ClaudeBlockStop,
    ClaudeMessageStart,
    ClaudeResultMessage,
    ClaudeStreamedBlock,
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
from tth_claude.shared.streamed_text import StreamedMessage, StreamedReasoning, StreamedText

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


def _stable_uuid(native_key: str) -> UUID:
    return uuid5(_NS, native_key)


@dataclass
class _Run:
    """Adjacent text or thinking blocks of one message, streamed into one part of their item.

    The run's blocks (``first`` to ``last`` by index) stream into one
    ``part``, so a secret that runs from one block into the next is redacted
    as in one text. The CLI sends a complete block for each of them, or (CLI
    2.1.316, with web search citations on) one block for the whole run, their
    texts joined; ``told`` is what the complete blocks said so far. The run
    ends with its complete blocks (``tell``), at the turn's end, or abandoned
    by a request that failed.
    """

    kind: ClaudeStreamedBlock
    item: StreamedMessage | StreamedReasoning
    part: StreamedText
    first: int
    last: int
    # Where the last block's text starts in what the run streamed.
    last_start: int = 0
    # Whether the last block still streams: a stopped block takes no more text.
    streaming: bool = True
    told: str = ""
    told_blocks: int = 0

    def has(self, index: int) -> bool:
        return self.first <= index <= self.last

    def takes(self, index: int, kind: ClaudeStreamedBlock) -> bool:
        """Whether a block starting at ``index`` continues this run."""
        return not self.part.completed and kind == self.kind and index == self.last + 1

    def tell(self, whole: str) -> bool:
        """Note a complete block of the run; whether it told the whole run.

        The run is told once there is a complete block for each of its
        blocks. Only the joined blocks need the text compared: what the
        complete blocks said tells the whole run when it reaches into the
        last block's text and goes on from everything the run streamed.
        """
        self.told += whole
        self.told_blocks += 1
        if self.told_blocks > self.last - self.first:
            return True
        return len(self.told) > self.last_start and self.told.startswith(self.part.raw)

    def add(self, index: int) -> None:
        """The block starting at ``index`` continues the run."""
        self.last = index
        self.last_start = len(self.part.raw)
        self.streaming = True


@dataclass
class _Stream:
    """The main thread's message the model is writing: its id, model and runs, in order."""

    message_id: str | None
    model: str
    runs: list[_Run] = field(default_factory=list[_Run])


class ClaudeNormalizer:
    def __init__(self) -> None:
        self._native_session_id: str | None = None
        self._active_turn_id: UUID | None = None
        self._resync_mode = False
        # The turn's open message and reasoning: a part of each for every
        # block, or run of blocks, in the order they started, completing as
        # one text. Each starts with the first text it publishes.
        self._message: StreamedMessage | None = None
        self._reasoning: StreamedReasoning | None = None
        self._has_assistant_message = False
        # None until a message starts streaming in the turn.
        self._stream: _Stream | None = None
        self._tools: dict[str, UUID] = {}
        self._tool_names: dict[str, str] = {}
        self._seen_native_ids: set[str] = set()
        self._seen_offsets: set[str] = set()
        self._redaction_patterns: tuple[str, ...] = ()
        self._usage = TurnUsage()
        # Usage of the turn's earlier queries, when a steer continued the turn.
        self._carried: UsageFields | None = None
        # Cumulative session baseline committed before the active turn began
        # (seeded on resume; updated when a turn ends). Claude Code's
        # ``modelUsage`` and ``total_cost_usd`` report session-cumulative
        # totals across turns and across ``--resume``, so each turn's delta is
        # computed against this baseline.
        self._session_usage = SessionUsageBaseline(currency="USD")
        # Error tag on the last root assistant message, if Claude CLI marked it as an error.
        self._last_assistant_error: str | None = None

    def set_redaction_patterns(self, patterns: Sequence[str]) -> None:
        self._redaction_patterns = tuple(sorted((p for p in patterns if p), key=len, reverse=True))

    def set_session(self, native_session_id: str, *, resync: bool = False) -> None:
        self._native_session_id = native_session_id
        self._resync_mode = resync

    def seed_session_usage(self, session_usage: SessionUsageTotals | None) -> None:
        """Seed the prior session cumulative totals when starting or resuming."""
        self._session_usage.seed(session_usage)

    def begin_turn(self, turn_id: UUID) -> None:
        self._active_turn_id = turn_id
        self._message = None
        self._reasoning = None
        self._has_assistant_message = False
        self._stream = None
        self._usage.reset()
        self._carried = None
        self._last_assistant_error = None

    @property
    def active_turn_id(self) -> UUID | None:
        """The turn being normalized; ``TurnLifecycle`` alone asks."""
        return self._active_turn_id

    def continue_after(self, msg: ClaudeResultMessage) -> list[HarnessEvent]:
        """Close a query's result without ending the turn: a steer runs as the next query.

        ``modelUsage`` is session-cumulative, so the turn's usage so far is its
        delta from the pre-turn session baseline. Without ``modelUsage``, the
        top-level ``usage`` reports only its own query and is summed across the
        turn's queries. ``total_cost_usd`` is also session-cumulative, so only
        the last result's delta is reported in ``finish_turn``.
        """
        assert self._active_turn_id is not None
        self._check_session(msg)
        events = self._close_open_streams()
        self._last_assistant_error = None
        cumulative = _model_usage(msg)
        if cumulative is not None:
            self._carried = self._session_usage.delta(cumulative)
        else:
            self._carried = _summed(self._carried, _top_level_usage(msg))
        if self._carried is not None:
            events.extend(self._usage.replace(self._active_turn_id, final=False, **self._carried))
        return events

    def is_error_result(self, msg: ClaudeResultMessage) -> bool:
        """Whether ``msg`` ends the active turn as a failure."""
        return msg.is_error or self._last_assistant_error is not None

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
        command = tool_input.get("command") if tool_name in _SHELL_TOOLS else None
        if isinstance(command, str) and command.strip():
            summary = f"{summary}: {command.strip()}"
            # A PowerShell line has no action for rules to match, but whoever
            # decides must see it.
            command_args = command_args or (command,)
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
        self._fold_active_turn_usage()
        self._carried = None
        self._active_turn_id = None
        self._last_assistant_error = None
        return events

    def _assistant(self, msg: ClaudeAssistantMessage) -> list[HarnessEvent]:
        if self._active_turn_id is None or self._resync_mode:
            return []
        if msg.parent_tool_use_id is None:
            self._last_assistant_error = msg.error
        events: list[HarnessEvent] = list(self._assistant_usage(msg))
        streamed = self._streamed_runs(msg)
        for block in msg.content:
            if isinstance(block, ClaudeTextBlock):
                events.extend(self._complete_block("text", block.text, streamed, msg))
            elif isinstance(block, ClaudeThinkingBlock):
                events.extend(self._complete_block("thinking", block.thinking, streamed, msg))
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
        if isinstance(event, ClaudeMessageStart):
            # A new request: blocks the last one left unfinished never complete.
            self._abandon_streamed()
            self._stream = _Stream(event.message_id, event.model)
            return []
        stream = self._stream
        if stream is None:
            return []
        if isinstance(event, ClaudeBlockStart) and not any(
            run.has(event.index) for run in stream.runs
        ):
            self._start_block(stream, event.index, event.block)
        run = next((run for run in stream.runs if run.has(event.index)), None)
        if run is None or run.part.completed or not run.streaming or event.index != run.last:
            return []
        if isinstance(event, ClaudeBlockStop):
            # What is held back waits for the complete block, or the turn's end.
            run.streaming = False
            return []
        if event.block != run.kind:
            return []
        return run.item.feed_part(run.part, event.text)

    def _start_block(self, stream: _Stream, index: int, kind: ClaudeStreamedBlock) -> None:
        """A block starts streaming: in the run it continues, or in a run of its own."""
        before = stream.runs[-1] if stream.runs else None
        if before is not None and before.takes(index, kind):
            before.add(index)
            return
        item = self._item(kind, stream.message_id, stream.model)
        stream.runs.append(_Run(kind, item, item.part(), index, index))

    def _streamed_runs(self, msg: ClaudeAssistantMessage) -> list[_Run]:
        """The runs of ``msg``'s blocks its stream events told and no complete block ended.

        No run for a subagent's message, which never streams and is published
        whole. No run, too, for a main-thread message other than the one
        streaming: it answers a request that failed mid-stream (the CLI asks
        again without streaming), and the blocks that request left
        unfinished never complete.
        """
        if msg.parent_tool_use_id is not None or self._stream is None:
            return []
        if msg.message_id != self._stream.message_id:
            self._abandon_streamed()
            return []
        return [run for run in self._stream.runs if not run.part.completed]

    def _complete_block(
        self,
        kind: ClaudeStreamedBlock,
        whole: str,
        streamed: list[_Run],
        msg: ClaudeAssistantMessage,
    ) -> list[HarnessEvent]:
        """Publish a complete block: whole, or only what its stream left out.

        A block that never streamed is a part of its own. A run completes once
        the complete blocks told all of it (``_Run.tell``, then
        ``StreamedText.complete``): what they say goes on from what streamed
        and only the rest is published, or it says something else and the
        item's completion carries it.
        """
        item = self._item(kind, msg.message_id, msg.model)
        events = item.start()
        run = next((run for run in streamed if run.kind == kind), None)
        if run is None:
            return events + item.complete_part(item.part(), whole)
        if not run.tell(whole):
            return events
        streamed.remove(run)
        return events + item.complete_part(run.part, run.told)

    def _abandon_streamed(self) -> None:
        """Leave the blocks a failed request never finished out of the completed text.

        The model answers again in another message. What the deltas already
        published cannot be taken back; the item's completion replaces it. An
        item that published nothing yet is dropped: the answer opens it anew.
        """
        for run in self._stream.runs if self._stream is not None else ():
            if not run.part.completed:
                run.part.abandon()
        if self._message is not None and not self._message.started:
            self._message = None
        if self._reasoning is not None and not self._reasoning.started:
            self._reasoning = None

    def _item(
        self, kind: ClaudeStreamedBlock, message_id: str | None, model: str
    ) -> StreamedMessage | StreamedReasoning:
        """The turn's open message or reasoning, opened if it is not; notes who writes it."""
        assert self._active_turn_id is not None
        if kind == "thinking":
            if self._reasoning is None:
                self._reasoning = StreamedReasoning(
                    self._active_turn_id, uuid4(), self._redaction_patterns, starts_with_text=True
                )
            return self._reasoning
        if self._message is None:
            self._message = StreamedMessage(
                self._active_turn_id,
                _stable_uuid(f"msg:{message_id or 'assistant'}"),
                self._redaction_patterns,
                starts_with_text=True,
            )
        self._message.model = model or self._message.model
        return self._message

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
        cumulative = _model_usage(msg)
        if cumulative is not None:
            usage: UsageFields | None = self._session_usage.commit_cumulative(cumulative)
            self._carried = None
        else:
            usage = _top_level_usage(msg)
            carried = self._carried
            self._carried = None
            if usage is not None:
                if carried is not None:
                    usage = _summed(carried, usage)
                self._session_usage.commit_turn(usage)
            else:
                self._fold_active_turn_usage()
        if usage is not None:
            # The result reports the turn's own figures; they supersede what
            # the assistant messages added up to rather than adding to it.
            events.extend(self._usage.replace(self._active_turn_id, **usage))
        delta_cost = self._session_usage.commit_cost(msg.total_cost_usd)
        if delta_cost is not None:
            events.append(
                CostUpdatedPayload(
                    turn_id=self._active_turn_id,
                    cost=format(delta_cost, "f"),
                    currency="USD",
                )
            )
        if interrupted:
            events.append(
                TurnInterruptedPayload(turn_id=self._active_turn_id, reason="interrupted")
            )
        elif self.is_error_result(msg):
            reason = _failure_reason(msg)
            events.append(
                TurnFailedPayload(
                    turn_id=self._active_turn_id,
                    # The result names the provider's HTTP status when the
                    # provider's answer ended the turn; a synthetic error
                    # assistant message may also name the error category.
                    error_code=provider_failure_code(
                        reason,
                        detail=self._last_assistant_error,
                        http_status=msg.api_error_status,
                    ),
                    message=self._redact(
                        reason or self._last_assistant_error or _unworded_failure(msg)
                    ),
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
        self._last_assistant_error = None
        return events

    def _check_session(self, msg: ClaudeResultMessage) -> None:
        if self._native_session_id and msg.session_id != self._native_session_id:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                "claude result session_id mismatch",
                details={"expected": self._native_session_id, "got": msg.session_id},
            )

    def _close_open_streams(self) -> list[HarnessEvent]:
        """Complete the open reasoning and message; unfinished blocks end as far as they streamed.

        A block whose complete message never came (an interrupt, a failed
        stream) publishes what its stream held back.
        """
        events: list[HarnessEvent] = []
        for item in (self._reasoning, self._message):
            if item is not None:
                events.extend(item.complete())
        if self._message is not None and self._message.started:
            self._has_assistant_message = True
        self._reasoning = None
        self._message = None
        self._stream = None
        return events

    def _fold_active_turn_usage(self) -> None:
        """Fold any running assistant-message usage into the session baseline."""
        self._session_usage.commit_turn(self._usage.fields())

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


# The tools that run a shell line; Claude Code has PowerShell on Windows.
_SHELL_TOOLS = frozenset({"Bash", "PowerShell"})


def _approval_action(
    tool_name: str, tool_input: dict[str, Any]
) -> CommandApprovalAction | FileApprovalAction | None:
    """The action approval rules match, taken from structured input fields only.

    Claude hands Bash a shell line, not an argv; it is kept whole as the one
    argv element rather than split. Other tools stay manual-only, PowerShell
    included: a rule saved for a Bash line says nothing about the same text there.
    """
    if tool_name == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str) and command.strip():
            return CommandApprovalAction.from_shell_line(command)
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
    if type(value) is int and value >= 0:
        return value
    return None


def _message_usage(usage: dict[str, Any]) -> UsageFields:
    """The canonical fields an Anthropic usage block carries.

    Used for both an assistant message's own usage and the terminal result's
    top-level fallback; the two blocks have the same shape.
    """
    cached = _first_int(
        usage.get("cache_read_input_tokens"),
        usage.get("cached_input_tokens"),
    )
    return {
        "input_tokens": input_with_cache_reads(usage.get("input_tokens"), cached),
        "output_tokens": _as_int(usage.get("output_tokens")),
        "total_tokens": _as_int(usage.get("total_tokens")),
        "cached_input_tokens": cached,
    }


def _model_usage(msg: ClaudeResultMessage) -> UsageFields | None:
    """Session-cumulative usage aggregated across ``modelUsage``, in canonical fields.

    Returns ``None`` when ``modelUsage`` carries no recognized figure.
    """
    buckets: list[dict[str, Any]] = []
    for value in (msg.model_usage or {}).values():
        if isinstance(value, dict):
            buckets.append(
                {str(key): item for key, item in cast(dict[object, object], value).items()}
            )
    if not buckets:
        return None
    return _reported_usage(
        {
            # Per model, so one model's cache reads never stand in for
            # another model's unreported input.
            "input_tokens": _sum_values(
                [
                    input_with_cache_reads(
                        bucket.get("inputTokens"), bucket.get("cacheReadInputTokens")
                    )
                    for bucket in buckets
                ]
            ),
            "output_tokens": _sum_reported(buckets, "outputTokens"),
            "total_tokens": _sum_if_complete(buckets, "totalTokens"),
            "cached_input_tokens": _sum_reported(buckets, "cacheReadInputTokens"),
        }
    )


def _top_level_usage(msg: ClaudeResultMessage) -> UsageFields | None:
    """A result's top-level fallback usage block, in canonical fields."""
    if not msg.usage:
        return None
    return _reported_usage(_message_usage(msg.usage))


def _summed(left: UsageFields | None, right: UsageFields | None) -> UsageFields | None:
    """Two queries' usage added up; a field one of them lacks stays absent.

    Both sides are canonical already, their cache reads inside their input,
    so the fields are added as they are and nothing is normalized again.
    """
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
    return _sum_values([_as_int(bucket.get(key)) for bucket in buckets])


def _sum_values(values: list[int | None]) -> int | None:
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
