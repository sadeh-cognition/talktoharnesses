"""A turn's model calls, read back from the thread's Codex rollout file.

Codex records every thread in a JSONL rollout,
``$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<timestamp>-<thread id>.jsonl``.
Its ``response_item`` records are the model context in the order Codex keeps
it: the tool definitions, the developer and user messages it injects, the
user's prompts and the model's own messages, reasoning, tool calls and tool
outputs. Each item a response produced names the history it sampled
(``metadata.sampled_through_sequence``), and a ``token_usage_record`` closes
the call with the provider's response id and usage. Everything a call sent is
the context recorded before it, earlier turns of the thread included, so a
later call's input repeats what earlier calls sent; sections are identified
by their digest.

Two parts do the reading: :class:`_SectionBuilder` turns one context item into
the sections it sent, and :class:`_CallReader` follows the thread's history
through the records and cuts it into calls.

Records that are not model text are skipped: ``session_meta``, ``turn_context``
and ``world_state`` are bookkeeping, and the ``configuration_update`` item is
a request setting (the reasoning effort), not prompt text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from tth_types.model_calls import (
    ModelCall,
    ModelCallUsage,
    PromptSection,
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
    TurnModelCallsStatus,
    section_digest,
)

from tth_codex.shared.redaction import redact_value

__all__ = [
    "await_turn_model_calls",
    "codex_home",
    "find_rollout",
    "parse_rollout",
    "read_turn_model_calls",
]

logger = logging.getLogger(__name__)

# How long a turn's model calls are waited for once the turn has ended: Codex
# can write the end of a turn to its rollout file after reporting the end.
_WAIT_SECONDS = 3.0
_POLL_SECONDS = 0.25

# Items the model produces; every other context item is input it was given.
_OUTPUT_TYPES = frozenset(
    {
        "reasoning",
        "function_call",
        "custom_tool_call",
        "local_shell_call",
        "web_search_call",
        "tool_search_call",
        "image_generation_call",
    }
)
# Context items that carry no prompt text.
_SKIPPED_TYPES = frozenset({"configuration_update", "compaction_trigger", "other"})
# Item fields that are Codex's own bookkeeping, never sent to the model.
_PRIVATE_FIELDS = frozenset(
    {"id", "status", "internal_chat_message_metadata_passthrough", "encrypted_content"}
)
_TURN_ENDS = frozenset({"task_complete", "turn_aborted"})
_LEADING_TAG = re.compile(r"\s*<([A-Za-z][A-Za-z0-9_\- ]{0,63})>")
_BASE_INSTRUCTIONS_TITLE = "Base instructions"


# --- the file -------------------------------------------------------------------


def codex_home() -> Path:
    """Where Codex keeps its state: ``$CODEX_HOME``, else ``~/.codex``."""
    configured = os.environ.get("CODEX_HOME")
    return Path(configured) if configured else Path.home() / ".codex"


def find_rollout(thread_id: str, home: Path | None = None) -> Path | None:
    """The rollout file of ``thread_id`` under Codex's sessions directory."""
    sessions = (home or codex_home()) / "sessions"
    if not sessions.is_dir():
        return None
    matches = sorted(sessions.glob(f"**/rollout-*-{thread_id}.jsonl"))
    return matches[-1] if matches else None


def parse_rollout(text: str) -> list[dict[str, Any]]:
    """The records of a rollout file's text.

    A last line without its newline may be one Codex is still writing; it is
    left for the next read. Any other line that is not a JSON object raises
    ``ValueError``.
    """
    lines = text.split("\n")
    partial = lines.pop() if lines else ""
    records: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        records.append(_record(json.loads(line)))
    if partial.strip():
        with contextlib.suppress(ValueError):
            records.append(_record(json.loads(partial)))
    return records


def _record(value: object) -> dict[str, Any]:
    mapping = _mapping(value)
    if mapping is None:
        msg = "rollout line is not a JSON object"
        raise ValueError(msg)
    return mapping


# --- JSON helpers ----------------------------------------------------------------


def _mapping(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in cast(dict[object, object], value).items()}


def _items(value: object) -> list[object]:
    return list(cast(list[object], value)) if isinstance(value, list) else []


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


