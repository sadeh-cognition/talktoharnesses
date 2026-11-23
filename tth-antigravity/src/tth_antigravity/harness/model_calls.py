"""A turn's model calls, read back from Antigravity's conversation SQLite store.

``agy`` records every conversation in
``$ANTIGRAVITY_HOME/conversations/<session_id>.db`` (default
``~/.gemini/antigravity-cli/conversations/<session_id>.db``).

Its ``steps`` table stores each step in order as a protobuf payload:
- ``step_type=14`` (``USER_INPUT``): a user prompt (each starts one turn).
- ``step_type=15`` (``PLANNER_RESPONSE``): one model call's response, with
  request/completion timestamps and token usage in ``metadata`` and thinking,
  reply text and tool calls in ``step_payload`` field 20.
- ``step_type=101`` (``SYSTEM_MESSAGE``): an injected system reminder.
- ``step_type=132`` (``GENERIC``): a tool execution, with the call in
  ``metadata`` field 4 and output text in ``step_payload`` field 140.

Its ``gen_metadata`` table carries each model call's model name (field 1.19),
response id and usage (field 1.4), and covered step indices (packed varints in
field 2). Antigravity clears the large prompt fields on older ``gen_metadata``
rows and keeps the complete request snapshot on the latest row: named system
prompt sections (field 1.16, or full system instructions in field 1.1), tool
declarations (field 1.8), and the exact wrapped conversation messages keyed by
step index (field 1.2, step index in field 18). When those fields are present,
all prompt sections are captured (``unrecorded=()``); otherwise missing
instructions or tools are reported in ``unrecorded``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from collections.abc import Callable, Sequence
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
from tth_types.usage import input_with_cache_reads

from tth_antigravity.shared.model_calls import (
    POLL_SECONDS,
    WAIT_SECONDS,
    CallDraft,
    SectionEntry,
    build_capture,
    make_section,
    poll_turn_model_calls,
    to_json,
)
from tth_antigravity.shared.protobuf import (
    ProtoField,
    all_bytes,
    first_bytes,
    first_int,
    first_str,
    packed_varints,
    proto_fields,
    proto_timestamp,
)

__all__ = [
    "antigravity_home",
    "await_turn_model_calls",
    "conversation_db",
    "count_turns",
    "read_turn_model_calls",
]

_WAIT_SECONDS = WAIT_SECONDS
_POLL_SECONDS = POLL_SECONDS

_STEP_USER_INPUT = 14
_STEP_PLANNER_RESPONSE = 15
_STEP_SYSTEM_MESSAGE = 101
_STEP_TOOL_EXECUTION = 132
_STATUS_DONE = 3

_ROLE_USER = 1
_ROLE_TOOL = 4
_WRAPPED_MESSAGE_ROLES = frozenset({_ROLE_USER, _ROLE_TOOL})
_CONTEXT_SUMMARY_PREFIX = "<CONTEXT_SUMMARY>"
_SYSTEM_MESSAGE_BLOCK_RE = re.compile(r"<SYSTEM_MESSAGE>(.*?)</SYSTEM_MESSAGE>", re.DOTALL)
_TITLE_ACRONYMS = frozenset({"mcp", "api", "cli", "ui", "llm"})


# --- paths -------------------------------------------------------------------


def antigravity_home() -> Path:
    """Where agy keeps its state: ``$ANTIGRAVITY_HOME``, else ``~/.gemini/antigravity-cli``."""
    configured = os.environ.get("ANTIGRAVITY_HOME")
    return Path(configured) if configured else Path.home() / ".gemini" / "antigravity-cli"


def conversation_db(session_id: str, home: Path | None = None) -> Path:
    """The SQLite store of ``session_id``."""
    return (home or antigravity_home()) / "conversations" / f"{session_id}.db"


def count_turns(session_id: str, home: Path | None = None) -> int:
    """How many user-input turns ``session_id``'s store already holds; 0 if absent."""
    path = conversation_db(session_id, home)
    if not path.is_file():
        return 0
    try:
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as con:
            row = con.execute(
                "SELECT count(*) FROM steps WHERE step_type = ?", (_STEP_USER_INPUT,)
            ).fetchone()
            return int(row[0]) if row and isinstance(row[0], int) else 0
    except sqlite3.Error:
        return 0


