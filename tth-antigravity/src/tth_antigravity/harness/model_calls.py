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

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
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
from tth_types.usage import input_with_cache_reads

from tth_antigravity.shared.redaction import redact, redact_value

__all__ = [
    "antigravity_home",
    "await_turn_model_calls",
    "conversation_db",
    "count_turns",
    "read_turn_model_calls",
]

logger = logging.getLogger(__name__)

_WAIT_SECONDS = 3.0
_POLL_SECONDS = 0.25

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


# --- minimal protobuf wire reader --------------------------------------------


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    length = len(data)
    while pos < length:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not (byte & 0x80):
            return value, pos
        if shift > 70:
            break
    msg = "truncated protobuf varint"
    raise ValueError(msg)


def _proto_fields(data: bytes) -> list[tuple[int, int, int | bytes]]:
    """Decode top-level protobuf fields as ``(field_number, wire_type, value)``."""
    fields: list[tuple[int, int, int | bytes]] = []
    pos = 0
    length = len(data)
    while pos < length:
        key, pos = _read_varint(data, pos)
        field_num = key >> 3
        wire = key & 7
        if field_num == 0:
            break
        if wire == 0:
            val, pos = _read_varint(data, pos)
            fields.append((field_num, wire, val))
        elif wire == 1:
            if pos + 8 > length:
                break
            fields.append((field_num, wire, int.from_bytes(data[pos : pos + 8], "little")))
            pos += 8
        elif wire == 5:
            if pos + 4 > length:
                break
            fields.append((field_num, wire, int.from_bytes(data[pos : pos + 4], "little")))
            pos += 4
        elif wire == 2:
            size, pos = _read_varint(data, pos)
            if pos + size > length:
                break
            fields.append((field_num, wire, data[pos : pos + size]))
            pos += size
        else:
            break
    return fields


def _first_bytes(fields: list[tuple[int, int, int | bytes]], number: int) -> bytes | None:
    for fnum, wire, val in fields:
        if fnum == number and wire == 2 and isinstance(val, bytes):
            return val
    return None


def _all_bytes(fields: list[tuple[int, int, int | bytes]], number: int) -> list[bytes]:
    return [
        val for fnum, wire, val in fields if fnum == number and wire == 2 and isinstance(val, bytes)
    ]


def _first_int(fields: list[tuple[int, int, int | bytes]], number: int) -> int | None:
    for fnum, wire, val in fields:
        if fnum == number and wire == 0 and isinstance(val, int):
            return val
    return None


def _first_str(fields: list[tuple[int, int, int | bytes]], number: int) -> str | None:
    raw = _first_bytes(fields, number)
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _packed_varints(data: bytes) -> list[int]:
    values: list[int] = []
    pos = 0
    length = len(data)
    while pos < length:
        try:
            val, pos = _read_varint(data, pos)
        except ValueError:
            break
        values.append(val)
    return values


def _proto_timestamp(blob: bytes | None) -> datetime | None:
    if not blob:
        return None
    try:
        fields = _proto_fields(blob)
    except ValueError:
        return None
    seconds = _first_int(fields, 1)
    if seconds is None or seconds <= 0:
        return None
    nanos = _first_int(fields, 2) or 0
    with contextlib.suppress(OverflowError, OSError, ValueError):
        return datetime.fromtimestamp(seconds + nanos / 1_000_000_000, tz=UTC)
    return None


# --- domain extraction -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _GenInfo:
    model: str | None
    response_id: str | None
    usage: ModelCallUsage | None
    step_indices: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class _Entry:
    section: PromptSection
    recorded_at: datetime | None


@dataclass(slots=True)
class _Call:
    turn_index: int
    input: tuple[_Entry, ...]
    model: str | None
    response_id: str | None
    sent_at: datetime | None
    completed_at: datetime | None
    usage: ModelCallUsage | None
    done: bool


def _section(kind: PromptSectionKind, role: str | None, title: str, text: str) -> PromptSection:
    return PromptSection(
        digest=section_digest(kind, role, text), kind=kind, role=role, title=title, text=text
    )


