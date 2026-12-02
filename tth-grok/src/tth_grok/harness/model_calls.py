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
  ``loop_started`` (per-turn model call spans giving ``sent_at``),
  ``tool_started`` / ``turn_ended``.
- ``usage.json``: per-turn totals; attached when a turn made a single model
  call (per-call usage is not split synthetically on multi-call turns).
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from tth_types.model_calls import (
    ModelCallUsage,
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
)

from tth_grok.shared.model_calls import (
    POLL_SECONDS,
    WAIT_SECONDS,
    CallDraft,
    SectionEntry,
    as_int,
    as_list,
    as_mapping,
    as_str,
    build_capture,
    make_section,
    message_title,
    parse_iso_timestamp,
    parse_jsonl,
    poll_turn_model_calls,
    to_json,
)

__all__ = [
    "await_turn_model_calls",
    "count_turns",
    "find_session_dir",
    "grok_home",
    "parse_jsonl",
    "read_turn_model_calls",
]

_WAIT_SECONDS = WAIT_SECONDS
_POLL_SECONDS = POLL_SECONDS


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


def count_turns(session_id: str, home: Path | None = None) -> int:
    """How many turns ``session_id``'s ``events.jsonl`` already started; 0 if absent."""
    session_dir = find_session_dir(session_id, home)
    if session_dir is None:
        return 0
    events_path = session_dir / "events.jsonl"
    if not events_path.is_file():
        return 0
    try:
        events = parse_jsonl(events_path.read_text(encoding="utf-8"), label="grok events")
    except (OSError, ValueError):
        return 0
    return sum(1 for ev in events if ev.get("type") == "turn_started")


# --- content helpers ---------------------------------------------------------


def _user_texts(content: object) -> list[str]:
    if isinstance(content, str):
        return [content] if content else []
    texts: list[str] = []
    for raw in as_list(content):
        if isinstance(raw, str) and raw:
            texts.append(raw)
        elif (part := as_mapping(raw)) is not None:
            text = as_str(part.get("text"))
            if text:
                texts.append(text)
            elif "image" in (as_str(part.get("type")) or ""):
                texts.append("[image]")
            else:
                texts.append(to_json(part))
    return texts


def _is_turn_user_entry(item: Mapping[str, Any], texts: list[str]) -> bool:
    if not texts:
        return False
    if item.get("synthetic_reason"):
        return False
    return not texts[0].lstrip().startswith(("<user_info>", "<system-reminder>"))


