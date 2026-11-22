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

import contextlib
import json
import os
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from tth_types.model_calls import (
    ModelCallUsage,
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
)
from tth_types.usage import input_with_cache_reads

from tth_opencode.shared.model_calls import (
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
    parse_epoch_timestamp,
    poll_turn_model_calls,
    to_json,
)

__all__ = [
    "await_turn_model_calls",
    "opencode_db_path",
    "read_v1_turn_model_calls",
    "read_v2_turn_model_calls",
]

_WAIT_SECONDS = WAIT_SECONDS
_POLL_SECONDS = POLL_SECONDS
_TOOL_CONTINUE_REASONS = frozenset({"tool-calls", "tool_calls", "tool-use", "tool_use"})


def opencode_db_path() -> Path:
    """Where OpenCode keeps its SQLite database."""
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "opencode" / "opencode.db"


def _ms_timestamp(value: object) -> datetime | None:
    return parse_epoch_timestamp(value, scale=1000.0)


def _parse_tokens(tokens: Mapping[str, Any] | None) -> ModelCallUsage | None:
    if not tokens:
        return None
    cache = as_mapping(tokens.get("cache")) or {}
    cached = as_int(cache.get("read"))
    input_tokens = input_with_cache_reads(tokens.get("input"), cached)
    output_tokens = as_int(tokens.get("output"))
    reasoning = as_int(tokens.get("reasoning"))
    total_tokens = as_int(tokens.get("total"))
    if all(v is None for v in (input_tokens, cached, output_tokens, reasoning, total_tokens)):
        return None
    return ModelCallUsage(
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output_tokens,
        reasoning_output_tokens=reasoning,
        total_tokens=total_tokens,
    )


def _is_zero_usage(usage: ModelCallUsage | None) -> bool:
    return usage is not None and (usage.input_tokens or 0) == 0 and (usage.output_tokens or 0) == 0


def _format_model(provider_id: str | None, model_id: str | None) -> str | None:
    return f"{provider_id}/{model_id}" if provider_id and model_id else model_id


def _tool_output_text(state: Mapping[str, Any]) -> str | None:
    status = as_str(state.get("status"))
    if status not in {"completed", "error"}:
        return None
    output = as_str(state.get("output"))
    if output is not None:
        return output
    error = as_str(state.get("error"))
    if error is not None:
        return error
    content = state.get("content")
    if isinstance(content, list):
        parts = [
            text
            for raw in as_list(content)
            if (block := as_mapping(raw)) is not None
            and (text := as_str(block.get("text"))) is not None
        ]
        if parts:
            return "\n".join(parts)
    metadata = as_mapping(state.get("metadata"))
    if metadata is not None and isinstance(metadata.get("output"), str):
        return cast(str, metadata["output"])
    return ""


def _append_assistant_parts(
    history: list[SectionEntry],
    parts: Sequence[Mapping[str, Any]],
    *,
    recorded_at: datetime | None,
    v2_schema: bool,
) -> None:
    """Append an assistant call's reasoning, text, tool call and output parts to ``history``."""
    for part in parts:
        ptype = part.get("type")
        if ptype == "reasoning" and (text := as_str(part.get("text"))):
            history.append(
                SectionEntry(
                    make_section(PromptSectionKind.REASONING, "assistant", "Reasoning", text),
                    recorded_at=recorded_at,
                )
            )
        elif ptype == "text" and (text := as_str(part.get("text"))):
            history.append(
                SectionEntry(
                    make_section(PromptSectionKind.MESSAGE, "assistant", "Assistant message", text),
                    recorded_at=recorded_at,
                )
            )
        elif ptype == "tool":
            name = as_str(part.get("name" if v2_schema else "tool")) or "tool"
            call_id = as_str(part.get("id" if v2_schema else "callID"))
            state = as_mapping(part.get("state")) or {}
            sent: dict[str, Any] = {"name": name}
            if call_id:
                sent["call_id"] = call_id
            if state.get("input") is not None:
                sent["input"] = state["input"]
            history.append(
                SectionEntry(
                    make_section(PromptSectionKind.TOOL_CALL, "assistant", name, to_json(sent)),
                    recorded_at=recorded_at,
                )
            )
            output = _tool_output_text(state)
            if output is not None:
                if v2_schema:
                    part_time = as_mapping(part.get("time")) or {}
                    out_at = _ms_timestamp(part_time.get("completed")) or recorded_at
                else:
                    tool_time = as_mapping(state.get("time")) or {}
                    out_at = _ms_timestamp(tool_time.get("end")) or recorded_at
                history.append(
                    SectionEntry(
                        make_section(
                            PromptSectionKind.TOOL_OUTPUT, "tool", f"{name} output", output
                        ),
                        recorded_at=out_at,
                    )
                )