def _parse_usage(blob: bytes | None) -> tuple[str | None, ModelCallUsage | None]:
    if not blob:
        return None, None
    try:
        fields = _proto_fields(blob)
    except ValueError:
        return None, None
    fresh_input = _first_int(fields, 2)
    output_tokens = _first_int(fields, 3)
    cached_input = _first_int(fields, 5)
    response_id = _first_str(fields, 7)
    reasoning_tokens = _first_int(fields, 9)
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
        try:
            top = _proto_fields(blob)
        except ValueError:
            continue
        f1 = _first_bytes(top, 1)
        f2 = _first_bytes(top, 2)
        step_indices = tuple(_packed_varints(f2)) if f2 else ()
        model: str | None = None
        response_id: str | None = None
        usage: ModelCallUsage | None = None
        if f1:
            inner: list[tuple[int, int, int | bytes]]
            try:
                inner = _proto_fields(f1)
            except ValueError:
                inner = []
            model = _first_str(inner, 19)
            response_id, usage = _parse_usage(_first_bytes(inner, 4))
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


def _redact_str(text: str, patterns: tuple[str, ...]) -> str:
    return redact(text, patterns) if patterns else text


def _format_tool_call(
    call_id: str | None, name: str, raw_args: str | None, patterns: tuple[str, ...]
) -> str:
    parsed_args: Any = raw_args
    if raw_args is not None:
        with contextlib.suppress(ValueError):
            parsed_args = json.loads(raw_args)
    payload: dict[str, Any] = {"name": name}
    if call_id:
        payload["call_id"] = call_id
    if parsed_args is not None:
        payload["arguments"] = parsed_args
    if patterns:
        payload = redact_value(payload, patterns)
    return json.dumps(payload, ensure_ascii=False)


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

    history: list[_Entry] = []
    calls: list[_Call] = []
    tool_titles: dict[str, str] = {}
    current_turn = -1

    for idx, step_type, status, meta_blob, payload_blob in steps:
        meta_fields = _proto_fields(meta_blob) if meta_blob else []
        payload_fields = _proto_fields(payload_blob) if payload_blob else []
        created_at = _proto_timestamp(_first_bytes(meta_fields, 1))

        if step_type == _STEP_USER_INPUT:
            current_turn += 1
            text: str | None = None
            f19 = _first_bytes(payload_fields, 19)
            if f19:
                f19_fields = _proto_fields(f19)
                text = _first_str(f19_fields, 2)
                if text is None:
                    f3 = _first_bytes(f19_fields, 3)
                    if f3:
                        text = _first_str(_proto_fields(f3), 1)
            if text is not None:
                text = _redact_str(text, redaction_patterns)
                history.append(
                    _Entry(
                        section=_section(PromptSectionKind.MESSAGE, "user", "User message", text),
                        recorded_at=created_at,
                    )
                )
        elif step_type == _STEP_SYSTEM_MESSAGE:
            f114 = _first_bytes(payload_fields, 114)
            text = _first_str(_proto_fields(f114), 1) if f114 else None
            if text:
                text = _redact_str(text, redaction_patterns)
                history.append(
                    _Entry(
                        section=_section(
                            PromptSectionKind.MESSAGE, "system", "System message", text
                        ),
                        recorded_at=created_at,
                    )
                )
        elif step_type == _STEP_PLANNER_RESPONSE:
            resp_id, usage = _parse_usage(_first_bytes(meta_fields, 9))
            completed_at = (
                _proto_timestamp(_first_bytes(meta_fields, 8))
                or _proto_timestamp(_first_bytes(meta_fields, 7))
                or _proto_timestamp(_first_bytes(meta_fields, 6))
            )
            f20 = _first_bytes(payload_fields, 20)
            f20_fields: list[tuple[int, int, int | bytes]] = _proto_fields(f20) if f20 else []
            if not resp_id:
                resp_id = _first_str(f20_fields, 6) or _first_str(f20_fields, 15)
            gen = (by_response.get(resp_id) if resp_id else None) or by_step.get(idx)
            if usage is None and gen is not None:
                usage = gen.usage
            model = gen.model if gen is not None else None

            input_entries = tuple(history)
            sent_at = created_at or max(
                (entry.recorded_at for entry in input_entries if entry.recorded_at is not None),
                default=None,
            )
            calls.append(
                _Call(
                    turn_index=current_turn,
                    input=input_entries,
                    model=model,
                    response_id=resp_id,
                    sent_at=sent_at,
                    completed_at=completed_at,
                    usage=usage,
                    done=(status == _STATUS_DONE),
                )
            )

            # Append this call's response items to history for subsequent calls.
            thinking = _first_str(f20_fields, 3)
            if thinking and thinking.strip():
                history.append(
                    _Entry(
                        section=_section(
                            PromptSectionKind.REASONING,
                            "assistant",
                            "Reasoning",
                            _redact_str(thinking, redaction_patterns),
                        ),
                        recorded_at=completed_at or created_at,
                    )
                )
            reply = _first_str(f20_fields, 1) or _first_str(f20_fields, 8)
            if reply:
                history.append(
                    _Entry(
                        section=_section(
                            PromptSectionKind.MESSAGE,
                            "assistant",
                            "Assistant message",
                            _redact_str(reply, redaction_patterns),
                        ),
                        recorded_at=completed_at or created_at,
                    )
                )
            for tc_blob in _all_bytes(f20_fields, 7):
                tc_fields = _proto_fields(tc_blob)
                call_id = _first_str(tc_fields, 1)
                name = _first_str(tc_fields, 2) or "tool"
                raw_args = _first_str(tc_fields, 3)
                if call_id:
                    tool_titles[call_id] = name
                history.append(
                    _Entry(
                        section=_section(
                            PromptSectionKind.TOOL_CALL,
                            "assistant",
                            name,
                            _format_tool_call(call_id, name, raw_args, redaction_patterns),
                        ),
                        recorded_at=completed_at or created_at,
                    )
                )
        elif step_type == _STEP_TOOL_EXECUTION:
            call_id = None
            tool_name = None
            f4 = _first_bytes(meta_fields, 4)
            if f4:
                f4_fields = _proto_fields(f4)
                call_id = _first_str(f4_fields, 1)
                tool_name = _first_str(f4_fields, 2)
            title = tool_name or (tool_titles.get(call_id) if call_id else None) or "Tool"
            output_text: str | None = None
            f140 = _first_bytes(payload_fields, 140)
            if f140:
                f2 = _first_bytes(_proto_fields(f140), 2)
                if f2:
                    output_text = _first_str(_proto_fields(f2), 1)
            if output_text is not None:
                done_at = (
                    _proto_timestamp(_first_bytes(meta_fields, 8))
                    or _proto_timestamp(_first_bytes(meta_fields, 7))
                    or created_at
                )
                history.append(
                    _Entry(
                        section=_section(
                            PromptSectionKind.TOOL_OUTPUT,
                            "tool",
                            f"{title} output",
                            _redact_str(output_text, redaction_patterns),
                        ),
                        recorded_at=done_at,
                    )
                )

    if current_turn < turn_index:
        return None
    turn_calls = [call for call in calls if call.turn_index == turn_index]
    if not turn_calls:
        return None
    if current_turn == turn_index and not any(call.done for call in turn_calls):
        return None

    sections: dict[str, PromptSection] = {}
    out_calls: list[ModelCall] = []
    for call in turn_calls:
        for entry in call.input:
            sections.setdefault(entry.section.digest, entry.section)
        out_calls.append(
            ModelCall(
                index=len(out_calls),
                response_id=call.response_id,
                model=call.model,
                sent_at=call.sent_at,
                completed_at=call.completed_at,
                input=tuple(entry.section.digest for entry in call.input),
                usage=call.usage,
            )
        )
    return TurnModelCallsCapture(
        turn_id=turn_id,
        calls=tuple(out_calls),
        sections=tuple(sections.values()),
        unrecorded=_UNRECORDED,
    )


