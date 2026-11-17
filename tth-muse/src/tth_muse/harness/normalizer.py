"""Normalize MSP item streams and turn-scoped token accounting."""

from __future__ import annotations

from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from tth_types import events as ev
from tth_types.enums import ToolOutcome
from tth_types.turn_failures import provider_failure_code
from tth_types.usage import TurnUsage

from tth_muse.shared.redaction import redact
from tth_muse.shared.streamed_text import StreamedText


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


class MuseNormalizer:
    def __init__(self) -> None:
        self.turn_id: UUID | None = None
        self.native_turn_id: str | None = None
        self.turn_started = False
        self.session_id: str | None = None
        self.patterns: tuple[str, ...] = ()
        # Last push cursor observed for this session: the anchor for
        # re-subscribing after the host's push delivery dies.
        self.last_view_cursor: str | None = None
        self._items: dict[str, dict[str, Any]] = {}
        self._sequences: dict[str, int] = {}
        # Each streamed item's text by item id, redacted as it streams.
        self._texts: dict[str, StreamedText] = {}
        self._seen: set[str] = set()
        self._usage = TurnUsage()
        self._usage_sequence = -1
        self._has_message = False
        # Steer command ids not yet delivered into the active native turn, and
        # whether a completed native turn is held open for one of them.
        self._steers: list[str] = []
        self._held = False

    def steer_sent(self, command_id: str) -> None:
        """Hold the turn open until Muse delivers the steer ``command_id``.

        A steer that arrives with no tool call left to deliver it after is
        run by Muse as a native turn of its own, whose ``turnId`` is the
        steer's command id, once the steered native turn completes. Its reply
        belongs to the steered TTH turn.
        """
        if self.turn_id is not None:
            self._steers.append(command_id)

    def steer_rejected(self, command_id: str) -> list[ev.HarnessEvent]:
        """Forget a steer Muse refused; end the turn if only it held the turn open."""
        if command_id in self._steers:
            self._steers.remove(command_id)
        if self._held and not self._steers:
            return self._release_held()
        return []

    def _release_held(self) -> list[ev.HarnessEvent]:
        assert self.turn_id is not None
        event = ev.TurnCompletedPayload(
            turn_id=self.turn_id, has_assistant_message=self._has_message
        )
        self._clear_turn()
        return [event]

    def _clear_turn(self) -> None:
        self.turn_id = None
        self._steers.clear()
        self._held = False

    def redact(self, text: str) -> str:
        return redact(text, self.patterns)

    def import_seen(self, native_ids: frozenset[str], offsets: frozenset[str]) -> None:
        self._seen.update(offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(), frozenset(self._seen)

    def begin_turn(self, turn_id: UUID) -> None:
        self.turn_id = turn_id
        self.native_turn_id = None
        self.turn_started = False
        self._items.clear()
        self._sequences.clear()
        self._texts.clear()
        self._usage.reset()
        self._usage_sequence = -1
        self._has_message = False
        self._steers.clear()
        self._held = False

    def classify(self, method: str, params: dict[str, Any]) -> str:
        """How a paged view event relates to what push delivery forwarded.

        ``"new"``: carries something not yet forwarded; ``"known"``: already
        forwarded, so anything older in the page is too; ``"irrelevant"``:
        never forwarded by design (other sessions or turns, item kinds with
        no TTH mapping, provisional folds of the unfinished run) and says
        nothing about delivery either way. Identity, not view cursor: paged
        reads number their cursors differently from push delivery.
        """
        if self.turn_id is None or params.get("sessionId") != self.session_id:
            return "irrelevant"
        if is_provisional(method, params):
            return "irrelevant"
        if method in _ITEM_METHODS:
            item = _dict(params.get("item"))
            if self.native_turn_id and item.get("turnId") != self.native_turn_id:
                return "irrelevant"
            item_id = item.get("itemId")
            if item.get("kind") not in _ITEM_KINDS or not isinstance(item_id, str):
                return "irrelevant"
            stored = self._items.get(item_id)
            if stored is None:
                return "new"
            if method == "item/completed" and not self._completed(stored):
                return "new"
            return "known"
        if method == "session/tokenUsage":
            sequence = _source_sequence(params)
            if sequence is None:
                return "irrelevant"
            return "new" if sequence > self._usage_sequence else "known"
        if method == "turn/completed":
            if not self.native_turn_id or params.get("turnId") != self.native_turn_id:
                return "irrelevant"
            return "new"
        return "irrelevant"

    def is_new(self, method: str, params: dict[str, Any]) -> bool:
        return self.classify(method, params) == "new"

    @staticmethod
    def _completed(item: dict[str, Any]) -> bool:
        return str(item.get("status")) in _TERMINAL_ITEM_STATUSES

    def disconnected(self, message: str) -> list[ev.HarnessEvent]:
        if self.turn_id is None:
            return []
        event = ev.TurnOutcomeUnknownPayload(turn_id=self.turn_id, message=message)
        self._clear_turn()
        return [event]

    def drop_reason(self, params: dict[str, Any]) -> str:
        """Why ``on_notification`` would ignore a frame with these params."""
        if self.turn_id is None:
            return "no_active_turn"
        if params.get("sessionId") != self.session_id:
            return "other_session"
        if params.get("turnId") and self.native_turn_id and params["turnId"] != self.native_turn_id:
            return "other_turn"
        # Either a method with no TTH mapping or a viewCursor replay that was
        # already forwarded.
        return "unmapped_or_duplicate"

    def on_notification(self, method: str, params: dict[str, Any]) -> list[ev.HarnessEvent]:
        cursor = params.get("viewCursor")
        if isinstance(cursor, str) and cursor and params.get("sessionId") == self.session_id:
            self.last_view_cursor = cursor
        if self.turn_id is None or params.get("sessionId") != self.session_id:
            return []
        key = f"{self.session_id}:{cursor}:{method}" if cursor else None
        if key is not None:
            if key in self._seen:
                return []
            self._seen.add(key)
        if method == "turn/started" and self._held and params.get("turnId") in self._steers:
            # Muse runs the held steer as its own native turn: follow it.
            self.native_turn_id = cast(str, params["turnId"])
            self._steers.remove(self.native_turn_id)
            self._held = False
            return []
        if method == "session/statusChanged" and self._held and params.get("status") == "idle":
            # Idle again after the steered turn completed: the steer will not run.
            return self._release_held()
        if params.get("turnId") and self.native_turn_id and params["turnId"] != self.native_turn_id:
            return []
        if method == "turn/started":
            self.turn_started = True
        if method == "turn/unqueued":
            event = ev.TurnInterruptedPayload(turn_id=self.turn_id)
            self._clear_turn()
            return [event]
        if method == "session/tokenUsage":
            # Replayed after a push recovery, the same durable fact must not
            # be added to the turn's cumulative usage twice.
            sequence = _source_sequence(params)
            if sequence is not None:
                if sequence <= self._usage_sequence:
                    return []
                self._usage_sequence = sequence
            usage = _dict(params.get("usage"))
            return list(
                self._usage.add(
                    self.turn_id,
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
            if not self._usage.reported:
                usage = _dict(params.get("usage"))
                result.extend(
                    self._usage.replace(
                        self.turn_id,
                        input_tokens=usage.get("inputTokens"),
                        output_tokens=usage.get("outputTokens"),
                        cached_input_tokens=usage.get("cachedTokens"),
                    )
                )
            terminal = params.get("terminal")
            if terminal == "completed" and self._steers:
                self._held = True
                return result
            if terminal == "completed":
                result.append(
                    ev.TurnCompletedPayload(
                        turn_id=self.turn_id, has_assistant_message=self._has_message
                    )
                )
            elif terminal == "cancelled":
                result.append(ev.TurnInterruptedPayload(turn_id=self.turn_id))
            elif terminal == "failed":
                error = _dict(params.get("error"))
                reason = str(error.get("message") or params.get("reason") or "Muse turn failed")
                result.append(
                    ev.TurnFailedPayload(
                        turn_id=self.turn_id,
                        # The error may word the provider's reason beside its message.
                        error_code=provider_failure_code(reason, detail=error),
                        message=self.redact(reason),
                    )
                )
            else:
                result.append(
                    ev.TurnOutcomeUnknownPayload(
                        turn_id=self.turn_id, message="Unknown Muse terminal state"
                    )
                )
            self._clear_turn()
            return result
        if method in {"item/started", "item/updated", "item/completed"}:
            return self._item(method, _dict(params.get("item")))
        if method == "item/delta":
            item_id = params["itemId"]
            item = self._items.get(item_id)
            field = str(params.get("field", ""))
            if item is None or (
                field not in {"text", "output"} and not field.startswith("summary.")
            ):
                return []
            text = self._texts[item_id].feed(params["delta"])
            return self._delta(item, text) if text else []
        return []

    def _id(self, item: dict[str, Any]) -> UUID:
        return uuid5(NAMESPACE_URL, f"muse:{self.session_id}:{item['itemId']}")

    def _delta(self, item: dict[str, Any], text: str) -> list[ev.HarnessEvent]:
        assert self.turn_id is not None
        identity = self._id(item)
        sequence = self._sequences.get(item["itemId"], 0) + 1
        self._sequences[item["itemId"]] = sequence
        if item["kind"] == "agentMessage":
            return [
                ev.AssistantMessageDeltaPayload(
                    turn_id=self.turn_id, message_id=identity, sequence=sequence, text=text
                )
            ]
        if item["kind"] == "reasoning":
            return [
                ev.ReasoningDeltaPayload(turn_id=self.turn_id, reasoning_id=identity, text=text)
            ]
        if item["kind"] == "toolCall":
            return [
                ev.ToolOutputDeltaPayload(
                    turn_id=self.turn_id, tool_id=identity, sequence=sequence, text=text
                )
            ]
        return []

    def _item(self, method: str, item: dict[str, Any]) -> list[ev.HarnessEvent]:
        assert self.turn_id is not None
        if self.native_turn_id and item.get("turnId") != self.native_turn_id:
            return []
        kind = item.get("kind")
        if kind == "userMessage" and item.get("commandId") in self._steers:
            # Delivered inside the native turn: it no longer holds the turn open.
            self._steers.remove(cast(str, item["commandId"]))
        item_id = item.get("itemId")
        if kind not in {"agentMessage", "reasoning", "toolCall"} or not isinstance(item_id, str):
            return []
        identity = self._id(item)
        result: list[ev.HarnessEvent] = []
        stored = self._items.get(item_id)
        if stored is not None and self._completed(stored):
            # Already forwarded as complete (a paged replay of a pushed item).
            return []
        if item_id not in self._items:
            self._texts[item_id] = StreamedText(self.patterns)
            if kind == "agentMessage":
                result.append(
                    ev.AssistantMessageStartedPayload(turn_id=self.turn_id, message_id=identity)
                )
            elif kind == "reasoning":
                result.append(
                    ev.ReasoningStartedPayload(turn_id=self.turn_id, reasoning_id=identity)
                )
            else:
                name = _tool_name(item)
                result.extend(
                    [
                        ev.ToolRequestedPayload(
                            turn_id=self.turn_id,
                            tool_id=identity,
                            tool_name=name,
                            arguments={"raw": self.redact(str(item.get("args") or ""))},
                        ),
                        ev.ToolStartedPayload(
                            turn_id=self.turn_id, tool_id=identity, tool_name=name
                        ),
                    ]
                )
        self._items[item_id] = item
        if method != "item/completed":
            return result
        summary = item.get("summary")
        lines: list[object] = cast(list[object], summary) if isinstance(summary, list) else []
        whole = str(item.get("text") or "") or "\n".join(str(line) for line in lines)
        streamed = self._texts[item_id]
        # A tool's streamed output ends with it; its completion says the outcome.
        tail = streamed.complete(None if kind == "toolCall" else whole)
        if tail:
            result.extend(self._delta(item, tail))
        text = streamed.text
        if kind == "agentMessage":
            self._has_message = self._has_message or bool(text)
            result.append(
                ev.AssistantMessageCompletedPayload(
                    turn_id=self.turn_id, message_id=identity, text=text
                )
            )
        elif kind == "reasoning":
            result.append(
                ev.ReasoningCompletedPayload(turn_id=self.turn_id, reasoning_id=identity, text=text)
            )
        else:
            result.append(
                ev.ToolCompletedPayload(
                    turn_id=self.turn_id,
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
