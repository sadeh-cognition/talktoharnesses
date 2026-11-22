"""A turn's model calls, read back from OpenCode's SQLite store.

OpenCode stores sessions in ``$XDG_DATA_HOME/opencode/opencode.db`` (default
``~/.local/share/opencode/opencode.db``), across two schemas:
- Schema v1 (OpenCode 1.2–1.19): ``message`` and ``part`` tables. Each user
  message carries the ``messageID`` the adapter generated; each assistant
  message with ``parentID == <user messageID>`` is one model call with
  ``modelID``/``providerID``, ``time``, ``tokens``, and parts (``reasoning``,
  ``text``, ``tool``, ``step-start``, ``step-finish``).
- Schema v2 (OpenCode 2.x): ``session_message`` plus ``instruction_state`` and
  ``instruction_blob`` (which hold ``core/codemode`` tools and injected
  instruction/environment/skill blobs).

Base system instructions are not stored in ``opencode.db``; in v1 tool
definitions are absent as well, so ``unrecorded`` reports whichever of
``INSTRUCTIONS`` and ``TOOLS`` were not recorded.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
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
from tth_types.usage import input_with_cache_reads

from tth_opencode.shared.redaction import redact_value

__all__ = [
    "await_turn_model_calls",
    "opencode_db_path",
    "read_v1_turn_model_calls",
    "read_v2_turn_model_calls",
]

logger = logging.getLogger(__name__)

_WAIT_SECONDS = 3.0
_POLL_SECONDS = 0.25


def opencode_db_path() -> Path:
    """Where OpenCode keeps its SQLite database."""
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "opencode" / "opencode.db"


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


def _ms_timestamp(value: object) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        with contextlib.suppress(OverflowError, OSError, ValueError):
            return datetime.fromtimestamp(value / 1000.0, tz=UTC)
    return None


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _section(kind: PromptSectionKind, role: str | None, title: str, text: str) -> PromptSection:
    return PromptSection(
        digest=section_digest(kind, role, text), kind=kind, role=role, title=title, text=text
    )


def _parse_tokens(tokens: Mapping[str, Any] | None) -> ModelCallUsage | None:
    if not tokens:
        return None
    cache = _mapping(tokens.get("cache")) or {}
    cached = _int(cache.get("read"))
    input_tokens = input_with_cache_reads(tokens.get("input"), cached)
    output_tokens = _int(tokens.get("output"))
    reasoning = _int(tokens.get("reasoning"))
    total_tokens = _int(tokens.get("total"))
    if all(v is None for v in (input_tokens, cached, output_tokens, reasoning, total_tokens)):
        return None
    return ModelCallUsage(
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output_tokens,
        reasoning_output_tokens=reasoning,
        total_tokens=total_tokens,
    )


def _tool_output_text(state: Mapping[str, Any]) -> str | None:
    status = _str(state.get("status"))
    if status not in {"completed", "error"}:
        return None
    output = _str(state.get("output"))
    if output is not None:
        return output
    error = _str(state.get("error"))
    if error is not None:
        return error
    content = state.get("content")
    if isinstance(content, list):
        parts = [
            text
            for raw in _items(content)
            if (block := _mapping(raw)) is not None
            and (text := _str(block.get("text"))) is not None
        ]
        if parts:
            return "\n".join(parts)
    metadata = _mapping(state.get("metadata"))
    if metadata is not None and isinstance(metadata.get("output"), str):
        return cast(str, metadata["output"])
    return ""


@dataclass(frozen=True, slots=True)
class _Entry:
    section: PromptSection
    recorded_at: datetime | None


@dataclass(slots=True)
class _Call:
    belongs_to_turn: bool
    input: tuple[_Entry, ...]
    model: str | None
    sent_at: datetime | None
    completed_at: datetime | None
    usage: ModelCallUsage | None


# --- v1 reader (message + part tables) ---------------------------------------


def read_v1_turn_model_calls(
    messages: Iterable[tuple[str, Mapping[str, Any], Sequence[Mapping[str, Any]]]],
    *,
    target_message_ids: frozenset[str],
    turn_id: UUID,
) -> TurnModelCallsCapture | None:
    """Reconstruct model calls for ``target_message_ids`` from OpenCode v1
    ``(message_id, message_data, part_datas)`` tuples."""
    history: list[_Entry] = []
    calls: list[_Call] = []
    saw_target_user = False

    for msg_id, data, parts in messages:
        role = _str(data.get("role")) or ""
        time_map = _mapping(data.get("time")) or {}
        created_at = _ms_timestamp(time_map.get("created"))
        completed_at = _ms_timestamp(time_map.get("completed"))

        if role == "user":
            if msg_id in target_message_ids:
                saw_target_user = True
            for part in parts:
                if part.get("type") == "text" and (text := _str(part.get("text"))):
                    history.append(
                        _Entry(
                            section=_section(
                                PromptSectionKind.MESSAGE, "user", "User message", text
                            ),
                            recorded_at=created_at,
                        )
                    )
        elif role == "assistant":
            parent_id = _str(data.get("parentID"))
            belongs = parent_id in target_message_ids if parent_id else False
            step_finish = next((p for p in reversed(parts) if p.get("type") == "step-finish"), None)
            content_parts = [p for p in parts if p.get("type") in {"reasoning", "text", "tool"}]
            usage = _parse_tokens(_mapping(data.get("tokens")))
            if usage is None and step_finish is not None:
                usage = _parse_tokens(_mapping(step_finish.get("tokens")))
            # Skip empty trailing assistant placeholders with no content and zero usage.
            is_zero = (
                usage is not None
                and (usage.input_tokens or 0) == 0
                and (usage.output_tokens or 0) == 0
            )
            if not content_parts and step_finish is None and (usage is None or is_zero):
                continue

            provider_id = _str(data.get("providerID"))
            model_id = _str(data.get("modelID"))
            model = f"{provider_id}/{model_id}" if provider_id and model_id else model_id

            input_entries = tuple(history)
            sent_at = created_at or max(
                (entry.recorded_at for entry in input_entries if entry.recorded_at is not None),
                default=None,
            )
            calls.append(
                _Call(
                    belongs_to_turn=belongs,
                    input=input_entries,
                    model=model,
                    sent_at=sent_at,
                    completed_at=completed_at,
                    usage=usage,
                )
            )

            for part in content_parts:
                ptype = part.get("type")
                if ptype == "reasoning" and (text := _str(part.get("text"))):
                    history.append(
                        _Entry(
                            section=_section(
                                PromptSectionKind.REASONING, "assistant", "Reasoning", text
                            ),
                            recorded_at=completed_at or created_at,
                        )
                    )
                elif ptype == "text" and (text := _str(part.get("text"))):
                    history.append(
                        _Entry(
                            section=_section(
                                PromptSectionKind.MESSAGE, "assistant", "Assistant message", text
                            ),
                            recorded_at=completed_at or created_at,
                        )
                    )
                elif ptype == "tool":
                    name = _str(part.get("tool")) or "tool"
                    call_id = _str(part.get("callID"))
                    state = _mapping(part.get("state")) or {}
                    sent: dict[str, Any] = {"name": name}
                    if call_id:
                        sent["call_id"] = call_id
                    if state.get("input") is not None:
                        sent["input"] = state["input"]
                    history.append(
                        _Entry(
                            section=_section(
                                PromptSectionKind.TOOL_CALL, "assistant", name, _json(sent)
                            ),
                            recorded_at=completed_at or created_at,
                        )
                    )
                    output = _tool_output_text(state)
                    if output is not None:
                        tool_time = _mapping(state.get("time")) or {}
                        out_at = _ms_timestamp(tool_time.get("end")) or completed_at or created_at
                        history.append(
                            _Entry(
                                section=_section(
                                    PromptSectionKind.TOOL_OUTPUT,
                                    "tool",
                                    f"{name} output",
                                    output,
                                ),
                                recorded_at=out_at,
                            )
                        )

    if not saw_target_user:
        return None
    turn_calls = [c for c in calls if c.belongs_to_turn]
    if not turn_calls:
        return None
    return _finalize_capture(
        turn_id,
        turn_calls,
        unrecorded=(PromptSectionKind.INSTRUCTIONS, PromptSectionKind.TOOLS),
    )


# --- v2 reader (session_message + instruction_blob tables) -------------------


def _instruction_sections(
    instructions: Mapping[str, Any],
) -> tuple[list[_Entry], bool]:
    entries: list[_Entry] = []
    has_tools = False
    for key, value in instructions.items():
        if value is None:
            continue
        text = value if isinstance(value, str) else _json(value)
        if key == "core/codemode":
            has_tools = True
            entries.append(
                _Entry(
                    section=_section(PromptSectionKind.TOOLS, None, "Tools", text),
                    recorded_at=None,
                )
            )
        else:
            title = key.split("/", 1)[-1].replace("-", " ").replace("_", " ").capitalize()
            entries.append(
                _Entry(
                    section=_section(PromptSectionKind.MESSAGE, "system", title, text),
                    recorded_at=None,
                )
            )
    return entries, has_tools


def read_v2_turn_model_calls(
    rows: Iterable[tuple[str, str, Mapping[str, Any]]],
    *,
    target_message_ids: frozenset[str],
    turn_id: UUID,
    instructions: Mapping[str, Any] | None = None,
) -> TurnModelCallsCapture | None:
    """Reconstruct model calls for ``target_message_ids`` from OpenCode v2
    ``(id, type, data)`` rows."""
    history: list[_Entry] = []
    has_tools = False
    if instructions:
        inst_entries, has_tools = _instruction_sections(instructions)
        history.extend(inst_entries)

    calls: list[_Call] = []
    in_target = False
    saw_target = False
    target_ended = False

    for msg_id, mtype, data in rows:
        time_map = _mapping(data.get("time")) or {}
        created_at = _ms_timestamp(time_map.get("created"))
        completed_at = _ms_timestamp(time_map.get("completed"))

        if mtype == "user":
            if msg_id in target_message_ids:
                in_target = True
                saw_target = True
            elif in_target:
                in_target = False
                target_ended = True
            text = _str(data.get("text"))
            if text:
                history.append(
                    _Entry(
                        section=_section(PromptSectionKind.MESSAGE, "user", "User message", text),
                        recorded_at=created_at,
                    )
                )
        elif mtype == "idle":
            if in_target:
                target_ended = True
                in_target = False
        elif mtype == "assistant":
            content = _items(data.get("content"))
            usage = _parse_tokens(_mapping(data.get("tokens")))
            finish = _str(data.get("finish"))
            is_zero = (
                usage is not None
                and (usage.input_tokens or 0) == 0
                and (usage.output_tokens or 0) == 0
            )
            if not content and finish is None and (usage is None or is_zero):
                continue

            model_map = _mapping(data.get("model")) or {}
            provider_id = _str(model_map.get("providerID"))
            model_id = _str(model_map.get("id"))
            model = f"{provider_id}/{model_id}" if provider_id and model_id else model_id

            input_entries = tuple(history)
            sent_at = created_at or max(
                (entry.recorded_at for entry in input_entries if entry.recorded_at is not None),
                default=None,
            )
            calls.append(
                _Call(
                    belongs_to_turn=in_target,
                    input=input_entries,
                    model=model,
                    sent_at=sent_at,
                    completed_at=completed_at,
                    usage=usage,
                )
            )
            if in_target and finish == "stop":
                target_ended = True

            for raw in content:
                part = _mapping(raw)
                if part is None:
                    continue
                ptype = part.get("type")
                if ptype == "reasoning" and (text := _str(part.get("text"))):
                    history.append(
                        _Entry(
                            section=_section(
                                PromptSectionKind.REASONING, "assistant", "Reasoning", text
                            ),
                            recorded_at=completed_at or created_at,
                        )
                    )
                elif ptype == "text" and (text := _str(part.get("text"))):
                    history.append(
                        _Entry(
                            section=_section(
                                PromptSectionKind.MESSAGE, "assistant", "Assistant message", text
                            ),
                            recorded_at=completed_at or created_at,
                        )
                    )
                elif ptype == "tool":
                    name = _str(part.get("name")) or "tool"
                    call_id = _str(part.get("id"))
                    state = _mapping(part.get("state")) or {}
                    sent: dict[str, Any] = {"name": name}
                    if call_id:
                        sent["call_id"] = call_id
                    if state.get("input") is not None:
                        sent["input"] = state["input"]
                    history.append(
                        _Entry(
                            section=_section(
                                PromptSectionKind.TOOL_CALL, "assistant", name, _json(sent)
                            ),
                            recorded_at=completed_at or created_at,
                        )
                    )
                    output = _tool_output_text(state)
                    if output is not None:
                        part_time = _mapping(part.get("time")) or {}
                        out_at = (
                            _ms_timestamp(part_time.get("completed")) or completed_at or created_at
                        )
                        history.append(
                            _Entry(
                                section=_section(
                                    PromptSectionKind.TOOL_OUTPUT,
                                    "tool",
                                    f"{name} output",
                                    output,
                                ),
                                recorded_at=out_at,
                            )
                        )

    if not saw_target:
        return None
    turn_calls = [c for c in calls if c.belongs_to_turn]
    if not turn_calls or not target_ended:
        return None
    unrecorded = (
        (PromptSectionKind.INSTRUCTIONS,)
        if has_tools
        else (PromptSectionKind.INSTRUCTIONS, PromptSectionKind.TOOLS)
    )
    return _finalize_capture(turn_id, turn_calls, unrecorded=unrecorded)


def _finalize_capture(
    turn_id: UUID,
    turn_calls: list[_Call],
    *,
    unrecorded: tuple[PromptSectionKind, ...],
) -> TurnModelCallsCapture:
    sections: dict[str, PromptSection] = {}
    out_calls: list[ModelCall] = []
    for call in turn_calls:
        for entry in call.input:
            sections.setdefault(entry.section.digest, entry.section)
        out_calls.append(
            ModelCall(
                index=len(out_calls),
                response_id=None,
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
        unrecorded=unrecorded,
    )


# --- SQLite reader & polling wrapper -----------------------------------------


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _load_v2_instructions(con: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    if not (_table_exists(con, "instruction_state") and _table_exists(con, "instruction_blob")):
        return {}
    row = con.execute(
        "SELECT current_values FROM instruction_state WHERE session_id = ?", (session_id,)
    ).fetchone()
    if not row or not isinstance(row[0], str):
        return {}
    mapping = _mapping(json.loads(row[0]))
    if not mapping:
        return {}
    result: dict[str, Any] = {}
    for key, digest in mapping.items():
        if not isinstance(digest, str):
            continue
        blob = con.execute(
            "SELECT value FROM instruction_blob WHERE hash = ?", (digest,)
        ).fetchone()
        if blob and isinstance(blob[0], str):
            try:
                result[key] = json.loads(blob[0])
            except ValueError:
                result[key] = blob[0]
    return result


def _read_db(
    session_id: str,
    target_message_ids: frozenset[str],
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
    db_path: Path | None = None,
) -> tuple[bool, TurnModelCallsCapture | None]:
    path = db_path or opencode_db_path()
    if not path.is_file():
        return False, None
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as con:
        if _table_exists(con, "session_message"):
            v2_raw = con.execute(
                "SELECT id, type, data FROM session_message WHERE session_id = ? ORDER BY seq, id",
                (session_id,),
            ).fetchall()
            if v2_raw:
                rows: list[tuple[str, str, Mapping[str, Any]]] = []
                for mid, mtype, raw_data in v2_raw:
                    parsed = _mapping(json.loads(raw_data)) or {}
                    if redaction_patterns:
                        parsed = cast(dict[str, Any], redact_value(parsed, redaction_patterns))
                    rows.append((str(mid), str(mtype), parsed))
                instructions = _load_v2_instructions(con, session_id)
                if instructions and redaction_patterns:
                    instructions = cast(
                        dict[str, Any], redact_value(instructions, redaction_patterns)
                    )
                return True, read_v2_turn_model_calls(
                    rows,
                    target_message_ids=target_message_ids,
                    turn_id=turn_id,
                    instructions=instructions,
                )

        if _table_exists(con, "message") and _table_exists(con, "part"):
            msg_rows = con.execute(
                "SELECT id, data FROM message WHERE session_id = ? ORDER BY time_created, id",
                (session_id,),
            ).fetchall()
            if msg_rows:
                part_rows = con.execute(
                    "SELECT message_id, data FROM part "
                    "WHERE session_id = ? ORDER BY time_created, id",
                    (session_id,),
                ).fetchall()
                parts_by_msg: dict[str, list[Mapping[str, Any]]] = {}
                for mid, raw_part in part_rows:
                    parsed_part = _mapping(json.loads(raw_part)) or {}
                    if redaction_patterns:
                        parsed_part = cast(
                            dict[str, Any], redact_value(parsed_part, redaction_patterns)
                        )
                    parts_by_msg.setdefault(str(mid), []).append(parsed_part)
                v1_messages: list[tuple[str, Mapping[str, Any], list[Mapping[str, Any]]]] = []
                for mid, raw_msg in msg_rows:
                    parsed_msg = _mapping(json.loads(raw_msg)) or {}
                    if redaction_patterns:
                        parsed_msg = cast(
                            dict[str, Any], redact_value(parsed_msg, redaction_patterns)
                        )
                    v1_messages.append((str(mid), parsed_msg, parts_by_msg.get(str(mid), [])))
                return True, read_v1_turn_model_calls(
                    v1_messages, target_message_ids=target_message_ids, turn_id=turn_id
                )
    return True, None


def _unavailable(reason: str) -> TurnModelCallsReport:
    return TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason=reason)


async def await_turn_model_calls(
    *,
    session_id: str,
    message_ids: tuple[str, ...],
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
    db_path: Path | None = None,
) -> TurnModelCallsReport:
    """The model calls of an ended OpenCode turn, read from ``opencode.db``."""
    target = frozenset(mid for mid in message_ids if mid)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECONDS
    while True:
        try:
            found, capture = await asyncio.to_thread(
                _read_db, session_id, target, turn_id, redaction_patterns, db_path
            )
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            logger.warning("opencode store for session %s could not be read: %s", session_id, exc)
            return _unavailable("OpenCode's session record could not be read.")
        if capture is not None:
            return TurnModelCallsReport(status=TurnModelCallsStatus.RECORDED, capture=capture)
        if loop.time() >= deadline:
            if not found:
                return _unavailable("OpenCode's session store was not found.")
            return _unavailable("OpenCode's session record never showed the turn ending.")
        await asyncio.sleep(_POLL_SECONDS)