# --- polling wrapper ---------------------------------------------------------


@dataclass(slots=True)
class _DbReadResult:
    found: bool
    capture: TurnModelCallsCapture | None = field(default=None)


def _read_db(
    session_id: str,
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
    home: Path | None = None,
) -> _DbReadResult:
    path = conversation_db(session_id, home)
    if not path.is_file():
        return _DbReadResult(found=False)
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
    capture = read_turn_model_calls(
        steps,
        gen_rows,
        turn_index=turn_index,
        turn_id=turn_id,
        redaction_patterns=redaction_patterns,
    )
    return _DbReadResult(found=True, capture=capture)


def _unavailable(reason: str) -> TurnModelCallsReport:
    return TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason=reason)


async def await_turn_model_calls(
    *,
    session_id: str,
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
    home: Path | None = None,
) -> TurnModelCallsReport:
    """The model calls of an ended Antigravity turn, read from its SQLite store."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECONDS
    while True:
        try:
            result = await asyncio.to_thread(
                _read_db, session_id, turn_index, turn_id, redaction_patterns, home
            )
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            logger.warning(
                "antigravity store for session %s could not be read: %s", session_id, exc
            )
            return _unavailable("Antigravity's session record could not be read.")
        if result.capture is not None:
            return TurnModelCallsReport(
                status=TurnModelCallsStatus.RECORDED, capture=result.capture
            )
        if loop.time() >= deadline:
            if not result.found:
                return _unavailable("Antigravity's session record was not found.")
            return _unavailable("Antigravity's session record never showed the turn ending.")
        await asyncio.sleep(_POLL_SECONDS)