# --- sections: what one context item sent ---------------------------------------


def _section(kind: PromptSectionKind, role: str | None, title: str, text: str) -> PromptSection:
    return PromptSection(
        digest=section_digest(kind, role, text), kind=kind, role=role, title=title, text=text
    )


@dataclass(slots=True)
class _SectionBuilder:
    """Turns context items into the sections they sent.

    What a later item's sections depend on is kept here: the thread's base
    instructions (to tell them from other developer messages) and each
    called tool's title by call id (to name its output).
    """

    base_instructions: str | None = None
    tool_titles: dict[str, str] = field(default_factory=dict[str, str])

    def sections(self, item: dict[str, Any]) -> list[PromptSection]:
        build = _BUILDERS.get(_str(item.get("type")) or "", _other_sections)
        return build(self, item)

    def _called(self, item: dict[str, Any], title: str) -> None:
        call_id = _str(item.get("call_id"))
        if call_id:
            self.tool_titles[call_id] = title

    def _message(self, item: dict[str, Any]) -> list[PromptSection]:
        role = _str(item.get("role")) or "user"
        return [
            _section(PromptSectionKind.INSTRUCTIONS, role, _BASE_INSTRUCTIONS_TITLE, text)
            if role in {"developer", "system"} and text == self.base_instructions
            else _section(PromptSectionKind.MESSAGE, role, _message_title(role, text), text)
            for text in _part_texts(item.get("content"))
        ]

    def _tools(self, item: dict[str, Any]) -> list[PromptSection]:
        text = _json(item.get("tools"))
        return [_section(PromptSectionKind.TOOLS, _str(item.get("role")), "Tools", text)]

    def _named_tool_call(self, item: dict[str, Any]) -> list[PromptSection]:
        name = _str(item.get("name")) or "tool"
        namespace = _str(item.get("namespace"))
        title = f"{namespace}.{name}" if namespace else name
        self._called(item, title)
        sent = {
            key: item[key]
            for key in ("name", "namespace", "call_id", "arguments", "input")
            if item.get(key) is not None
        }
        return [_section(PromptSectionKind.TOOL_CALL, "assistant", title, _json(sent))]

    def _builtin_tool_call(self, item: dict[str, Any]) -> list[PromptSection]:
        title = (_str(item.get("type")) or "").removesuffix("_call")
        self._called(item, title)
        return [_section(PromptSectionKind.TOOL_CALL, "assistant", title, _json(_sent(item)))]

    def _image_generation(self, item: dict[str, Any]) -> list[PromptSection]:
        result = _str(item.get("result")) or ""
        image: dict[str, Any] = {"result": f"[generated image, {len(result)} characters]"}
        if item.get("revised_prompt"):
            image["revised_prompt"] = item["revised_prompt"]
        return [
            _section(PromptSectionKind.TOOL_CALL, "assistant", "image_generation", _json(image))
        ]

    def _tool_output(self, item: dict[str, Any]) -> list[PromptSection]:
        title = self.tool_titles.get(_str(item.get("call_id")) or "") or "Tool"
        text = _output_text(item.get("output"))
        return [_section(PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", text)]

    def _tool_search_output(self, item: dict[str, Any]) -> list[PromptSection]:
        title = self.tool_titles.get(_str(item.get("call_id")) or "") or "tool_search"
        text = _json(item.get("tools"))
        return [_section(PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", text)]

    def _reasoning(self, item: dict[str, Any]) -> list[PromptSection]:
        return [_section(PromptSectionKind.REASONING, "assistant", "Reasoning", _reasoning(item))]

    def _agent_message(self, item: dict[str, Any]) -> list[PromptSection]:
        author = _str(item.get("author")) or "agent"
        return [
            _section(PromptSectionKind.MESSAGE, "agent", f"Message from {author}", text)
            for text in _part_texts(item.get("content"))
        ]

    def _compaction(self, item: dict[str, Any]) -> list[PromptSection]:
        encrypted = _str(item.get("encrypted_content"))
        text = (
            f"[encrypted compacted context, {len(encrypted)} characters]"
            if encrypted
            else "[compacted context]"
        )
        return [_section(PromptSectionKind.OTHER, None, "Compacted context", text)]


def _other_sections(builder: _SectionBuilder, item: dict[str, Any]) -> list[PromptSection]:
    """An item type this reader does not know is still model context."""
    title = ((_str(item.get("type")) or "").replace("_", " ") or "item").capitalize()
    return [_section(PromptSectionKind.OTHER, _str(item.get("role")), title, _json(_sent(item)))]


_Build = Callable[[_SectionBuilder, dict[str, Any]], list[PromptSection]]
_BUILDERS: dict[str, _Build] = {
    "message": _SectionBuilder._message,
    "additional_tools": _SectionBuilder._tools,
    "function_call": _SectionBuilder._named_tool_call,
    "custom_tool_call": _SectionBuilder._named_tool_call,
    "local_shell_call": _SectionBuilder._builtin_tool_call,
    "web_search_call": _SectionBuilder._builtin_tool_call,
    "tool_search_call": _SectionBuilder._builtin_tool_call,
    "image_generation_call": _SectionBuilder._image_generation,
    "function_call_output": _SectionBuilder._tool_output,
    "custom_tool_call_output": _SectionBuilder._tool_output,
    "tool_search_output": _SectionBuilder._tool_search_output,
    "reasoning": _SectionBuilder._reasoning,
    "agent_message": _SectionBuilder._agent_message,
    "compaction": _SectionBuilder._compaction,
    "context_compaction": _SectionBuilder._compaction,
}


def _sent(item: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in item.items()
        if key not in _PRIVATE_FIELDS and key != "type" and value is not None
    }


def _part_texts(content: object) -> list[str]:
    if isinstance(content, str):
        return [content]
    texts: list[str] = []
    for raw in _items(content):
        part = _mapping(raw)
        if part is None:
            continue
        text = _str(part.get("text"))
        part_type = _str(part.get("type")) or ""
        if text is not None:
            texts.append(text)
        elif "image" in part_type:
            texts.append("[image]")
        else:
            texts.append(_json(part))
    return texts


def _output_text(output: object) -> str:
    if isinstance(output, str):
        return output
    mapping = _mapping(output)
    if mapping is not None:
        # An older output shape: {"content": ..., "success": ...}.
        content = mapping.get("content")
        if isinstance(content, str):
            return content
        return _output_text(content) if isinstance(content, list) else _json(output)
    if isinstance(output, list):
        return "\n".join(_part_texts(output))
    return _json(output)


def _reasoning(item: dict[str, Any]) -> str:
    texts = [
        text
        for key in ("summary", "content")
        for part in _items(item.get(key))
        if (mapping := _mapping(part)) is not None and (text := _str(mapping.get("text")))
    ]
    if texts:
        return "\n\n".join(texts)
    encrypted = _str(item.get("encrypted_content"))
    if encrypted:
        return f"[encrypted reasoning, {len(encrypted)} characters]"
    return "[reasoning]"


def _message_title(role: str, text: str) -> str:
    if text.startswith("# AGENTS.md instructions"):
        return "AGENTS.md"
    tag = _LEADING_TAG.match(text)
    if tag is not None:
        words = " ".join(tag.group(1).replace("_", " ").replace("-", " ").split())
        return words[:1].upper() + words[1:]
    return f"{role[:1].upper()}{role[1:]} message"


# --- calls: the history each call sent ------------------------------------------


@dataclass(frozen=True, slots=True)
class _Entry:
    """One section of the thread's context, as recorded."""

    section: PromptSection
    # The item's ``metadata.history_sequence``; None for items an older Codex
    # (before 0.169) recorded and for a compaction's replacement history.
    sequence: int | None
    recorded_at: datetime | None


@dataclass(slots=True)
class _Call:
    turn: str | None
    sampled_through: int | None
    input: tuple[_Entry, ...]
    model: str | None
    response_id: str | None = None
    usage: ModelCallUsage | None = None
    completed_at: datetime | None = None


def _is_output(item: dict[str, Any]) -> bool:
    item_type = item.get("type")
    if item_type == "message":
        return item.get("role") == "assistant"
    return item_type in _OUTPUT_TYPES


@dataclass(slots=True)
class _CallReader:
    """Follows a thread's history through its records and cuts it into calls."""

    builder: _SectionBuilder = field(default_factory=_SectionBuilder)
    base_instructions_sent: bool = False
    model: str | None = None
    turn: str | None = None
    ended: set[str] = field(default_factory=set[str])
    history: list[_Entry] = field(default_factory=list[_Entry])
    calls: list[_Call] = field(default_factory=list[_Call])
    open_call: _Call | None = None

    def read(self, records: Iterable[dict[str, Any]]) -> None:
        for record in records:
            kind = record.get("type")
            payload = _mapping(record.get("payload")) or {}
            at = _timestamp(record.get("timestamp"))
            if kind == "session_meta":
                base = _mapping(payload.get("base_instructions")) or {}
                self.builder.base_instructions = (
                    _str(base.get("text")) or self.builder.base_instructions
                )
            elif kind == "turn_context":
                self.model = _str(payload.get("model")) or self.model
            elif kind == "event_msg":
                self._event(payload)
            elif kind == "response_item":
                metadata = _mapping(record.get("metadata")) or {}
                self._item(payload, metadata, at)
            elif kind == "token_usage_record":
                self._usage(payload, at)
            elif kind == "compacted":
                self._compacted(payload, at)

    def _entries(
        self, item: dict[str, Any], sequence: int | None, at: datetime | None
    ) -> list[_Entry]:
        sections = self.builder.sections(item)
        if any(section.kind is PromptSectionKind.INSTRUCTIONS for section in sections):
            self.base_instructions_sent = True
        return [_Entry(section=section, sequence=sequence, recorded_at=at) for section in sections]

    def _event(self, payload: dict[str, Any]) -> None:
        event = payload.get("type")
        turn = _str(payload.get("turn_id"))
        if event == "task_started":
            self.turn = turn
            self.open_call = None
        elif event in _TURN_ENDS:
            if turn:
                self.ended.add(turn)
            if turn is None or turn == self.turn:
                self.turn = None
            self.open_call = None

    def _item(self, item: dict[str, Any], metadata: dict[str, Any], at: datetime | None) -> None:
        if item.get("type") in _SKIPPED_TYPES:
            return
        if _is_output(item):
            sampled = _int(metadata.get("sampled_through_sequence"))
            call = self.open_call
            # A response that sampled other history is another call.
            if call is None or sampled != call.sampled_through:
                call = _Call(
                    turn=self.turn,
                    sampled_through=sampled,
                    input=self._sampled(sampled),
                    model=self.model,
                )
                self.calls.append(call)
                self.open_call = call
        sequence = _int(metadata.get("history_sequence"))
        self.history.extend(self._entries(item, sequence, at))

    def _sampled(self, sampled_through: int | None) -> tuple[_Entry, ...]:
        """The history a call sent: what it sampled, and every entry recorded
        without a sequence number."""
        if sampled_through is None:
            return tuple(self.history)
        return tuple(
            entry
            for entry in self.history
            if entry.sequence is None or entry.sequence <= sampled_through
        )

    def _usage(self, payload: dict[str, Any], at: datetime | None) -> None:
        # Codex records a call's usage after the items its response produced.
        call, self.open_call = self.open_call, None
        if call is None:
            return
        call.turn = _str(payload.get("turn_id")) or call.turn
        call.response_id = _str(payload.get("response_id"))
        call.completed_at = at
        usage = _mapping(payload.get("usage"))
        if usage is not None:
            call.usage = ModelCallUsage(
                input_tokens=_int(usage.get("input_tokens")),
                cached_input_tokens=_int(usage.get("cached_input_tokens")),
                output_tokens=_int(usage.get("output_tokens")),
                reasoning_output_tokens=_int(usage.get("reasoning_output_tokens")),
                total_tokens=_int(usage.get("total_tokens")),
            )

    def _compacted(self, payload: dict[str, Any], at: datetime | None) -> None:
        """Codex replaced the thread's history (``RolloutItem::Compacted``)
        with its ``replacement_history``, recorded without sequence numbers,
        so every later call sends it."""
        self.open_call = None
        history: list[_Entry] = []
        for raw in _items(payload.get("replacement_history")):
            item = _mapping(raw)
            if item is not None and item.get("type") not in _SKIPPED_TYPES:
                history.extend(self._entries(item, None, at))
        self.history = history


def read_turn_model_calls(
    records: Iterable[Mapping[str, Any]], *, native_turn_id: str, turn_id: UUID
) -> TurnModelCallsCapture | None:
    """The model calls of Codex turn ``native_turn_id``, reported as TTH turn
    ``turn_id``; None while the records do not show the turn ending."""
    reader = _CallReader()
    reader.read(dict(record) for record in records)
    if native_turn_id not in reader.ended:
        return None
    # A thread an older Codex (before 0.165) started records its base
    # instructions only in session_meta: it sent them as each request's
    # ``instructions``, never as the first developer message.
    base: _Entry | None = None
    base_text = reader.builder.base_instructions
    if base_text and not reader.base_instructions_sent:
        base = _Entry(
            section=_section(
                PromptSectionKind.INSTRUCTIONS, "system", _BASE_INSTRUCTIONS_TITLE, base_text
            ),
            sequence=None,
            recorded_at=None,
        )
    calls: list[ModelCall] = []
    sections: dict[str, PromptSection] = {}
    for call in (call for call in reader.calls if call.turn == native_turn_id):
        entries = call.input if base is None else (base, *call.input)
        for entry in entries:
            sections.setdefault(entry.section.digest, entry.section)
        sent_at = max(
            (entry.recorded_at for entry in entries if entry.recorded_at is not None),
            default=None,
        )
        calls.append(
            ModelCall(
                index=len(calls),
                response_id=call.response_id,
                model=call.model,
                sent_at=sent_at,
                completed_at=call.completed_at,
                input=tuple(entry.section.digest for entry in entries),
                usage=call.usage,
            )
        )
    return TurnModelCallsCapture(
        turn_id=turn_id, calls=tuple(calls), sections=tuple(sections.values())
    )


# --- reading a turn once it has ended --------------------------------------------


def _unavailable(reason: str) -> TurnModelCallsReport:
    return TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason=reason)


def _read_file(
    thread_id: str,
    native_turn_id: str,
    turn_id: UUID,
    reported_path: str | None,
    redaction_patterns: tuple[str, ...],
) -> tuple[Path | None, TurnModelCallsCapture | None]:
    """Blocking: the thread's rollout file and the turn's calls in it, None
    while the file is missing or does not show the turn ending."""
    # Codex reports the path on thread start and resume, but the field is
    # optional (and marked unstable); without it the file is found by thread id.
    path = Path(reported_path) if reported_path else None
    if path is None or not path.is_file():
        path = find_rollout(thread_id)
    if path is None:
        return None, None
    records = parse_rollout(path.read_text(encoding="utf-8"))
    if redaction_patterns:
        # Before the sections are cut and digested, so a digest names the
        # redacted text that is published.
        records = cast(list[dict[str, Any]], redact_value(records, redaction_patterns))
    return path, read_turn_model_calls(records, native_turn_id=native_turn_id, turn_id=turn_id)


async def await_turn_model_calls(
    *,
    thread_id: str,
    native_turn_id: str,
    turn_id: UUID,
    reported_path: str | None,
    redaction_patterns: tuple[str, ...] = (),
) -> TurnModelCallsReport:
    """The model calls of an ended Codex turn, read from the thread's rollout
    file; waits up to ``_WAIT_SECONDS`` for the file to show the turn ending.
    Never raises for records it cannot read: those are UNAVAILABLE."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECONDS
    while True:
        try:
            path, capture = await asyncio.to_thread(
                _read_file, thread_id, native_turn_id, turn_id, reported_path, redaction_patterns
            )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning("codex rollout of thread %s could not be read: %s", thread_id, exc)
            return _unavailable("Codex's session record could not be read.")
        if capture is not None:
            return TurnModelCallsReport(status=TurnModelCallsStatus.RECORDED, capture=capture)
        if loop.time() >= deadline:
            if path is None:
                return _unavailable("Codex's session record of the thread was not found.")
            return _unavailable("Codex's session record never showed the turn ending.")
        await asyncio.sleep(_POLL_SECONDS)