@dataclass(slots=True)
class _Call:
    belongs_to_turn: bool
    draft: CallDraft
    completed: bool = False
    finish_reason: str | None = None
    has_tool_call: bool = False


# --- v1 reader (message + part tables) ---------------------------------------


def read_v1_turn_model_calls(
    messages: Iterable[tuple[str, Mapping[str, Any], Sequence[Mapping[str, Any]]]],
    *,
    target_message_ids: frozenset[str],
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
) -> TurnModelCallsCapture | None:
    """Reconstruct model calls for ``target_message_ids`` from OpenCode v1
    ``(message_id, message_data, part_datas)`` tuples."""
    history: list[SectionEntry] = []
    calls: list[_Call] = []
    saw_target_user = False
    saw_later_user = False

    for msg_id, data, parts in messages:
        role = as_str(data.get("role")) or ""
        time_map = as_mapping(data.get("time")) or {}
        created_at = _ms_timestamp(time_map.get("created"))
        completed_at = _ms_timestamp(time_map.get("completed"))

        if role == "user":
            if msg_id in target_message_ids:
                saw_target_user = True
            elif saw_target_user:
                saw_later_user = True
            for part in parts:
                if part.get("type") == "text" and (text := as_str(part.get("text"))):
                    history.append(
                        SectionEntry(
                            make_section(PromptSectionKind.MESSAGE, "user", "User message", text),
                            recorded_at=created_at,
                        )
                    )
        elif role == "assistant":
            parent_id = as_str(data.get("parentID"))
            belongs = parent_id in target_message_ids if parent_id else False
            step_finish = next((p for p in reversed(parts) if p.get("type") == "step-finish"), None)
            content_parts = [p for p in parts if p.get("type") in {"reasoning", "text", "tool"}]
            usage = _parse_tokens(as_mapping(data.get("tokens")))
            if usage is None and step_finish is not None:
                usage = _parse_tokens(as_mapping(step_finish.get("tokens")))
            if (
                not content_parts
                and step_finish is None
                and (usage is None or _is_zero_usage(usage))
            ):
                continue

            model = _format_model(as_str(data.get("providerID")), as_str(data.get("modelID")))
            finish_reason = (
                as_str(step_finish.get("reason")) if step_finish is not None else None
            ) or as_str(data.get("finish"))
            calls.append(
                _Call(
                    belongs_to_turn=belongs,
                    draft=CallDraft(
                        input=tuple(history),
                        model=model,
                        sent_at=created_at,
                        completed_at=completed_at,
                        usage=usage,
                    ),
                    completed=(completed_at is not None or step_finish is not None),
                    finish_reason=finish_reason,
                    has_tool_call=any(p.get("type") == "tool" for p in content_parts),
                )
            )
            _append_assistant_parts(
                history, content_parts, recorded_at=completed_at or created_at, v2_schema=False
            )

    if not saw_target_user:
        return None
    turn_calls = [c for c in calls if c.belongs_to_turn]
    if not turn_calls:
        return None
    last = turn_calls[-1]
    if not saw_later_user and (
        not last.completed
        or last.finish_reason in _TOOL_CONTINUE_REASONS
        or (last.finish_reason is None and last.has_tool_call)
    ):
        return None
    return build_capture(
        turn_id,
        [c.draft for c in turn_calls],
        unrecorded=(PromptSectionKind.INSTRUCTIONS, PromptSectionKind.TOOLS),
        redaction_patterns=redaction_patterns,
    )


# --- v2 reader (session_message + instruction_blob tables) -------------------


def _instruction_sections(instructions: Mapping[str, Any]) -> tuple[list[SectionEntry], bool]:
    entries: list[SectionEntry] = []
    has_tools = False
    for key, value in instructions.items():
        if value is None:
            continue
        text = value if isinstance(value, str) else to_json(value)
        if key == "core/codemode":
            has_tools = True
            entries.append(SectionEntry(make_section(PromptSectionKind.TOOLS, None, "Tools", text)))
        else:
            title = key.split("/", 1)[-1].replace("-", " ").replace("_", " ").capitalize()
            entries.append(
                SectionEntry(make_section(PromptSectionKind.MESSAGE, "system", title, text))
            )
    return entries, has_tools