def _reasoning_text(entry: Mapping[str, Any]) -> str:
    texts = [
        text
        for raw in as_list(entry.get("summary"))
        if (part := as_mapping(raw)) is not None and (text := as_str(part.get("text")))
    ]
    if texts:
        return "\n\n".join(texts)
    encrypted = as_str(entry.get("encrypted_content"))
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
        at = parse_iso_timestamp(ev.get("ts"))
        if etype == "turn_started":
            _close_loop(at)
            raw_num = as_int(ev.get("turn_number"))
            turn_num = raw_num if raw_num is not None else len(turns)
            current = _TurnEvents(
                turn_number=turn_num,
                model_id=as_str(ev.get("model_id")),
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
    turns = [m for raw in as_list(usage_doc.get("turns")) if (m := as_mapping(raw)) is not None]
    has_numbers = any(as_int(item.get("turnNumber")) is not None for item in turns)
    entry: dict[str, Any] | None = None
    if has_numbers:
        entry = next(
            (item for item in turns if as_int(item.get("turnNumber")) == turn_index + 1), None
        )
    elif 0 <= turn_index < len(turns):
        entry = turns[turn_index]
    if entry is None or as_int(entry.get("modelCalls")) != 1:
        return None
    input_tokens = as_int(entry.get("inputTokens"))
    cached = as_int(entry.get("cachedReadTokens"))
    output_tokens = as_int(entry.get("outputTokens"))
    reasoning = as_int(entry.get("reasoningTokens"))
    total_tokens = as_int(entry.get("totalTokens"))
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
    redaction_patterns: tuple[str, ...] = (),
) -> TurnModelCallsCapture | None:
    """The model calls of 0-based turn ``turn_index`` in a Grok session directory;
    None while ``events.jsonl`` does not yet show that turn ending."""
    turns = _parse_events(events)
    target = turns.get(turn_index)
    if target is None or not target.ended:
        return None

    history: list[SectionEntry] = []
    has_instructions = False
    has_tools = False
    if tool_definitions:
        has_tools = True
        history.append(
            SectionEntry(
                make_section(PromptSectionKind.TOOLS, None, "Tools", to_json(tool_definitions))
            )
        )

    chat_list = [dict(item) for item in chat_history]
    if system_prompt and not any(item.get("type") == "system" for item in chat_list):
        has_instructions = True
        history.insert(
            0,
            SectionEntry(
                make_section(
                    PromptSectionKind.INSTRUCTIONS, "system", "Base instructions", system_prompt
                )
            ),
        )

    tool_titles: dict[str, str] = {}
    pending_reasoning: list[SectionEntry] = []
    calls: list[tuple[int, CallDraft]] = []
    chat_turn = -1
    turn_loop_idx = 0

    for item in chat_list:
        itype = item.get("type")
        if itype == "system":
            text = as_str(item.get("content")) or ""
            if text:
                has_instructions = True
                history.append(
                    SectionEntry(
                        make_section(
                            PromptSectionKind.INSTRUCTIONS, "system", "Base instructions", text
                        )
                    )
                )
        elif itype == "user":
            texts = _user_texts(item.get("content"))
            if _is_turn_user_entry(item, texts):
                chat_turn += 1
                turn_loop_idx = 0
            for text in texts:
                title = message_title("user", text, user_query_tag=True)
                history.append(
                    SectionEntry(make_section(PromptSectionKind.MESSAGE, "user", title, text))
                )
        elif itype == "reasoning":
            # Reasoning precedes its assistant record in chat_history.jsonl, so hold it
            # until after the call snapshot is taken.
            pending_reasoning.append(
                SectionEntry(
                    make_section(
                        PromptSectionKind.REASONING, "assistant", "Reasoning", _reasoning_text(item)
                    )
                )
            )
        elif itype == "assistant":
            call_turn = max(chat_turn, 0)
            turn_events = turns.get(call_turn)
            loop_span = (
                turn_events.loops[turn_loop_idx]
                if turn_events is not None and turn_loop_idx < len(turn_events.loops)
                else None
            )
            turn_loop_idx += 1
            model = (
                as_str(item.get("model_id"))
                or (loop_span.model_id if loop_span else None)
                or (turn_events.model_id if turn_events else None)
            )
            calls.append(
                (
                    call_turn,
                    CallDraft(
                        input=tuple(history),
                        model=model,
                        sent_at=loop_span.sent_at if loop_span else None,
                        completed_at=loop_span.completed_at if loop_span else None,
                    ),
                )
            )
            history.extend(pending_reasoning)
            pending_reasoning.clear()
            text = as_str(item.get("content"))
            if text:
                history.append(
                    SectionEntry(
                        make_section(
                            PromptSectionKind.MESSAGE, "assistant", "Assistant message", text
                        )
                    )
                )
            for raw_tc in as_list(item.get("tool_calls")):
                tc = as_mapping(raw_tc)
                if tc is None:
                    continue
                name = as_str(tc.get("name")) or "tool"
                call_id = as_str(tc.get("id"))
                if call_id:
                    tool_titles[call_id] = name
                sent = {
                    key: tc[key] for key in ("id", "name", "arguments") if tc.get(key) is not None
                }
                history.append(
                    SectionEntry(
                        make_section(PromptSectionKind.TOOL_CALL, "assistant", name, to_json(sent))
                    )
                )
        elif itype == "tool_result":
            call_id = as_str(item.get("tool_call_id")) or ""
            title = tool_titles.get(call_id) or "Tool"
            content = item.get("content")
            text = content if isinstance(content, str) else to_json(content)
            history.append(
                SectionEntry(
                    make_section(PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", text)
                )
            )
        elif itype == "backend_tool_call":
            kind = as_mapping(item.get("kind")) or {}
            tool_type = as_str(kind.get("tool_type")) or "backend_tool"
            history.append(
                SectionEntry(
                    make_section(PromptSectionKind.TOOL_CALL, "assistant", tool_type, to_json(kind))
                )
            )

    turn_drafts = [draft for c_turn, draft in calls if c_turn == turn_index]
    if target.loops and len(turn_drafts) < len(target.loops):
        return None

    if len(turn_drafts) == 1:
        single_usage = _turn_single_call_usage(usage_doc, turn_index)
        if single_usage is not None:
            turn_drafts[0].usage = single_usage

    unrecorded: list[PromptSectionKind] = []
    if not has_instructions:
        unrecorded.append(PromptSectionKind.INSTRUCTIONS)
    if not has_tools:
        unrecorded.append(PromptSectionKind.TOOLS)

    return build_capture(
        turn_id,
        turn_drafts,
        unrecorded=tuple(unrecorded),
        redaction_patterns=redaction_patterns,
    )


# --- directory reader & polling wrapper --------------------------------------


def _read_dir(
    session_id: str,
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
    home: Path | None = None,
) -> tuple[bool, TurnModelCallsCapture | None]:
    session_dir = find_session_dir(session_id, home)
    if session_dir is None:
        return False, None
    events_path = session_dir / "events.jsonl"
    history_path = session_dir / "chat_history.jsonl"
    if not events_path.is_file() or not history_path.is_file():
        return True, None
    events = parse_jsonl(events_path.read_text(encoding="utf-8"), label="grok events")
    chat_history = parse_jsonl(history_path.read_text(encoding="utf-8"), label="grok chat")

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
            usage_doc = as_mapping(json.loads(usage_path.read_text(encoding="utf-8")))

    return True, read_turn_model_calls(
        chat_history,
        events,
        turn_index=turn_index,
        turn_id=turn_id,
        tool_definitions=tool_definitions,
        system_prompt=system_prompt,
        usage_doc=usage_doc,
        redaction_patterns=redaction_patterns,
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
    return await poll_turn_model_calls(
        lambda: _read_dir(session_id, turn_index, turn_id, redaction_patterns, home),
        label="Grok",
        session_id=session_id,
        wait_seconds=_WAIT_SECONDS,
        poll_seconds=_POLL_SECONDS,
    )
