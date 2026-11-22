"""A turn's model calls, read back from Grok CLI's session directory.

Grok records every session under
``$GROK_HOME/sessions/<encoded-cwd>/<session_id>/`` (default
``~/.grok/sessions/<encoded-cwd>/<session_id>/``):
- ``chat_history.jsonl``: the model context in order (``system``, ``user``,
  ``reasoning``, ``assistant`` with ``tool_calls``, ``tool_result``,
  ``backend_tool_call``). Note that a ``reasoning`` record immediately precedes
  the ``assistant`` record of the same model call, so it is part of that call's
  output (and input only to later calls).
- ``tool_definitions.json``: the JSON tool definitions offered to the model.
- ``system_prompt.txt``: fallback system prompt if ``chat_history.jsonl`` has
  no leading ``system`` entry.
- ``events.jsonl``: ``turn_started`` (``turn_number``, ``model_id``),
  ``loop_started`` (1:1 with each ``assistant`` call, giving ``sent_at``),
  ``tool_started`` / ``turn_ended``.
- ``usage.json``: per-turn totals; attached when a turn made a single model
  call (per-call usage is not split synthetically on multi-call turns).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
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

from tth_grok.shared.redaction import redact, redact_value

__all__ = [
    "await_turn_model_calls",
    "count_turns",
    "find_session_dir",
    "grok_home",
    "parse_jsonl",
    "read_turn_model_calls",
]

logger = logging.getLogger(__name__)

_WAIT_SECONDS = 3.0
_POLL_SECONDS = 0.25
_LEADING_TAG = re.compile(r"\s*<([A-Za-z][A-Za-z0-9_\- ]{0,63})>")


# --- files -------------------------------------------------------------------


def grok_home() -> Path:
    """Where Grok keeps its state: ``$GROK_HOME``, else ``~/.grok``."""
    configured = os.environ.get("GROK_HOME")
    return Path(configured) if configured else Path.home() / ".grok"


def find_session_dir(session_id: str, home: Path | None = None) -> Path | None:
    """The session directory of ``session_id`` under Grok's sessions directory."""
    sessions = (home or grok_home()) / "sessions"
    if not sessions.is_dir():
        return None
    matches = sorted(p for p in sessions.glob(f"*/{session_id}") if p.is_dir())
    return matches[-1] if matches else None


def parse_jsonl(text: str) -> list[dict[str, Any]]:
    """Parse JSONL records; an incomplete trailing line without newline is skipped."""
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
        msg = "grok record line is not a JSON object"
        raise ValueError(msg)
    return mapping