# --- domain extraction -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _GenInfo:
    model: str | None
    usage: ModelCallUsage | None
    instructions: tuple[SectionEntry, ...]
    tools: SectionEntry | None


@dataclass(frozen=True, slots=True)
class _ResolvedCall:
    model: str | None
    usage: ModelCallUsage | None
    prefix: tuple[SectionEntry, ...]


@dataclass(frozen=True, slots=True)
class _GenMetadataIndex:
    by_response: dict[str, _GenInfo]
    by_step: dict[int, _GenInfo]
    fallback_instructions: tuple[SectionEntry, ...]
    fallback_tools: SectionEntry | None
    wrapped_messages: dict[tuple[int, int], str]

    def resolve_call(self, response_id: str | None, step_idx: int) -> _ResolvedCall:
        gen = (self.by_response.get(response_id) if response_id else None) or self.by_step.get(
            step_idx
        )
        instructions = (
            gen.instructions
            if (gen is not None and gen.instructions)
            else self.fallback_instructions
        )
        tools = gen.tools if (gen is not None and gen.tools is not None) else self.fallback_tools
        prefix = (*instructions, tools) if tools is not None else instructions
        return _ResolvedCall(
            model=gen.model if gen is not None else None,
            usage=gen.usage if gen is not None else None,
            prefix=prefix,
        )

    def wrapped_text(self, step_idx: int, role: int) -> str | None:
        return self.wrapped_messages.get((step_idx, role))

    @property
    def unrecorded(self) -> tuple[PromptSectionKind, ...]:
        missing: list[PromptSectionKind] = []
        if not self.fallback_instructions:
            missing.append(PromptSectionKind.INSTRUCTIONS)
        if self.fallback_tools is None:
            missing.append(PromptSectionKind.TOOLS)
        return tuple(missing)


@dataclass(slots=True)
class _Call:
    turn_index: int
    draft: CallDraft
    done: bool
    has_tool_calls: bool


def _entry(
    kind: PromptSectionKind,
    role: str | None,
    title: str,
    text: str,
    recorded_at: datetime | None = None,
) -> SectionEntry:
    return SectionEntry(make_section(kind, role, title, text), recorded_at=recorded_at)


def _subfields(fields: list[ProtoField], number: int) -> list[ProtoField]:
    blob = first_bytes(fields, number)
    return proto_fields(blob) if blob else []


def _maybe_json(raw: str) -> Any:
    with contextlib.suppress(ValueError):
        return json.loads(raw)
    return raw


def _instruction_title(name: str) -> str:
    cleaned = name.strip().replace("_", " ").replace("-", " ")
    if not cleaned:
        return "System instructions"
    words = [w.upper() if w.lower() in _TITLE_ACRONYMS else w for w in cleaned.split()]
    words[0] = words[0][:1].upper() + words[0][1:]
    return " ".join(words)


def _parse_instruction_sections(inner: list[ProtoField]) -> tuple[SectionEntry, ...]:
    sections: list[SectionEntry] = []
    for sec_blob in all_bytes(inner, 16):
        sec_fields = proto_fields(sec_blob)
        text = first_str(sec_fields, 2)
        if not text:
            continue
        name = first_str(sec_fields, 1) or ""
        sections.append(
            _entry(PromptSectionKind.INSTRUCTIONS, "system", _instruction_title(name), text)
        )
    if sections:
        return tuple(sections)
    full_system = first_str(inner, 1)
    if full_system:
        return (
            _entry(PromptSectionKind.INSTRUCTIONS, "system", "System instructions", full_system),
        )
    return ()


