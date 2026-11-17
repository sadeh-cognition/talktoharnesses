"""Codex native notifications → canonical HarnessEvent normalization."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid5

from tth_types.enums import (
    ErrorCode,
    ToolOutcome,
)
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    HarnessEvent,
    InteractionRequestedPayload,
    ProviderWarningPayload,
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
from tth_types.turn_failures import PROVIDER_OVERLOADED, provider_failure_code
from tth_types.usage import TurnUsage

from tth_codex.harness.schemas import (
    CodexAgentMessageDelta,
    CodexError,
    CodexItemCompleted,
    CodexItemStarted,
    CodexNotification,
    CodexReasoningDelta,
    CodexServerRequestParams,
    CodexTokenUsageUpdated,
    CodexTurnCompleted,
    parse_codex_notification,
)
from tth_codex.shared.redaction import StreamingTextRedactor

_NS = UUID("b8d4f0a2-3c5e-4f7a-9b1d-2e3f4a5b6c7d")
# What a redacted secret reads as in everything this adapter publishes.
_REDACTED = "***"

_ITEM_TOOL_NAMES = {"command": "commandExecution", "file": "fileChange"}
# What Codex names an overloaded provider in a failed turn's ``codexErrorInfo``.
_SERVER_OVERLOADED = "serverOverloaded"


def _difference(totals: dict[str, Any], baseline: dict[str, Any]) -> dict[str, int | None]:
    """``totals`` less ``baseline``, dropping any category either one omits."""
    difference: dict[str, int | None] = {}
    for name, total in totals.items():
        start = baseline.get(name)
        if type(total) is int and type(start) is int and total >= start:
            difference[name] = total - start
        else:
            difference[name] = None
    return difference


def _failed_turn_code(note: CodexTurnCompleted, reason: str) -> str:
    """The failed turn's code: what Codex names the failure, else its words.

    Codex names an overloaded provider itself and forwards the provider's
    HTTP status where the failure carries one, so the wording is read only
    when neither settles it.
    """
    if note.error_info == _SERVER_OVERLOADED:
        return PROVIDER_OVERLOADED
    return provider_failure_code(reason, http_status=note.error_http_status)


def _stable_uuid(native_key: str) -> UUID:
    return uuid5(_NS, native_key)


class CodexNormalizer:
    """One normalizer instance per Codex adapter/runtime."""

    def __init__(self) -> None:
        self._native_session_id: str | None = None
        self._active_turn_id: UUID | None = None
        self._resync_mode = False
        self._message_id: UUID | None = None
        self._message_text = ""
        self._message_redactor = StreamingTextRedactor()
        # Counts the message deltas Codex sent this turn; a published delta
        # carries its count as its sequence.
        self._message_seq = 0
        self._reasoning_id: UUID | None = None
        self._reasoning_text = ""
        self._reasoning_redactor = StreamingTextRedactor()
        self._tools: dict[str, UUID] = {}
        self._tool_names: dict[str, str] = {}
        self._seen_native_ids: set[str] = set()
        self._seen_offsets: set[str] = set()
        self._redaction_patterns: tuple[str, ...] = ()
        self._has_assistant_message = False
        self._usage = TurnUsage()
        self._usage_baseline: dict[str, int | None] | None = None

    def set_redaction_patterns(self, patterns: Sequence[str]) -> None:
        self._redaction_patterns = tuple(sorted((p for p in patterns if p), key=len, reverse=True))

    def set_session(self, native_session_id: str, *, resync: bool = False) -> None:
        self._native_session_id = native_session_id
        self._resync_mode = resync

    def begin_turn(self, turn_id: UUID) -> None:
        self._active_turn_id = turn_id
        self._message_id = None
        self._message_text = ""
        self._message_seq = 0
        self._reasoning_id = None
        self._reasoning_text = ""
        self._has_assistant_message = False
        self._usage.reset()
        self._usage_baseline = None

    def import_seen(
        self,
        native_ids: frozenset[str],
        stream_offsets: frozenset[str],
    ) -> None:
        self._seen_native_ids.update(native_ids)
        self._seen_offsets.update(stream_offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(self._seen_native_ids), frozenset(self._seen_offsets)

    def on_notification(self, raw: dict[str, Any] | CodexNotification) -> list[HarnessEvent]:
        note = raw if not isinstance(raw, dict) else parse_codex_notification(raw)
        if self._native_session_id is None:
            raise DomainError(ErrorCode.INVALID_STATE, "codex normalizer has no session")
        thread_id = getattr(note, "thread_id", None)
        if isinstance(thread_id, str) and thread_id != self._native_session_id:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                "codex notification thread_id mismatch",
                details={"expected": self._native_session_id, "got": thread_id},
            )
        if isinstance(note, CodexAgentMessageDelta):
            return self._message_delta(note)
        if isinstance(note, CodexReasoningDelta):
            return self._reasoning_delta(note)
        if isinstance(note, CodexItemStarted):
            return self._item_started(note)
        if isinstance(note, CodexItemCompleted):
            return self._item_completed(note)
        if isinstance(note, CodexTokenUsageUpdated):
            return self._token_usage_updated(note)
        if isinstance(note, CodexError):
            return self._error(note)
        if isinstance(note, CodexTurnCompleted):
            return self._turn_completed(note)
        return []

    def on_server_request(
        self,
        params: CodexServerRequestParams,
        *,
        interaction_id: UUID,
    ) -> InteractionRequestedPayload:
        if self._active_turn_id is None:
            raise DomainError(ErrorCode.INVALID_STATE, "server request without active turn")
        return InteractionRequestedPayload(
            turn_id=self._active_turn_id,
            interaction_id=interaction_id,
            kind=params.interaction_kind,
            request=params.to_request(),
        )

    def fail_active_turn(self, *, error_code: str, message: str) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        events = self._close_open_streams()
        events.append(
            TurnFailedPayload(
                turn_id=self._active_turn_id,
                error_code=error_code,
                message=self._redact(message),
            )
        )
        self._active_turn_id = None
        return events

    def _message_delta(self, note: CodexAgentMessageDelta) -> list[HarnessEvent]:
        if self._active_turn_id is None or self._resync_mode:
            return []
        message_key = f"msg:{note.item_id}"
        sequence = self._message_seq + 1
        offset_key = f"{message_key}:{sequence}"
        if offset_key in self._seen_offsets:
            self._message_seq = sequence
            return []
        events: list[HarnessEvent] = []
        if self._message_id is None:
            self._message_id = _stable_uuid(message_key)
            self._message_redactor = self._redactor()
            self._has_assistant_message = True
            events.append(
                AssistantMessageStartedPayload(
                    turn_id=self._active_turn_id,
                    message_id=self._message_id,
                )
            )
        self._message_seq = sequence
        self._seen_offsets.add(offset_key)
        events.extend(self._message_text_delta(self._message_redactor.feed(note.delta), sequence))
        return events

    def _message_text_delta(self, text: str, sequence: int) -> list[HarnessEvent]:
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

    def _reasoning_delta(self, note: CodexReasoningDelta) -> list[HarnessEvent]:
        if self._active_turn_id is None or self._resync_mode:
            return []
        events: list[HarnessEvent] = []
        if self._reasoning_id is None:
            self._reasoning_id = _stable_uuid(f"reason:{note.item_id}")
            self._reasoning_redactor = self._redactor()
            events.append(
                ReasoningStartedPayload(
                    turn_id=self._active_turn_id,
                    reasoning_id=self._reasoning_id,
                )
            )
        events.extend(self._reasoning_text_delta(self._reasoning_redactor.feed(note.delta)))
        return events

    def _reasoning_text_delta(self, text: str) -> list[HarnessEvent]:
        """The open reasoning's next delta; none while the redactor holds the text back."""
        assert self._active_turn_id is not None and self._reasoning_id is not None
        if not text:
            return []
        self._reasoning_text += text
        return [
            ReasoningDeltaPayload(
                turn_id=self._active_turn_id,
                reasoning_id=self._reasoning_id,
                text=text,
            )
        ]

    def _item_started(self, note: CodexItemStarted) -> list[HarnessEvent]:
        if self._active_turn_id is None or self._resync_mode:
            return []
        if note.item_type not in {"command", "tool", "file"}:
            return []
        tool_id = _stable_uuid(f"tool:{note.item_id}")
        self._tools[note.item_id] = tool_id
        # Items without a tool of their own are named as their approvals are,
        # never after the command line: consumers group and count by name.
        name = note.title or _ITEM_TOOL_NAMES.get(note.item_type, note.item_type)
        self._tool_names[note.item_id] = name
        command = self._redact(note.command) if note.command else ""
        return [
            ToolRequestedPayload(
                turn_id=self._active_turn_id,
                tool_id=tool_id,
                tool_name=name,
                arguments={"command": command} if command else {},
            ),
            ToolStartedPayload(
                turn_id=self._active_turn_id,
                tool_id=tool_id,
                tool_name=name,
            ),
        ]

    def _item_completed(self, note: CodexItemCompleted) -> list[HarnessEvent]:
        if self._active_turn_id is None or self._resync_mode:
            return []
        tool_id = self._tools.get(note.item_id)
        if tool_id is None:
            return []
        name = self._tool_names.get(note.item_id, note.item_type)
        outcome = ToolOutcome.SUCCESS
        # A declined command or patch never ran: the approval was refused.
        if note.status and note.status.lower() in {"failed", "error", "declined"}:
            outcome = ToolOutcome.FAILURE
        return [
            ToolCompletedPayload(
                turn_id=self._active_turn_id,
                tool_id=tool_id,
                tool_name=name,
                outcome=outcome,
            )
        ]

    def _error(self, note: CodexError) -> list[HarnessEvent]:
        """Surface a native error as a warning; ``turn/completed`` settles the outcome.

        Error notifications also describe retries Codex performs itself, so
        none of them ends the active turn.
        """
        if self._active_turn_id is None or self._resync_mode:
            return []
        return [
            ProviderWarningPayload(
                message=self._redact(note.message),
                code="provider_retry" if note.will_retry else "provider_error",
            )
        ]

    def _token_usage_updated(self, note: CodexTokenUsageUpdated) -> list[HarnessEvent]:
        """Report the turn's totals so far from the thread's running totals.

        Codex counts per thread, not per turn: ``thread_total`` is what the
        thread has spent since it opened and ``usage`` what its last request
        spent. The turn's own total is the thread's growth since the turn
        began, so the reading taken before the turn's first request is the
        baseline every later reading is measured against. Reading a difference
        rather than summing the per-request figures keeps a dropped or replayed
        notification from moving the total.
        """
        if self._active_turn_id is None or self._resync_mode:
            return []
        if note.thread_total is None:
            # A host that reports only the last request's figures leaves the
            # turn's total to be added up from them.
            return list(self._usage.add(self._active_turn_id, **note.usage.model_dump()))
        totals = note.thread_total.model_dump()
        if self._usage_baseline is None:
            # The turn's first reading already includes its first request, so
            # the baseline is that reading less what the request spent.
            self._usage_baseline = _difference(totals, note.usage.model_dump())
        turn_totals = _difference(totals, self._usage_baseline)
        # The thread's totals are already cumulative, so each reading is the
        # turn's total so far and supersedes the reading before it; the turn
        # keeps reporting until it ends.
        return list(self._usage.replace(self._active_turn_id, final=False, **turn_totals))

    def _turn_completed(self, note: CodexTurnCompleted) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        events: list[HarnessEvent] = []
        events.extend(self._close_open_streams())
        status = note.status.lower()
        if status in {"interrupted", "cancelled"}:
            events.append(
                TurnInterruptedPayload(
                    turn_id=self._active_turn_id,
                    reason=status,
                )
            )
        elif status in {"failed", "error"}:
            reason = note.error_message or "codex turn failed"
            events.append(
                TurnFailedPayload(
                    turn_id=self._active_turn_id,
                    error_code=_failed_turn_code(note, reason),
                    message=self._redact(reason),
                )
            )
        else:
            events.append(
                TurnCompletedPayload(
                    turn_id=self._active_turn_id,
                    terminal_reason=status,
                    has_assistant_message=self._has_assistant_message or bool(note.final_response),
                )
            )
        self._active_turn_id = None
        return events

    def _close_open_streams(self) -> list[HarnessEvent]:
        assert self._active_turn_id is not None
        events: list[HarnessEvent] = []
        if self._reasoning_id is not None:
            # What the redactor held back in case a secret went on is published first.
            events.extend(self._reasoning_text_delta(self._reasoning_redactor.flush()))
            events.append(
                ReasoningCompletedPayload(
                    turn_id=self._active_turn_id,
                    reasoning_id=self._reasoning_id,
                    text=self._reasoning_text,
                )
            )
            self._reasoning_id = None
            self._reasoning_text = ""
        if self._message_id is not None:
            events.extend(
                self._message_text_delta(self._message_redactor.flush(), self._message_seq + 1)
            )
            events.append(
                AssistantMessageCompletedPayload(
                    turn_id=self._active_turn_id,
                    message_id=self._message_id,
                    text=self._message_text,
                )
            )
            self._message_id = None
            self._message_text = ""
        return events

    def _redactor(self) -> StreamingTextRedactor:
        """Redacts a stream chunk by chunk, a secret split across chunks included."""
        return StreamingTextRedactor(self._redaction_patterns, replacement=_REDACTED)

    def _redact(self, text: str) -> str:
        out = text
        for pattern in self._redaction_patterns:
            if pattern:
                out = out.replace(pattern, _REDACTED)
        return out
