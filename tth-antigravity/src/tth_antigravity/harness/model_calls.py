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
field 2). ``agy`` does not persist its base system prompt or tool declarations
in the conversation store, so those two section kinds are reported as
``unrecorded``.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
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

_UNRECORDED: tuple[PromptSectionKind, ...] = (
    PromptSectionKind.INSTRUCTIONS,
    PromptSectionKind.TOOLS,
)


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
    response_id: str | None
    usage: ModelCallUsage | None
    step_indices: tuple[int, ...]


@dataclass(slots=True)
class _Call:
    turn_index: int
    draft: CallDraft
    done: bool
    has_tool_calls: bool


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


def _parse_gen_metadata(rows: Sequence[bytes]) -> tuple[dict[str, _GenInfo], dict[int, _GenInfo]]:
    by_response: dict[str, _GenInfo] = {}
    by_step: dict[int, _GenInfo] = {}
    for blob in rows:
        if not blob:
            continue
        top = proto_fields(blob)
        f1 = first_bytes(top, 1)
        f2 = first_bytes(top, 2)
        step_indices = tuple(packed_varints(f2)) if f2 else ()
        model: str | None = None
        response_id: str | None = None
        usage: ModelCallUsage | None = None
        if f1:
            inner = proto_fields(f1)
            model = first_str(inner, 19)
            response_id, usage = _parse_usage(first_bytes(inner, 4))
        info = _GenInfo(
            model=model,
            response_id=response_id,
            usage=usage,
            step_indices=step_indices,
        )
        if response_id:
            by_response[response_id] = info
        for step_idx in step_indices:
            by_step[step_idx] = info
    return by_response, by_step


def _format_tool_call(call_id: str | None, name: str, raw_args: str | None) -> str:
    parsed_args: Any = raw_args
    if raw_args is not None:
        with contextlib.suppress(ValueError):
            parsed_args = json.loads(raw_args)
    payload: dict[str, Any] = {"name": name}
    if call_id:
        payload["call_id"] = call_id
    if parsed_args is not None:
        payload["arguments"] = parsed_args
    return to_json(payload)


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
    by_response, by_step = _parse_gen_metadata(gen_metadata_rows)

    history: list[SectionEntry] = []
    calls: list[_Call] = []
    tool_titles: dict[str, str] = {}
    current_turn = -1

    for idx, step_type, status, meta_blob, payload_blob in steps:
        meta_fields = proto_fields(meta_blob) if meta_blob else []
        payload_fields = proto_fields(payload_blob) if payload_blob else []
        created_at = proto_timestamp(first_bytes(meta_fields, 1))

        if step_type == _STEP_USER_INPUT:
            current_turn += 1
            text: str | None = None
            f19 = first_bytes(payload_fields, 19)
            if f19:
                f19_fields = proto_fields(f19)
                text = first_str(f19_fields, 2)
                if text is None:
                    f3 = first_bytes(f19_fields, 3)
                    if f3:
                        text = first_str(proto_fields(f3), 1)
            if text is not None:
                history.append(
                    SectionEntry(
                        section=make_section(
                            PromptSectionKind.MESSAGE, "user", "User message", text
                        ),
                        recorded_at=created_at,
                    )
                )
        elif step_type == _STEP_SYSTEM_MESSAGE:
            f114 = first_bytes(payload_fields, 114)
            text = first_str(proto_fields(f114), 1) if f114 else None
            if text:
                history.append(
                    SectionEntry(
                        section=make_section(
                            PromptSectionKind.MESSAGE, "system", "System message", text
                        ),
                        recorded_at=created_at,
                    )
                )
        elif step_type == _STEP_PLANNER_RESPONSE:
            resp_id, usage = _parse_usage(first_bytes(meta_fields, 9))
            completed_at = (
                proto_timestamp(first_bytes(meta_fields, 8))
                or proto_timestamp(first_bytes(meta_fields, 7))
                or proto_timestamp(first_bytes(meta_fields, 6))
            )
            f20 = first_bytes(payload_fields, 20)
            f20_fields: list[ProtoField] = proto_fields(f20) if f20 else []
            if not resp_id:
                resp_id = first_str(f20_fields, 6) or first_str(f20_fields, 15)
            gen = (by_response.get(resp_id) if resp_id else None) or by_step.get(idx)
            if usage is None and gen is not None:
                usage = gen.usage
            model = gen.model if gen is not None else None
            tool_call_blobs = all_bytes(f20_fields, 7)

            calls.append(
                _Call(
                    turn_index=current_turn,
                    draft=CallDraft(
                        input=tuple(history),
                        model=model,
                        response_id=resp_id,
                        sent_at=created_at,
                        completed_at=completed_at,
                        usage=usage,
                    ),
                    done=(status == _STATUS_DONE),
                    has_tool_calls=bool(tool_call_blobs),
                )
            )

            out_at = completed_at or created_at
            thinking = first_str(f20_fields, 3)
            if thinking and thinking.strip():
                history.append(
                    SectionEntry(
                        section=make_section(
                            PromptSectionKind.REASONING, "assistant", "Reasoning", thinking
                        ),
                        recorded_at=out_at,
                    )
                )
            reply = first_str(f20_fields, 1) or first_str(f20_fields, 8)
            if reply:
                history.append(
                    SectionEntry(
                        section=make_section(
                            PromptSectionKind.MESSAGE, "assistant", "Assistant message", reply
                        ),
                        recorded_at=out_at,
                    )
                )
            for tc_blob in tool_call_blobs:
                tc_fields = proto_fields(tc_blob)
                call_id = first_str(tc_fields, 1)
                name = first_str(tc_fields, 2) or "tool"
                raw_args = first_str(tc_fields, 3)
                if call_id:
                    tool_titles[call_id] = name
                history.append(
                    SectionEntry(
                        section=make_section(
                            PromptSectionKind.TOOL_CALL,
                            "assistant",
                            name,
                            _format_tool_call(call_id, name, raw_args),
                        ),
                        recorded_at=out_at,
                    )
                )
        elif step_type == _STEP_TOOL_EXECUTION:
            call_id = None
            tool_name = None
            f4 = first_bytes(meta_fields, 4)
            if f4:
                f4_fields = proto_fields(f4)
                call_id = first_str(f4_fields, 1)
                tool_name = first_str(f4_fields, 2)
            title = tool_name or (tool_titles.get(call_id) if call_id else None) or "Tool"
            output_text: str | None = None
            f140 = first_bytes(payload_fields, 140)
            if f140:
                f2 = first_bytes(proto_fields(f140), 2)
                if f2:
                    output_text = first_str(proto_fields(f2), 1)
            if output_text is not None:
                done_at = (
                    proto_timestamp(first_bytes(meta_fields, 8))
                    or proto_timestamp(first_bytes(meta_fields, 7))
                    or created_at
                )
                history.append(
                    SectionEntry(
                        section=make_section(
                            PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", output_text
                        ),
                        recorded_at=done_at,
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
        unrecorded=_UNRECORDED,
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