def _parse_tools_section(inner: list[ProtoField]) -> SectionEntry | None:
    tool_blobs = all_bytes(inner, 8)
    if not tool_blobs:
        return None
    tools: list[dict[str, Any]] = []
    for tool_blob in tool_blobs:
        tf = proto_fields(tool_blob)
        name = first_str(tf, 1)
        if not name:
            continue
        entry: dict[str, Any] = {"name": name}
        description = first_str(tf, 2)
        if description:
            entry["description"] = description
        raw_schema = first_str(tf, 3)
        if raw_schema:
            entry["parameters"] = _maybe_json(raw_schema)
        tools.append(entry)
    if not tools:
        return None
    return _entry(PromptSectionKind.TOOLS, None, "Tools", to_json(tools))


def _parse_gen_messages(inner: list[ProtoField]) -> dict[tuple[int, int], str]:
    messages: dict[tuple[int, int], str] = {}
    for msg_pos, msg_blob in enumerate(all_bytes(inner, 2)):
        mf = proto_fields(msg_blob)
        role = first_int(mf, 2)
        text = first_str(mf, 3)
        if role not in _WRAPPED_MESSAGE_ROLES or not text:
            continue
        raw_step_idx = first_int(mf, 18)
        if raw_step_idx is None:
            # Proto3 omits step_idx=0 on the wire, so only the opening user
            # message maps to step 0; later field-18-less messages are synthetic.
            if msg_pos != 0 or role != _ROLE_USER:
                continue
            step_idx = 0
        else:
            step_idx = raw_step_idx
        if (
            role == _ROLE_USER
            and step_idx == 0
            and text.lstrip().startswith(_CONTEXT_SUMMARY_PREFIX)
        ):
            continue
        messages[(step_idx, role)] = text
    return messages


def _parse_usage(blob: bytes | None) -> tuple[str | None, ModelCallUsage | None]:
    if not blob:
        return None, None
    fields = proto_fields(blob)
    fresh_input = first_int(fields, 2)
    output_tokens = first_int(fields, 3)
    cached_input = first_int(fields, 5)
    response_id = first_str(fields, 7)
    reasoning_tokens = first_int(fields, 9)
    input_tokens = input_with_cache_reads(fresh_input, cached_input)
    if all(v is None for v in (input_tokens, cached_input, output_tokens, reasoning_tokens)):
        return response_id, None
    return (
        response_id,
        ModelCallUsage(
            input_tokens=input_tokens,
            cached_input_tokens=cached_input,
            output_tokens=output_tokens,
            reasoning_output_tokens=reasoning_tokens,
        ),
    )


def _parse_gen_metadata(rows: Sequence[bytes]) -> _GenMetadataIndex:
    by_response: dict[str, _GenInfo] = {}
    by_step: dict[int, _GenInfo] = {}
    fallback_instructions: tuple[SectionEntry, ...] = ()
    fallback_tools: SectionEntry | None = None
    wrapped_messages: dict[tuple[int, int], str] = {}
    for blob in rows:
        if not blob:
            continue
        top = proto_fields(blob)
        inner = _subfields(top, 1)
        if not inner:
            continue
        f2 = first_bytes(top, 2)
        step_indices = tuple(packed_varints(f2)) if f2 else ()
        model = first_str(inner, 19)
        response_id, usage = _parse_usage(first_bytes(inner, 4))
        instructions = _parse_instruction_sections(inner)
        tools = _parse_tools_section(inner)
        if instructions:
            fallback_instructions = instructions
        if tools is not None:
            fallback_tools = tools
        wrapped_messages.update(_parse_gen_messages(inner))
        info = _GenInfo(
            model=model,
            usage=usage,
            instructions=instructions,
            tools=tools,
        )
        if response_id:
            by_response[response_id] = info
        for step_idx in step_indices:
            by_step[step_idx] = info
    return _GenMetadataIndex(
        by_response=by_response,
        by_step=by_step,
        fallback_instructions=fallback_instructions,
        fallback_tools=fallback_tools,
        wrapped_messages=wrapped_messages,
    )