def read_v2_turn_model_calls(
    rows: Iterable[tuple[str, str, Mapping[str, Any]]],
    *,
    target_message_ids: frozenset[str],
    turn_id: UUID,
    instructions: Mapping[str, Any] | None = None,
    redaction_patterns: tuple[str, ...] = (),
) -> TurnModelCallsCapture | None:
    """Reconstruct model calls for ``target_message_ids`` from OpenCode v2
    ``(id, type, data)`` rows."""
    history: list[SectionEntry] = []
    has_tools = False
    if instructions:
        inst_entries, has_tools = _instruction_sections(instructions)
        history.extend(inst_entries)

    calls: list[_Call] = []
    in_target = False
    saw_target = False
    target_ended = False

    for msg_id, mtype, data in rows:
        time_map = as_mapping(data.get("time")) or {}
        created_at = _ms_timestamp(time_map.get("created"))
        completed_at = _ms_timestamp(time_map.get("completed"))

        if mtype == "user":
            if msg_id in target_message_ids:
                in_target = True
                saw_target = True
            elif in_target:
                in_target = False
                target_ended = True
            text = as_str(data.get("text"))
            if text:
                history.append(
                    SectionEntry(
                        make_section(PromptSectionKind.MESSAGE, "user", "User message", text),
                        recorded_at=created_at,
                    )
                )
        elif mtype == "idle":
            if in_target:
                target_ended = True
                in_target = False
        elif mtype == "assistant":
            content_parts = [
                p for raw in as_list(data.get("content")) if (p := as_mapping(raw)) is not None
            ]
            usage = _parse_tokens(as_mapping(data.get("tokens")))
            finish = as_str(data.get("finish"))
            if not content_parts and finish is None and (usage is None or _is_zero_usage(usage)):
                continue

            model_map = as_mapping(data.get("model")) or {}
            model = _format_model(as_str(model_map.get("providerID")), as_str(model_map.get("id")))
            calls.append(
                _Call(
                    belongs_to_turn=in_target,
                    draft=CallDraft(
                        input=tuple(history),
                        model=model,
                        sent_at=created_at,
                        completed_at=completed_at,
                        usage=usage,
                    ),
                )
            )
            if in_target and finish == "stop":
                target_ended = True
            _append_assistant_parts(
                history, content_parts, recorded_at=completed_at or created_at, v2_schema=True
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
    return build_capture(
        turn_id,
        [c.draft for c in turn_calls],
        unrecorded=unrecorded,
        redaction_patterns=redaction_patterns,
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
    mapping = as_mapping(json.loads(row[0]))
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
                rows: list[tuple[str, str, Mapping[str, Any]]] = [
                    (str(mid), str(mtype), as_mapping(json.loads(raw_data)) or {})
                    for mid, mtype, raw_data in v2_raw
                ]
                instructions = _load_v2_instructions(con, session_id)
                return True, read_v2_turn_model_calls(
                    rows,
                    target_message_ids=target_message_ids,
                    turn_id=turn_id,
                    instructions=instructions,
                    redaction_patterns=redaction_patterns,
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
                    parts_by_msg.setdefault(str(mid), []).append(
                        as_mapping(json.loads(raw_part)) or {}
                    )
                v1_messages: list[tuple[str, Mapping[str, Any], list[Mapping[str, Any]]]] = [
                    (
                        str(mid),
                        as_mapping(json.loads(raw_msg)) or {},
                        parts_by_msg.get(str(mid), []),
                    )
                    for mid, raw_msg in msg_rows
                ]
                return True, read_v1_turn_model_calls(
                    v1_messages,
                    target_message_ids=target_message_ids,
                    turn_id=turn_id,
                    redaction_patterns=redaction_patterns,
                )
    return True, None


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
    return await poll_turn_model_calls(
        lambda: _read_db(session_id, target, turn_id, redaction_patterns, db_path),
        label="OpenCode",
        session_id=session_id,
        missing_reason="OpenCode's session store was not found.",
        read_errors=(OSError, ValueError, TypeError, KeyError, sqlite3.Error),
        wait_seconds=_WAIT_SECONDS,
        poll_seconds=_POLL_SECONDS,
    )
