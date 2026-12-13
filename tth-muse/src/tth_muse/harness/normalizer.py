"""Normalize MSP item streams and turn-scoped token accounting."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from tth_types import events as ev
from tth_types.enums import ToolOutcome
from tth_types.turn_failures import provider_failure_code
from tth_types.usage import TurnUsage

from tth_muse.shared.redaction import redact
from tth_muse.shared.streamed_text import StreamedMessage, StreamedReasoning, StreamedText


def _dict(value: object) -> dict[str, Any]:
    """MSP serializes absent optionals as ``null``; treat those as empty."""
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _tool_name(item: dict[str, Any]) -> str:
    # Official transcripts carry the name under ``tool``; older drafts used
    # ``toolName``/``name``.
    for key in ("tool", "toolName", "name"):
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    return "tool"


_ITEM_METHODS = frozenset({"item/started", "item/updated", "item/completed"})
_ITEM_KINDS = frozenset({"agentMessage", "reasoning", "toolCall"})
_TERMINAL_ITEM_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _source_sequence(params: dict[str, Any]) -> int | None:
    """The durable record sequence a view event folded from, when present."""
    last = _dict(_dict(params.get("sourceRange")).get("last"))
    sequence = last.get("sequence")
    return sequence if type(sequence) is int else None


def is_provisional(method: str, params: dict[str, Any]) -> bool:
    """A paged view event that only reflects an unfinished run.

    ``view/page`` folds the session at read time and renders an in-flight
    turn as failed/incomplete: the running tool item comes back as
    ``item/completed`` with ``status: failed, reason: incomplete`` and the
    turn as ``turn/completed`` with ``terminal: failed, reason: incomplete``
    and no ``durationMs``. Neither is a durable fact; push delivery never
    carries them and a replay must not either.
    """
    if method == "turn/completed":
        return "durationMs" not in params or params.get("reason") == "incomplete"
    if method in _ITEM_METHODS:
        item = _dict(params.get("item"))
        return item.get("reason") == "incomplete" and str(item.get("status")) == "failed"
    return False


class _TurnPhase(StrEnum):
    ADMITTING = "admitting"
    QUEUED = "queued"
    RUNNING = "running"
    HOLDING_FOR_STEER = "holding_for_steer"


@dataclass(slots=True)
class _ToolOutput:
    stream: StreamedText
    sequence: int = 0


@dataclass(slots=True)
class _ActiveTurn:
    turn_id: UUID
    native_turn_id: str | None = None
    phase: _TurnPhase = _TurnPhase.ADMITTING
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Each streamed item by item id, redacted as it streams: a message or
    # reasoning, or a tool call's output and its deltas' last sequence.
    streams: dict[str, StreamedMessage | StreamedReasoning] = field(default_factory=dict)
    outputs: dict[str, _ToolOutput] = field(default_factory=dict)
    usage: TurnUsage = field(default_factory=TurnUsage)
    usage_sequence: int = -1
    has_message: bool = False
    # Steer command ids not yet delivered into the active native turn.
    steers: list[str] = field(default_factory=list)


class MuseNormalizer:
    def __init__(self) -> None:
        self._turn: _ActiveTurn | None = None
        self.session_id: str | None = None
        self.patterns: tuple[str, ...] = ()
        # Last push cursor observed for this session: the anchor for
        # re-subscribing after the host's push delivery dies.
        self.last_view_cursor: str | None = None
        self._seen: set[str] = set()

    @property
    def turn_id(self) -> UUID | None:
        return self._turn.turn_id if self._turn is not None else None

    @property
    def native_turn_id(self) -> str | None:
        return self._turn.native_turn_id if self._turn is not None else None

    @native_turn_id.setter
    def native_turn_id(self, value: str | None) -> None:
        if self._turn is not None:
            self._turn.native_turn_id = value

    @property
    def is_queued(self) -> bool:
        return self._turn is not None and self._turn.phase is _TurnPhase.QUEUED

    def mark_admitted(self, native_turn_id: str, *, queued: bool) -> None:
        """Record the host's ``turn/start`` admission for the active turn."""
        if self._turn is not None:
            self._turn.native_turn_id = native_turn_id
            if self._turn.phase is _TurnPhase.ADMITTING:
                self._turn.phase = _TurnPhase.QUEUED if queued else _TurnPhase.RUNNING

    def steer_sent(self, command_id: str) -> None:
        """Hold the turn open until Muse delivers the steer ``command_id``.

        A steer that arrives with no tool call left to deliver it after is
        run by Muse as a native turn of its own, whose ``turnId`` is the
        steer's command id, once the steered native turn completes. Its reply
        belongs to the steered TTH turn.
        """
        if self._turn is not None:
            self._turn.steers.append(command_id)

    def steer_rejected(self, command_id: str) -> list[ev.HarnessEvent]:
        """Forget a steer Muse refused; end the turn if only it held the turn open."""
        turn = self._turn
        if turn is None:
            return []
        if command_id in turn.steers:
            turn.steers.remove(command_id)
        if turn.phase is _TurnPhase.HOLDING_FOR_STEER and not turn.steers:
            return self._release_held()
        return []

    def _release_held(self) -> list[ev.HarnessEvent]:
        turn = self._turn
        assert turn is not None
        self._turn = None
        return [
            ev.TurnCompletedPayload(turn_id=turn.turn_id, has_assistant_message=turn.has_message)
        ]

    def redact(self, text: str) -> str:
        return redact(text, self.patterns)

    def import_seen(self, native_ids: frozenset[str], offsets: frozenset[str]) -> None:
        self._seen.update(offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(), frozenset(self._seen)

    def begin_turn(self, turn_id: UUID) -> None:
        self._turn = _ActiveTurn(turn_id=turn_id)

    def classify(self, method: str, params: dict[str, Any]) -> str:
        """How a paged view event relates to what push delivery forwarded.

        ``"new"``: carries something not yet forwarded; ``"known"``: already
        forwarded, so anything older in the page is too; ``"irrelevant"``:
        never forwarded by design (other sessions or turns, item kinds with
        no TTH mapping, provisional folds of the unfinished run) and says
        nothing about delivery either way. Identity, not view cursor: paged
        reads number their cursors differently from push delivery.
        """
        turn = self._turn
        if turn is None or params.get("sessionId") != self.session_id:
            return "irrelevant"
        if is_provisional(method, params):
            return "irrelevant"
        if method in _ITEM_METHODS:
            item = _dict(params.get("item"))
            if turn.native_turn_id and item.get("turnId") != turn.native_turn_id:
                return "irrelevant"
            item_id = item.get("itemId")
            if item.get("kind") not in _ITEM_KINDS or not isinstance(item_id, str):
                return "irrelevant"
            stored = turn.items.get(item_id)
            if stored is None:
                return "new"
            if method == "item/completed" and not self._completed(stored):
                return "new"
            return "known"
        if method == "session/tokenUsage":
            sequence = _source_sequence(params)
            if sequence is None:
                return "irrelevant"
            return "new" if sequence > turn.usage_sequence else "known"
        if method == "turn/completed":
            if not turn.native_turn_id or params.get("turnId") != turn.native_turn_id:
                return "irrelevant"
            return "new"
        return "irrelevant"

    def is_new(self, method: str, params: dict[str, Any]) -> bool:
        return self.classify(method, params) == "new"

    @staticmethod
    def _completed(item: dict[str, Any]) -> bool:
        return str(item.get("status")) in _TERMINAL_ITEM_STATUSES

    def disconnected(self, message: str) -> list[ev.HarnessEvent]:
        turn = self._turn
        if turn is None:
            return []
        self._turn = None
        return [ev.TurnOutcomeUnknownPayload(turn_id=turn.turn_id, message=message)]

    def drop_reason(self, params: dict[str, Any]) -> str:
        """Why ``on_notification`` would ignore a frame with these params."""
        turn = self._turn
        if turn is None:
            return "no_active_turn"
        if params.get("sessionId") != self.session_id:
            return "other_session"
        if params.get("turnId") and turn.native_turn_id and params["turnId"] != turn.native_turn_id:
            return "other_turn"
        # Either a method with no TTH mapping or a viewCursor replay that was
        # already forwarded.
        return "unmapped_or_duplicate"

    def on_notification(self, method: str, params: dict[str, Any]) -> list[ev.HarnessEvent]:
        cursor = params.get("viewCursor")
        if isinstance(cursor, str) and cursor and params.get("sessionId") == self.session_id:
            self.last_view_cursor = cursor
        turn = self._turn
        if turn is None or params.get("sessionId") != self.session_id:
            return []
        key = f"{self.session_id}:{cursor}:{method}" if cursor else None
        if key is not None:
            if key in self._seen:
                return []
            self._seen.add(key)
        if (
            method == "turn/started"
            and turn.phase is _TurnPhase.HOLDING_FOR_STEER
            and params.get("turnId") in turn.steers
        ):
            # Muse runs the held steer as its own native turn: follow it.
            turn.native_turn_id = cast(str, params["turnId"])
            turn.steers.remove(turn.native_turn_id)
            turn.phase = _TurnPhase.RUNNING
            return []
        if (
            method == "session/statusChanged"
            and turn.phase is _TurnPhase.HOLDING_FOR_STEER
            and params.get("status") == "idle"
        ):
            # Idle again after the steered turn completed: the steer will not run.
            return self._release_held()
        if params.get("turnId") and turn.native_turn_id and params["turnId"] != turn.native_turn_id:
            return []
        if method == "turn/started" and turn.phase in {_TurnPhase.ADMITTING, _TurnPhase.QUEUED}:
            turn.phase = _TurnPhase.RUNNING
        if method == "turn/unqueued":
            self._turn = None
            return [ev.TurnInterruptedPayload(turn_id=turn.turn_id)]
        if method == "session/tokenUsage":
            # Replayed after a push recovery, the same durable fact must not
            # be added to the turn's cumulative usage twice.
            sequence = _source_sequence(params)
            if sequence is not None:
                if sequence <= turn.usage_sequence:
                    return []
                turn.usage_sequence = sequence
            usage = _dict(params.get("usage"))
            return list(
                turn.usage.add(
                    turn.turn_id,
                    input_tokens=params.get("promptTokens"),
                    output_tokens=usage.get("outputTokens"),
                    total_tokens=params.get("totalTokens"),
                    cached_input_tokens=usage.get("cacheReadTokens", usage.get("cachedTokens")),
                )
            )
        if method == "turn/completed":
            result: list[ev.HarnessEvent] = []
            # The running frames count input once, where the terminal
            # aggregate counts it cache-inclusive; the two are on different
            # scales, so the aggregate is used only by older hosts that report
            # nothing while the turn runs.
            if not turn.usage.reported:
                usage = _dict(params.get("usage"))
                result.extend(
                    turn.usage.replace(
                        turn.turn_id,
                        input_tokens=usage.get("inputTokens"),
                        output_tokens=usage.get("outputTokens"),
                        cached_input_tokens=usage.get("cachedTokens"),
                    )
                )
            terminal = params.get("terminal")
            if terminal == "completed" and turn.steers:
                turn.phase = _TurnPhase.HOLDING_FOR_STEER
                return result
            if terminal == "completed":
                result.append(
                    ev.TurnCompletedPayload(
                        turn_id=turn.turn_id, has_assistant_message=turn.has_message
                    )
                )
            elif terminal == "cancelled":
                result.append(ev.TurnInterruptedPayload(turn_id=turn.turn_id))
            elif terminal == "failed":
                error = _dict(params.get("error"))
                reason = str(error.get("message") or params.get("reason") or "Muse turn failed")
                result.append(
                    ev.TurnFailedPayload(
                        turn_id=turn.turn_id,
                        # The error may word the provider's reason beside its message.
                        error_code=provider_failure_code(reason, detail=error),
                        message=self.redact(reason),
                    )
                )
            else:
                result.append(
                    ev.TurnOutcomeUnknownPayload(
                        turn_id=turn.turn_id, message="Unknown Muse terminal state"
                    )
                )
            self._turn = None
            return result
        if method in {"item/started", "item/updated", "item/completed"}:
            return self._item(turn, method, _dict(params.get("item")))
        if method == "item/delta":
            item_id = params["itemId"]
            item = turn.items.get(item_id)
            field_name = str(params.get("field", ""))
            if item is None or (
                field_name not in {"text", "output"} and not field_name.startswith("summary.")
            ):
                return []
            stream = turn.streams.get(item_id)
            if stream is not None:
                return stream.feed(params["delta"])
            return self._output(turn, item, turn.outputs[item_id].stream.feed(params["delta"]))
        return []

    def _id(self, item: dict[str, Any]) -> UUID:
        return uuid5(NAMESPACE_URL, f"muse:{self.session_id}:{item['itemId']}")

    def _output(self, turn: _ActiveTurn, item: dict[str, Any], text: str) -> list[ev.HarnessEvent]:
        """A tool call's next output delta; none for no text."""
        if not text:
            return []
        output = turn.outputs[item["itemId"]]
        output.sequence += 1
        return [
            ev.ToolOutputDeltaPayload(
                turn_id=turn.turn_id, tool_id=self._id(item), sequence=output.sequence, text=text
            )
        ]

    def _open(
        self, turn: _ActiveTurn, item: dict[str, Any], identity: UUID
    ) -> list[ev.HarnessEvent]:
        """Start streaming an item Muse announced: its message, reasoning or tool call."""
        if item["kind"] == "agentMessage":
            stream: StreamedMessage | StreamedReasoning = StreamedMessage(
                turn.turn_id, identity, self.patterns
            )
        elif item["kind"] == "reasoning":
            stream = StreamedReasoning(turn.turn_id, identity, self.patterns)
        else:
            turn.outputs[item["itemId"]] = _ToolOutput(stream=StreamedText(self.patterns))
            name = _tool_name(item)
            return [
                ev.ToolRequestedPayload(
                    turn_id=turn.turn_id,
                    tool_id=identity,
                    tool_name=name,
                    arguments={"raw": self.redact(str(item.get("args") or ""))},
                ),
                ev.ToolStartedPayload(turn_id=turn.turn_id, tool_id=identity, tool_name=name),
            ]
        turn.streams[item["itemId"]] = stream
        return stream.start()

    def _item(self, turn: _ActiveTurn, method: str, item: dict[str, Any]) -> list[ev.HarnessEvent]:
        if turn.native_turn_id and item.get("turnId") != turn.native_turn_id:
            return []
        kind = item.get("kind")
        if kind == "userMessage" and item.get("commandId") in turn.steers:
            # Delivered inside the native turn: it no longer holds the turn open.
            turn.steers.remove(cast(str, item["commandId"]))
        item_id = item.get("itemId")
        if kind not in {"agentMessage", "reasoning", "toolCall"} or not isinstance(item_id, str):
            return []
        identity = self._id(item)
        result: list[ev.HarnessEvent] = []
        stored = turn.items.get(item_id)
        if stored is not None and self._completed(stored):
            # Already forwarded as complete (a paged replay of a pushed item).
            return []
        if item_id not in turn.items:
            result.extend(self._open(turn, item, identity))
        turn.items[item_id] = item
        if method != "item/completed":
            return result
        stream = turn.streams.get(item_id)
        if stream is not None:
            summary = item.get("summary")
            lines: list[object] = cast(list[object], summary) if isinstance(summary, list) else []
            whole = str(item.get("text") or "") or "\n".join(str(line) for line in lines)
            result.extend(stream.complete(whole))
            if isinstance(stream, StreamedMessage):
                turn.has_message = turn.has_message or bool(stream.text)
            return result
        # A tool's streamed output ends with it; its completion says the outcome.
        result.extend(self._output(turn, item, turn.outputs[item_id].stream.complete()))
        result.append(
            ev.ToolCompletedPayload(
                turn_id=turn.turn_id,
                tool_id=identity,
                tool_name=_tool_name(item),
                outcome={
                    "completed": ToolOutcome.SUCCESS,
                    "failed": ToolOutcome.FAILURE,
                    "cancelled": ToolOutcome.CANCELLED,
                }.get(str(item.get("status")), ToolOutcome.UNKNOWN),
                output_tail=self.redact(str(item.get("visibleOutput") or "")),
            )
        )
        return result