def count_turns(session_id: str, home: Path | None = None) -> int:
    """How many turns ``session_id``'s ``events.jsonl`` already started; 0 if absent."""
    session_dir = find_session_dir(session_id, home)
    if session_dir is None:
        return 0
    events_path = session_dir / "events.jsonl"
    if not events_path.is_file():
        return 0
    try:
        events = parse_jsonl(events_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return sum(1 for ev in events if ev.get("type") == "turn_started")


# --- JSON helpers ------------------------------------------------------------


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


def _section(kind: PromptSectionKind, role: str | None, title: str, text: str) -> PromptSection:
    return PromptSection(
        digest=section_digest(kind, role, text), kind=kind, role=role, title=title, text=text
    )


def _message_title(role: str, text: str) -> str:
    tag = _LEADING_TAG.match(text)
    if tag is not None:
        name = tag.group(1)
        if name == "user_query":
            return "User message"
        words = " ".join(name.replace("_", " ").replace("-", " ").split())
        return words[:1].upper() + words[1:]
    return f"{role[:1].upper()}{role[1:]} message"


def _user_texts(content: object) -> list[str]:
    if isinstance(content, str):
        return [content] if content else []
    texts: list[str] = []
    for raw in _items(content):
        if isinstance(raw, str) and raw:
            texts.append(raw)
        elif (part := _mapping(raw)) is not None:
            text = _str(part.get("text"))
            if text:
                texts.append(text)
            elif "image" in (_str(part.get("type")) or ""):
                texts.append("[image]")
            else:
                texts.append(_json(part))
    return texts


def _reasoning_text(entry: Mapping[str, Any]) -> str:
    texts = [
        text
        for raw in _items(entry.get("summary"))
        if (part := _mapping(raw)) is not None and (text := _str(part.get("text")))
    ]
    if texts:
        return "\n\n".join(texts)
    encrypted = _str(entry.get("encrypted_content"))
    if encrypted:
        return f"[encrypted reasoning, {len(encrypted)} characters]"
    return "[reasoning]"


# --- events & call reconstruction --------------------------------------------


@dataclass(frozen=True, slots=True)
class _LoopSpan:
    turn_number: int
    model_id: str | None
    sent_at: datetime | None
    completed_at: datetime | None


@dataclass(slots=True)
class _TurnEvents:
    turn_number: int
    model_id: str | None
    ended: bool
    ended_at: datetime | None
    loops: list[_LoopSpan]


def _parse_events(events: Iterable[Mapping[str, Any]]) -> dict[int, _TurnEvents]:
    turns: dict[int, _TurnEvents] = {}
    current: _TurnEvents | None = None
    open_loop_start: datetime | None = None
    open_loop_end: datetime | None = None

    def _close_loop(at: datetime | None) -> None:
        nonlocal open_loop_start, open_loop_end
        if current is not None and open_loop_start is not None:
            current.loops.append(
                _LoopSpan(
                    turn_number=current.turn_number,
                    model_id=current.model_id,
                    sent_at=open_loop_start,
                    completed_at=open_loop_end or at,
                )
            )
            open_loop_start = None
            open_loop_end = None

    for ev in events:
        etype = ev.get("type")
        at = _timestamp(ev.get("ts"))
        if etype == "turn_started":
            _close_loop(at)
            raw_num = _int(ev.get("turn_number"))
            turn_num = raw_num if raw_num is not None else len(turns)
            current = _TurnEvents(
                turn_number=turn_num,
                model_id=_str(ev.get("model_id")),
                ended=False,
                ended_at=None,
                loops=[],
            )
            turns[turn_num] = current
        elif etype == "loop_started":
            _close_loop(at)
            open_loop_start = at
            open_loop_end = None
        elif etype == "tool_started":
            if open_loop_start is not None and open_loop_end is None:
                open_loop_end = at
        elif etype == "turn_ended":
            _close_loop(at)
            if current is not None:
                current.ended = True
                current.ended_at = at
    _close_loop(None)
    return turns


def _turn_single_call_usage(
    usage_doc: Mapping[str, Any] | None, turn_index: int
) -> ModelCallUsage | None:
    if not usage_doc:
        return None
    turns = _items(usage_doc.get("turns"))
    entry: dict[str, Any] | None = None
    for raw in turns:
        mapping = _mapping(raw)
        if mapping is not None and _int(mapping.get("turnNumber")) == turn_index + 1:
            entry = mapping
            break
    if entry is None and 0 <= turn_index < len(turns):
        entry = _mapping(turns[turn_index])
    if entry is None or _int(entry.get("modelCalls")) != 1:
        return None
    input_tokens = _int(entry.get("inputTokens"))
    cached = _int(entry.get("cachedReadTokens"))
    output_tokens = _int(entry.get("outputTokens"))
    reasoning = _int(entry.get("reasoningTokens"))
    total_tokens = _int(entry.get("totalTokens"))
    if all(v is None for v in (input_tokens, cached, output_tokens, reasoning, total_tokens)):
        return None
    return ModelCallUsage(
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output_tokens,
        reasoning_output_tokens=reasoning,
        total_tokens=total_tokens,
    )


def read_turn_model_calls(
    chat_history: Iterable[Mapping[str, Any]],
    events: Iterable[Mapping[str, Any]],
    *,
    turn_index: int,
    turn_id: UUID,
    tool_definitions: list[Any] | None = None,
    system_prompt: str | None = None,
    usage_doc: Mapping[str, Any] | None = None,
) -> TurnModelCallsCapture | None:
    """The model calls of 0-based turn ``turn_index`` in a Grok session directory;
    None while ``events.jsonl`` does not yet show that turn ending."""
    turns = _parse_events(events)
    target = turns.get(turn_index)
    if target is None or not target.ended:
        return None

    # Flatten all loop spans across turns 0..turn_index in order; each matches one assistant record.
    ordered_loops: list[_LoopSpan] = []
    for num in sorted(turns):
        ordered_loops.extend(turns[num].loops)

    history: list[PromptSection] = []
    has_instructions = False
    has_tools = False
    if tool_definitions:
        has_tools = True
        history.append(_section(PromptSectionKind.TOOLS, None, "Tools", _json(tool_definitions)))

    chat_list = [dict(item) for item in chat_history]
    if system_prompt and not any(item.get("type") == "system" for item in chat_list):
        has_instructions = True
        history.insert(
            0,
            _section(PromptSectionKind.INSTRUCTIONS, "system", "Base instructions", system_prompt),
        )

    tool_titles: dict[str, str] = {}
    pending_reasoning: list[PromptSection] = []
    calls: list[tuple[int, ModelCall]] = []
    assistant_idx = 0

    for item in chat_list:
        itype = item.get("type")
        if itype == "system":
            text = _str(item.get("content")) or ""
            if text:
                has_instructions = True
                history.append(
                    _section(PromptSectionKind.INSTRUCTIONS, "system", "Base instructions", text)
                )
        elif itype == "user":
            for text in _user_texts(item.get("content")):
                history.append(
                    _section(PromptSectionKind.MESSAGE, "user", _message_title("user", text), text)
                )
        elif itype == "reasoning":
            # Reasoning precedes its assistant record in chat_history.jsonl, so hold it
            # until after the call snapshot is taken.
            pending_reasoning.append(
                _section(
                    PromptSectionKind.REASONING, "assistant", "Reasoning", _reasoning_text(item)
                )
            )
        elif itype == "assistant":
            loop_span = ordered_loops[assistant_idx] if assistant_idx < len(ordered_loops) else None
            assistant_idx += 1
            call_turn = loop_span.turn_number if loop_span is not None else -1
            model = _str(item.get("model_id")) or (loop_span.model_id if loop_span else None)
            snapshot = tuple(history)
            calls.append(
                (
                    call_turn,
                    ModelCall(
                        index=0,  # renumbered below
                        response_id=None,
                        model=model,
                        sent_at=loop_span.sent_at if loop_span else None,
                        completed_at=loop_span.completed_at if loop_span else None,
                        input=tuple(sec.digest for sec in snapshot),
                        usage=None,
                    ),
                )
            )
            # Now append this call's output to history for subsequent calls.
            history.extend(pending_reasoning)
            pending_reasoning.clear()
            text = _str(item.get("content"))
            if text:
                history.append(
                    _section(PromptSectionKind.MESSAGE, "assistant", "Assistant message", text)
                )
            for raw_tc in _items(item.get("tool_calls")):
                tc = _mapping(raw_tc)
                if tc is None:
                    continue
                name = _str(tc.get("name")) or "tool"
                call_id = _str(tc.get("id"))
                if call_id:
                    tool_titles[call_id] = name
                sent = {
                    key: tc[key] for key in ("id", "name", "arguments") if tc.get(key) is not None
                }
                history.append(
                    _section(PromptSectionKind.TOOL_CALL, "assistant", name, _json(sent))
                )
        elif itype == "tool_result":
            call_id = _str(item.get("tool_call_id")) or ""
            title = tool_titles.get(call_id) or "Tool"
            content = item.get("content")
            text = content if isinstance(content, str) else _json(content)
            history.append(_section(PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", text))
        elif itype == "backend_tool_call":
            kind = _mapping(item.get("kind")) or {}
            tool_type = _str(kind.get("tool_type")) or "backend_tool"
            history.append(
                _section(PromptSectionKind.TOOL_CALL, "assistant", tool_type, _json(kind))
            )

    turn_calls_raw = [call for c_turn, call in calls if c_turn == turn_index]
    if target.loops and len(turn_calls_raw) < len(target.loops):
        # chat_history.jsonl has not yet flushed all assistant messages for this turn.
        return None

    single_usage = (
        _turn_single_call_usage(usage_doc, turn_index) if len(turn_calls_raw) == 1 else None
    )
    sections_by_digest = {sec.digest: sec for sec in history}
    used_sections: dict[str, PromptSection] = {}
    out_calls: list[ModelCall] = []
    for call in turn_calls_raw:
        for digest in call.input:
            used_sections.setdefault(digest, sections_by_digest[digest])
        out_calls.append(
            call.model_copy(
                update={
                    "index": len(out_calls),
                    "usage": single_usage if single_usage is not None else call.usage,
                }
            )
        )

    unrecorded: list[PromptSectionKind] = []
    if not has_instructions:
        unrecorded.append(PromptSectionKind.INSTRUCTIONS)
    if not has_tools:
        unrecorded.append(PromptSectionKind.TOOLS)

    return TurnModelCallsCapture(
        turn_id=turn_id,
        calls=tuple(out_calls),
        sections=tuple(used_sections.values()),
        unrecorded=tuple(unrecorded),
    )


# --- polling wrapper ---------------------------------------------------------


def _unavailable(reason: str) -> TurnModelCallsReport:
    return TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason=reason)


def _read_dir(
    session_id: str,
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
    home: Path | None = None,
) -> tuple[Path | None, TurnModelCallsCapture | None]:
    session_dir = find_session_dir(session_id, home)
    if session_dir is None:
        return None, None
    events_path = session_dir / "events.jsonl"
    history_path = session_dir / "chat_history.jsonl"
    if not events_path.is_file() or not history_path.is_file():
        return session_dir, None
    events = parse_jsonl(events_path.read_text(encoding="utf-8"))
    chat_history = parse_jsonl(history_path.read_text(encoding="utf-8"))

    tool_definitions: list[Any] | None = None
    tools_path = session_dir / "tool_definitions.json"
    if tools_path.is_file():
        loaded = json.loads(tools_path.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            tool_definitions = loaded

    system_prompt: str | None = None
    sp_path = session_dir / "system_prompt.txt"
    if sp_path.is_file():
        system_prompt = sp_path.read_text(encoding="utf-8")

    usage_doc: dict[str, Any] | None = None
    usage_path = session_dir / "usage.json"
    if usage_path.is_file():
        with contextlib.suppress(ValueError, OSError):
            usage_doc = _mapping(json.loads(usage_path.read_text(encoding="utf-8")))

    if redaction_patterns:
        chat_history = cast(list[dict[str, Any]], redact_value(chat_history, redaction_patterns))
        if tool_definitions is not None:
            tool_definitions = cast(list[Any], redact_value(tool_definitions, redaction_patterns))
        if system_prompt is not None:
            system_prompt = redact(system_prompt, redaction_patterns)

    return session_dir, read_turn_model_calls(
        chat_history,
        events,
        turn_index=turn_index,
        turn_id=turn_id,
        tool_definitions=tool_definitions,
        system_prompt=system_prompt,
        usage_doc=usage_doc,
    )


async def await_turn_model_calls(
    *,
    session_id: str,
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
    home: Path | None = None,
) -> TurnModelCallsReport:
    """The model calls of an ended Grok turn, read from its session directory."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECONDS
    while True:
        try:
            session_dir, capture = await asyncio.to_thread(
                _read_dir, session_id, turn_index, turn_id, redaction_patterns, home
            )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning("grok session %s could not be read: %s", session_id, exc)
            return _unavailable("Grok's session record could not be read.")
        if capture is not None:
            return TurnModelCallsReport(status=TurnModelCallsStatus.RECORDED, capture=capture)
        if loop.time() >= deadline:
            if session_dir is None:
                return _unavailable("Grok's session record was not found.")
            return _unavailable("Grok's session record never showed the turn ending.")
        await asyncio.sleep(_POLL_SECONDS)
