"""Prime Agent RPC events to canonical harness events."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast
from uuid import UUID, uuid5

from tth_types.enums import ErrorCode, ToolOutcome
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    HarnessEvent,
    ProviderWarningPayload,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    ToolCompletedPayload,
    ToolOutputDeltaPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
    TurnOutcomeUnknownPayload,
)
from tth_types.turn_failures import provider_failure_code
from tth_types.usage import TurnUsage

from tth_prime_agent.shared.redaction import StreamingTextRedactor

_NS = UUID("86eb9dd2-4c63-5c51-8ea4-e02f20cc742c")
# What a redacted secret reads as in everything this adapter publishes.
_REDACTED = "***"
_IGNORED_EVENTS = {
    "turn_start",
    "turn_end",
    "compaction_start",
    "compaction_end",
    "auto_retry_end",
}
_USAGE_KEYS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "totalTokens": "total_tokens",
    "cacheRead": "cached_input_tokens",
}


def _stable_uuid(value: str) -> UUID:
    return uuid5(_NS, value)


def _mapping(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in cast(dict[object, object], value).items()}


def _result_text(value: object) -> str:
    result = _mapping(value)
    content = result.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in cast(list[object], content):
        mapped = _mapping(item)
        if mapped.get("type") == "text" and isinstance(mapped.get("text"), str):
            parts.append(cast(str, mapped["text"]))
    return "".join(parts)


class PrimeAgentNormalizer:
    def __init__(self) -> None:
        self._active_turn_id: UUID | None = None
        self._message_id: UUID | None = None
        self._message_index = 0
        self._message_text = ""
        self._message_redactor = StreamingTextRedactor()
        self._message_sequence = 0
        self._reasoning_id: UUID | None = None
        self._reasoning_index = 0
        self._reasoning_text = ""
        self._reasoning_redactor = StreamingTextRedactor()
        self._tools: dict[str, tuple[UUID, str, str, int]] = {}
        self._has_assistant_message = False
        self._pending_terminal: TurnFailedPayload | TurnInterruptedPayload | None = None
        self._interrupt_requested = False
        self._awaiting_prompt_ack = False
        # Steers sent for the active turn that Prime Agent has not delivered yet.
        self._steers: list[str] = []
        self._steer_deferred = False
        self._usage = TurnUsage()
        self._redaction_patterns: tuple[str, ...] = ()

    @property
    def turn_active(self) -> bool:
        return self._active_turn_id is not None

    def prompt_accepted(self) -> None:
        """The CLI acknowledged this turn's prompt; terminals now belong to it.

        A busy CLI can still be finishing the previous turn's residual
        processing when the next turn begins (`prompt` is retried while the
        agent reports "already processing"); the residual ``agent_end`` must
        not terminate the new turn.
        """
        self._awaiting_prompt_ack = False

    def note_interrupt_requested(self) -> None:
        """Record that the adapter sent ``abort`` for the active turn.

        Prime Agent ends an aborted turn with plain ``turn_end``/``agent_end``
        frames and no aborted marker, so the terminal classification has to
        come from the adapter's own knowledge of the abort request.
        """
        if self._active_turn_id is not None:
            self._interrupt_requested = True

    def steer_sent(self, prompt: str) -> None:
        """Hold the active turn open until Prime Agent delivers the steer ``prompt``.

        A steer that arrives with no tool call left to deliver it after is
        queued: Prime Agent ends the run (``agent_end``) and starts another
        run for the steer, whose reply belongs to the steered turn.
        """
        if self._active_turn_id is not None:
            self._steers.append(prompt)

    def steer_rejected(self, prompt: str) -> list[HarnessEvent]:
        """Forget a steer Prime Agent refused; end the turn if only it held the turn open."""
        if prompt in self._steers:
            self._steers.remove(prompt)
        if self._steer_deferred and not self._steers:
            return self._finish_turn()
        return []

    def set_redaction_patterns(self, patterns: Sequence[str]) -> None:
        self._redaction_patterns = tuple(sorted((p for p in patterns if p), key=len, reverse=True))

    def begin_turn(self, turn_id: UUID) -> None:
        if self._active_turn_id is not None:
            raise DomainError(ErrorCode.INVALID_STATE, "prime agent turn already active")
        self._active_turn_id = turn_id
        self._message_id = None
        self._message_index = 0
        self._message_text = ""
        self._message_sequence = 0
        self._reasoning_id = None
        self._reasoning_index = 0
        self._reasoning_text = ""
        self._tools.clear()
        self._has_assistant_message = False
        self._pending_terminal = None
        self._interrupt_requested = False
        self._awaiting_prompt_ack = True
        self._steers.clear()
        self._steer_deferred = False
        self._usage.reset()

    def on_event(self, raw: dict[str, Any]) -> list[HarnessEvent]:
        event_type = raw.get("type")
        if not isinstance(event_type, str):
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "prime agent event missing type")
        if event_type in _IGNORED_EVENTS:
            return []
        if event_type == "message_update":
            return self._message_update(_mapping(raw.get("assistantMessageEvent")))
        if event_type == "message_start":
            self._user_message(_mapping(raw.get("message")))
            return []
        if event_type == "agent_start":
            if self._steer_deferred:
                # The run after a held agent_end delivers the first queued steer.
                self._steer_deferred = False
                if self._steers:
                    self._steers.pop(0)
            return []
        if event_type == "session_action_update":
            return self._session_actions(_mapping(raw.get("actions")))
        if event_type == "message_end":
            self._record_usage(_mapping(raw.get("message")))
            return self._close_streams()
        if event_type == "tool_execution_start":
            return self._tool_start(raw)
        if event_type == "tool_execution_update":
            return self._tool_update(raw)
        if event_type == "tool_execution_end":
            return self._tool_end(raw)
        if event_type == "agent_end":
            return self._agent_end()
        if event_type == "auto_retry_start":
            self._pending_terminal = None
            return []
        if event_type == "extension_error":
            message = self._redact(str(raw.get("error") or "Prime Agent extension error"))
            return [ProviderWarningPayload(message=message)]
        raise DomainError(
            ErrorCode.UNSUPPORTED_NATIVE_EVENT,
            f"unsupported prime agent event type: {event_type}",
        )

    def on_outcome_unknown(self, message: str) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        turn_id = self._active_turn_id
        events = self._close_streams()
        events.append(TurnOutcomeUnknownPayload(turn_id=turn_id, message=message))
        self._active_turn_id = None
        self._pending_terminal = None
        self._steers.clear()
        self._steer_deferred = False
        return events

    def _user_message(self, message: dict[str, Any]) -> None:
        """A steer delivered within the run no longer holds the turn open."""
        if message.get("role") != "user" or not self._steers:
            return
        text = _result_text({"content": message.get("content")})
        if text in self._steers:
            self._steers.remove(text)

    def _session_actions(self, actions: dict[str, Any]) -> list[HarnessEvent]:
        """End a held turn whose queued steers Prime Agent dropped instead of running."""
        if not self._steer_deferred:
            return []
        idle = not actions.get("steering") and not actions.get("queuedCount")
        if idle and actions.get("active") is None:
            self._steers.clear()
            return self._finish_turn()
        return []

    def _message_update(self, event: dict[str, Any]) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        kind = str(event.get("type") or "")
        if kind in {"start", "text_start", "thinking_start", "done"}:
            return []
        # A block's end publishes what the redactor held back of it.
        if kind == "text_end":
            return self._message_tail()
        if kind == "thinking_end":
            return self._reasoning_tail()
        if kind == "text_delta":
            delta = event.get("delta")
            return self._text_delta(delta if isinstance(delta, str) else "")
        if kind == "thinking_delta":
            delta = event.get("delta")
            return self._thinking_delta(delta if isinstance(delta, str) else "")
        if kind in {"toolcall_start", "toolcall_delta", "toolcall_end"}:
            return []
        if kind == "error":
            reason = str(event.get("reason") or "error").lower()
            turn_id = self._active_turn_id
            events = self._close_streams()
            if reason == "aborted":
                self._pending_terminal = TurnInterruptedPayload(turn_id=turn_id, reason=reason)
            else:
                message = self._redact(str(event.get("error") or "prime agent turn failed"))
                self._pending_terminal = TurnFailedPayload(
                    turn_id=turn_id,
                    error_code=provider_failure_code(message),
                    message=message,
                )
            return events
        raise DomainError(
            ErrorCode.UNSUPPORTED_NATIVE_EVENT,
            f"unsupported prime agent message update: {kind}",
        )

    def _text_delta(self, delta: str) -> list[HarnessEvent]:
        if self._active_turn_id is None or not delta:
            return []
        events: list[HarnessEvent] = []
        if self._message_id is None:
            self._message_index += 1
            self._message_id = _stable_uuid(f"message:{self._active_turn_id}:{self._message_index}")
            self._message_redactor = self._redactor()
            self._has_assistant_message = True
            events.append(
                AssistantMessageStartedPayload(
                    turn_id=self._active_turn_id,
                    message_id=self._message_id,
                )
            )
        events.extend(self._message_text_delta(self._message_redactor.feed(delta)))
        return events

    def _message_tail(self) -> list[HarnessEvent]:
        if self._message_id is None:
            return []
        return self._message_text_delta(self._message_redactor.flush())

    def _message_text_delta(self, text: str) -> list[HarnessEvent]:
        """The open message's next delta; none while the redactor holds the text back."""
        assert self._active_turn_id is not None and self._message_id is not None
        if not text:
            return []
        self._message_sequence += 1
        self._message_text += text
        return [
            AssistantMessageDeltaPayload(
                turn_id=self._active_turn_id,
                message_id=self._message_id,
                sequence=self._message_sequence,
                text=text,
            )
        ]

    def _thinking_delta(self, delta: str) -> list[HarnessEvent]:
        if self._active_turn_id is None or not delta:
            return []
        events: list[HarnessEvent] = []
        if self._reasoning_id is None:
            self._reasoning_index += 1
            self._reasoning_id = _stable_uuid(
                f"reasoning:{self._active_turn_id}:{self._reasoning_index}"
            )
            self._reasoning_redactor = self._redactor()
            events.append(
                ReasoningStartedPayload(
                    turn_id=self._active_turn_id,
                    reasoning_id=self._reasoning_id,
                )
            )
        events.extend(self._reasoning_text_delta(self._reasoning_redactor.feed(delta)))
        return events

    def _reasoning_tail(self) -> list[HarnessEvent]:
        if self._reasoning_id is None:
            return []
        return self._reasoning_text_delta(self._reasoning_redactor.flush())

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

    def _tool_start(self, raw: dict[str, Any]) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        native_id = str(raw.get("toolCallId") or "")
        name = str(raw.get("toolName") or "tool")
        if not native_id:
            raise DomainError(ErrorCode.PROTOCOL_ERROR, "prime agent tool event missing toolCallId")
        tool_id = _stable_uuid(f"tool:{native_id}")
        self._tools[native_id] = (tool_id, name, "", 0)
        return [
            ToolRequestedPayload(
                turn_id=self._active_turn_id,
                tool_id=tool_id,
                tool_name=name,
                arguments=self._redact_value(_mapping(raw.get("args"))),
            ),
            ToolStartedPayload(
                turn_id=self._active_turn_id,
                tool_id=tool_id,
                tool_name=name,
            ),
        ]

    def _tool_update(self, raw: dict[str, Any]) -> list[HarnessEvent]:
        return self._tool_output(
            str(raw.get("toolCallId") or ""),
            _result_text(raw.get("partialResult")),
        )

    def _tool_output(self, native_id: str, accumulated: str) -> list[HarnessEvent]:
        if self._active_turn_id is None or native_id not in self._tools:
            return []
        tool_id, name, previous, sequence = self._tools[native_id]
        delta = accumulated[len(previous) :] if accumulated.startswith(previous) else accumulated
        if not delta:
            return []
        sequence += 1
        redacted = self._redact(delta)
        self._tools[native_id] = (tool_id, name, accumulated, sequence)
        return [
            ToolOutputDeltaPayload(
                turn_id=self._active_turn_id,
                tool_id=tool_id,
                sequence=sequence,
                text=redacted,
            )
        ]

    def _tool_end(self, raw: dict[str, Any]) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        native_id = str(raw.get("toolCallId") or "")
        events = self._tool_output(native_id, _result_text(raw.get("result")))
        tool = self._tools.pop(native_id, None)
        if tool is None:
            return events
        tool_id, name, output, _sequence = tool
        outcome = ToolOutcome.FAILURE if raw.get("isError") is True else ToolOutcome.SUCCESS
        events.append(
            ToolCompletedPayload(
                turn_id=self._active_turn_id,
                tool_id=tool_id,
                tool_name=name,
                outcome=outcome,
                output_tail=self._redact(output),
            )
        )
        return events

    def _agent_end(self) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        if self._awaiting_prompt_ack:
            # Residual processing from the previous turn ended; drop its
            # terminal instead of attributing it to the not-yet-started turn.
            return self._close_streams()
        if self._steers and self._pending_terminal is None and not self._interrupt_requested:
            # Prime Agent runs the queued steer next; its reply belongs to this turn.
            self._steer_deferred = True
            return self._close_streams()
        return self._finish_turn()

    def _finish_turn(self) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        turn_id = self._active_turn_id
        events = self._close_streams()
        events.extend(self._usage.report(turn_id))
        if self._pending_terminal is not None:
            events.append(self._pending_terminal)
        elif self._interrupt_requested:
            events.append(TurnInterruptedPayload(turn_id=turn_id, reason="aborted"))
        else:
            events.append(
                TurnCompletedPayload(
                    turn_id=turn_id,
                    terminal_reason="end_turn",
                    has_assistant_message=self._has_assistant_message,
                )
            )
        self._active_turn_id = None
        self._pending_terminal = None
        self._interrupt_requested = False
        self._steers.clear()
        self._steer_deferred = False
        return events

    def _record_usage(self, message: dict[str, Any]) -> None:
        if message.get("role") != "assistant":
            return
        native_id = message.get("id")
        usage = _mapping(message.get("usage"))
        self._usage.add(
            self._active_turn_id,
            frame_id=native_id if isinstance(native_id, str) else None,
            **{
                canonical_key: usage.get(native_key)
                for native_key, canonical_key in _USAGE_KEYS.items()
            },
        )

    def _close_streams(self) -> list[HarnessEvent]:
        if self._active_turn_id is None:
            return []
        events: list[HarnessEvent] = []
        if self._reasoning_id is not None:
            events.extend(self._reasoning_tail())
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
            events.extend(self._message_tail())
            events.append(
                AssistantMessageCompletedPayload(
                    turn_id=self._active_turn_id,
                    message_id=self._message_id,
                    text=self._message_text,
                )
            )
            self._message_id = None
            self._message_text = ""
            self._message_sequence = 0
        return events

    def _redactor(self) -> StreamingTextRedactor:
        """Redacts a stream chunk by chunk, a secret split across chunks included."""
        return StreamingTextRedactor(self._redaction_patterns, replacement=_REDACTED)

    def _redact(self, text: str) -> str:
        result = text
        for pattern in self._redaction_patterns:
            result = result.replace(pattern, _REDACTED)
        return result

    def _redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, dict):
            mapping = cast(dict[object, object], value)
            return {
                str(self._redact_value(key)): self._redact_value(item)
                for key, item in mapping.items()
            }
        if isinstance(value, list):
            return [self._redact_value(item) for item in cast(list[object], value)]
        return value