def _format_tool_call(call_id: str | None, name: str, raw_args: str | None) -> str:
    payload: dict[str, Any] = {"name": name}
    if call_id:
        payload["call_id"] = call_id
    if raw_args is not None:
        payload["arguments"] = _maybe_json(raw_args)
    return to_json(payload)


def _user_step_text(payload_fields: list[ProtoField]) -> str | None:
    f19 = _subfields(payload_fields, 19)
    text = first_str(f19, 2)
    return text if text is not None else first_str(_subfields(f19, 3), 1)


def _tool_step_output(payload_fields: list[ProtoField]) -> str | None:
    return first_str(_subfields(_subfields(payload_fields, 140), 2), 1)


def _append_planner_outputs(
    history: list[SectionEntry],
    tool_titles: dict[str, str],
    f20_fields: list[ProtoField],
    tool_call_blobs: list[bytes],
    out_at: datetime | None,
) -> None:
    thinking = first_str(f20_fields, 3)
    if thinking and thinking.strip():
        history.append(
            _entry(PromptSectionKind.REASONING, "assistant", "Reasoning", thinking, out_at)
        )
    reply = first_str(f20_fields, 1) or first_str(f20_fields, 8)
    if reply:
        history.append(
            _entry(PromptSectionKind.MESSAGE, "assistant", "Assistant message", reply, out_at)
        )
    for tc_blob in tool_call_blobs:
        tc_fields = proto_fields(tc_blob)
        call_id = first_str(tc_fields, 1)
        name = first_str(tc_fields, 2) or "tool"
        raw_args = first_str(tc_fields, 3)
        if call_id:
            tool_titles[call_id] = name
        history.append(
            _entry(
                PromptSectionKind.TOOL_CALL,
                "assistant",
                name,
                _format_tool_call(call_id, name, raw_args),
                out_at,
            )
        )


def read_turn_model_calls(
    steps: Sequence[tuple[int, int, int, bytes | None, bytes | None]],
    gen_metadata_rows: Sequence[bytes],
    *,
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
) -> TurnModelCallsCapture | None:
    """The model calls of 0-based turn ``turn_index`` in an agy conversation store;
    None while the store does not yet show that turn completing."""
    gen_index = _parse_gen_metadata(gen_metadata_rows)

    history: list[SectionEntry] = []
    calls: list[_Call] = []
    tool_titles: dict[str, str] = {}
    embedded_system_blocks: list[str] = []
    current_turn = -1

    def _resolve_wrapped(
        step_idx: int,
        role: int,
        fields: list[ProtoField],
        fallback: Callable[[list[ProtoField]], str | None],
    ) -> str | None:
        wrapped = gen_index.wrapped_text(step_idx, role)
        if wrapped is None:
            return fallback(fields)
        embedded_system_blocks.extend(_SYSTEM_MESSAGE_BLOCK_RE.findall(wrapped))
        return wrapped

    for idx, step_type, status, meta_blob, payload_blob in steps:
        meta_fields = proto_fields(meta_blob) if meta_blob else []
        payload_fields = proto_fields(payload_blob) if payload_blob else []
        created_at = proto_timestamp(first_bytes(meta_fields, 1))

        if step_type == _STEP_USER_INPUT:
            current_turn += 1
            text = _resolve_wrapped(idx, _ROLE_USER, payload_fields, _user_step_text)
            if text is not None:
                history.append(
                    _entry(PromptSectionKind.MESSAGE, "user", "User message", text, created_at)
                )
        elif step_type == _STEP_SYSTEM_MESSAGE:
            text = first_str(_subfields(payload_fields, 114), 1)
            # When gen_metadata carries wrapped messages, agy already embeds
            # injected SYSTEM_MESSAGE blocks inside the preceding tool/user message.
            stripped = text.strip() if text else ""
            already_embedded = bool(
                stripped and any(stripped in block for block in embedded_system_blocks)
            )
            if text and not already_embedded:
                history.append(
                    _entry(PromptSectionKind.MESSAGE, "system", "System message", text, created_at)
                )
        elif step_type == _STEP_PLANNER_RESPONSE:
            resp_id, usage = _parse_usage(first_bytes(meta_fields, 9))
            completed_at = (
                proto_timestamp(first_bytes(meta_fields, 8))
                or proto_timestamp(first_bytes(meta_fields, 7))
                or proto_timestamp(first_bytes(meta_fields, 6))
            )
            f20_fields = _subfields(payload_fields, 20)
            if not resp_id:
                resp_id = first_str(f20_fields, 6) or first_str(f20_fields, 15)
            resolved = gen_index.resolve_call(resp_id, idx)
            tool_call_blobs = all_bytes(f20_fields, 7)

            calls.append(
                _Call(
                    turn_index=current_turn,
                    draft=CallDraft(
                        input=(*resolved.prefix, *history),
                        model=resolved.model,
                        response_id=resp_id,
                        sent_at=created_at,
                        completed_at=completed_at,
                        usage=usage if usage is not None else resolved.usage,
                    ),
                    done=(status == _STATUS_DONE),
                    has_tool_calls=bool(tool_call_blobs),
                )
            )
            embedded_system_blocks.clear()
            _append_planner_outputs(
                history, tool_titles, f20_fields, tool_call_blobs, completed_at or created_at
            )
        elif step_type == _STEP_TOOL_EXECUTION:
            f4_fields = _subfields(meta_fields, 4)
            call_id = first_str(f4_fields, 1)
            tool_name = first_str(f4_fields, 2)
            title = tool_name or (tool_titles.get(call_id) if call_id else None) or "Tool"
            output_text = _resolve_wrapped(idx, _ROLE_TOOL, payload_fields, _tool_step_output)
            if output_text is not None:
                done_at = (
                    proto_timestamp(first_bytes(meta_fields, 8))
                    or proto_timestamp(first_bytes(meta_fields, 7))
                    or created_at
                )
                history.append(
                    _entry(
                        PromptSectionKind.TOOL_OUTPUT,
                        "tool",
                        f"{title} output",
                        output_text,
                        done_at,
                    )
                )

    if current_turn < turn_index:
        return None
    turn_calls = [call for call in calls if call.turn_index == turn_index]
    if not turn_calls:
        return None
    if current_turn == turn_index and (
        not all(call.done for call in turn_calls) or turn_calls[-1].has_tool_calls
    ):
        return None

    return build_capture(
        turn_id,
        [call.draft for call in turn_calls],
        unrecorded=gen_index.unrecorded,
        redaction_patterns=redaction_patterns,
    )


# --- SQLite reader & polling wrapper -----------------------------------------


def _read_db(
    session_id: str,
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
    home: Path | None = None,
) -> tuple[bool, TurnModelCallsCapture | None]:
    path = conversation_db(session_id, home)
    if not path.is_file():
        return False, None
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as con:
        steps = [
            (int(idx), int(st), int(stat), meta, payload)
            for idx, st, stat, meta, payload in con.execute(
                "SELECT idx, step_type, status, metadata, step_payload FROM steps ORDER BY idx"
            ).fetchall()
        ]
        gen_rows = [
            bytes(data)
            for (data,) in con.execute("SELECT data FROM gen_metadata ORDER BY idx").fetchall()
            if data is not None
        ]
    return True, read_turn_model_calls(
        steps,
        gen_rows,
        turn_index=turn_index,
        turn_id=turn_id,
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
    """The model calls of an ended Antigravity turn, read from its SQLite store."""
    return await poll_turn_model_calls(
        lambda: _read_db(session_id, turn_index, turn_id, redaction_patterns, home),
        label="Antigravity",
        session_id=session_id,
        read_errors=(OSError, ValueError, TypeError, KeyError, sqlite3.Error),
        wait_seconds=_WAIT_SECONDS,
        poll_seconds=_POLL_SECONDS,
    )
