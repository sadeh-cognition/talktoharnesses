"""A turn's model calls, read back from Claude Code's session JSONL file.

Claude Code records every session in
``$CLAUDE_CONFIG_DIR/projects/<project-slug>/<session_id>.jsonl`` (default
``~/.claude/projects/<project-slug>/<session_id>.jsonl``).

Since CLI 2.1.300 (below the split's floor of 2.1.316), Claude Code records
each main-thread API request alongside the transcript:
- ``api-request-shape``: ``shapeHash`` -> ``{system: [...], tools: [...]}``
- ``api-request-blob``: ``hash`` -> ``{role, content}`` for injected messages
  (system reminders, environment snapshots, CLAUDE.md, skills)
- ``api-request``: ``id``, ``timestamp``, ``querySource``, ``shapeHash``,
  ``params.model``, and ``tail`` (hash references to newly injected blobs;
  ``keep`` counts carried-over messages from the previous request's array,
  while this reader reconstructs full history from the transcript + ``tail``)
- ``assistant``: ``requestRef`` linking to ``api-request.id``, ``message``
  (``id``, ``model``, ``content``, ``stop_reason``, ``usage``)
- ``user``: prompts (carrying the adapter's ``uuid``) and ``tool_result`` blocks.

Older session files without ``api-request-shape`` still reconstruct each call's
conversation history from ``user``/``assistant`` records and report
``(INSTRUCTIONS, TOOLS)`` as ``unrecorded``.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from tth_types.model_calls import (
    ModelCallUsage,
    PromptSection,
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
)
from tth_types.usage import input_with_cache_reads

from tth_claude.shared.model_calls import (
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
    "claude_config_dir",
    "count_turns",
    "find_session_file",
    "parse_jsonl",
    "read_turn_model_calls",
]

_WAIT_SECONDS = WAIT_SECONDS
_POLL_SECONDS = POLL_SECONDS

_MAIN_QUERY_SOURCES = frozenset({"sdk", "repl_main_thread"})


# --- files -------------------------------------------------------------------


def claude_config_dir() -> Path:
    """Where Claude Code keeps its state: ``$CLAUDE_CONFIG_DIR``, else ``~/.claude``."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured) if configured else Path.home() / ".claude"


def find_session_file(session_id: str, config_dir: Path | None = None) -> Path | None:
    """The JSONL session file of ``session_id`` under Claude's projects directory."""
    projects = (config_dir or claude_config_dir()) / "projects"
    if not projects.is_dir():
        return None
    matches = sorted(projects.glob(f"*/{session_id}.jsonl"))
    return matches[-1] if matches else None


def count_turns(session_id: str, config_dir: Path | None = None) -> int:
    """How many user-prompt turns ``session_id``'s session file already holds."""
    path = find_session_file(session_id, config_dir)
    if path is None:
        return 0
    try:
        records = parse_jsonl(path.read_text(encoding="utf-8"), label="claude session")
    except (OSError, ValueError):
        return 0
    return sum(1 for rec in records if _is_turn_prompt(rec))


# --- message & block conversion ----------------------------------------------


def _is_tool_result_only(content: object) -> bool:
    if not isinstance(content, list):
        return False
    blocks = [m for raw in as_list(content) if (m := as_mapping(raw)) is not None]
    return bool(blocks) and all(b.get("type") == "tool_result" for b in blocks)


def _is_local_command(content: object) -> bool:
    if isinstance(content, str):
        return content.lstrip().startswith(("<command-name>", "<local-command-"))
    return False


def _is_turn_prompt(record: Mapping[str, Any]) -> bool:
    if record.get("type") != "user" or record.get("isSidechain") or record.get("isMeta"):
        return False
    message = as_mapping(record.get("message"))
    if message is None:
        return False
    content = message.get("content")
    return not (_is_tool_result_only(content) or _is_local_command(content))


def _tool_result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for raw in as_list(content):
            block = as_mapping(raw)
            if block is None:
                continue
            text = as_str(block.get("text"))
            if text is not None:
                parts.append(text)
            elif block.get("type") == "image":
                parts.append("[image]")
            else:
                parts.append(to_json(block))
        return "\n".join(parts)
    return to_json(content)


def _shape_sections(shape: Mapping[str, Any]) -> tuple[list[PromptSection], bool, bool]:
    sections: list[PromptSection] = []
    has_instructions = False
    has_tools = False
    system = shape.get("system")
    if isinstance(system, str) and system:
        has_instructions = True
        sections.append(
            make_section(PromptSectionKind.INSTRUCTIONS, "system", "System instructions", system)
        )
    elif isinstance(system, list):
        for raw in as_list(system):
            if isinstance(raw, str) and raw:
                has_instructions = True
                sections.append(
                    make_section(
                        PromptSectionKind.INSTRUCTIONS, "system", "System instructions", raw
                    )
                )
            elif (block := as_mapping(raw)) is not None and (text := as_str(block.get("text"))):
                has_instructions = True
                sections.append(
                    make_section(
                        PromptSectionKind.INSTRUCTIONS, "system", "System instructions", text
                    )
                )
    tools = shape.get("tools")
    if isinstance(tools, list) and tools:
        has_tools = True
        sections.append(make_section(PromptSectionKind.TOOLS, None, "Tools", to_json(tools)))
    return sections, has_instructions, has_tools


def _message_sections(
    message: Mapping[str, Any], tool_titles: dict[str, str]
) -> list[PromptSection]:
    role = as_str(message.get("role")) or "user"
    content = message.get("content")
    if isinstance(content, str):
        if not content:
            return []
        return [
            make_section(PromptSectionKind.MESSAGE, role, message_title(role, content), content)
        ]
    sections: list[PromptSection] = []
    for raw in as_list(content):
        block = as_mapping(raw)
        if block is None:
            continue
        btype = as_str(block.get("type")) or ""
        if btype == "text":
            text = as_str(block.get("text"))
            if text:
                sections.append(
                    make_section(PromptSectionKind.MESSAGE, role, message_title(role, text), text)
                )
        elif btype == "thinking":
            thinking = as_str(block.get("thinking"))
            sig = as_str(block.get("signature"))
            if thinking:
                text = thinking
            elif sig:
                text = f"[encrypted reasoning, {len(sig)} characters]"
            else:
                text = "[reasoning]"
            sections.append(
                make_section(PromptSectionKind.REASONING, "assistant", "Reasoning", text)
            )
        elif btype == "tool_use":
            name = as_str(block.get("name")) or "tool"
            call_id = as_str(block.get("id"))
            if call_id:
                tool_titles[call_id] = name
            sent = {
                key: block[key] for key in ("id", "name", "input") if block.get(key) is not None
            }
            sections.append(
                make_section(PromptSectionKind.TOOL_CALL, "assistant", name, to_json(sent))
            )
        elif btype == "tool_result":
            call_id = as_str(block.get("tool_use_id")) or ""
            title = tool_titles.get(call_id) or "Tool"
            text = _tool_result_text(block.get("content"))
            sections.append(
                make_section(PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", text)
            )
        elif btype == "image":
            sections.append(make_section(PromptSectionKind.MESSAGE, role, "Image", "[image]"))
        else:
            sections.append(
                make_section(
                    PromptSectionKind.OTHER,
                    role,
                    (btype.replace("_", " ") or "Block").capitalize(),
                    to_json(block),
                )
            )
    return sections


def _parse_usage(usage: Mapping[str, Any] | None) -> ModelCallUsage | None:
    if not usage:
        return None
    cached = as_int(usage.get("cache_read_input_tokens"))
    input_tokens = input_with_cache_reads(usage.get("input_tokens"), cached)
    output_tokens = as_int(usage.get("output_tokens"))
    details = as_mapping(usage.get("output_tokens_details"))
    reasoning_tokens = as_int(details.get("thinking_tokens")) if details else None
    total_tokens = as_int(usage.get("total_tokens"))
    if all(
        v is None for v in (input_tokens, cached, output_tokens, reasoning_tokens, total_tokens)
    ):
        return None
    return ModelCallUsage(
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output_tokens,
        reasoning_output_tokens=reasoning_tokens,
        total_tokens=total_tokens,
    )


# --- call reconstruction -----------------------------------------------------


@dataclass(slots=True)
class _Call:
    turn_index: int
    turn_uuids: frozenset[str]
    draft: CallDraft
    has_instructions: bool = False
    has_tools: bool = False
    completed: bool = False
    stop_reason: str | None = None


def read_turn_model_calls(
    records: Iterable[Mapping[str, Any]],
    *,
    command_ids: tuple[str, ...],
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
) -> TurnModelCallsCapture | None:
    """The model calls of the turn identified by ``command_ids`` (or fallback
    0-based ``turn_index``); None while the session file does not show it ending."""
    command_set = frozenset(cid for cid in command_ids if cid)
    rec_list = [dict(r) for r in records]

    shapes: dict[str, dict[str, Any]] = {}
    blobs: dict[str, dict[str, Any]] = {}
    main_refs: set[str] = set()
    for rec in rec_list:
        rtype = rec.get("type")
        if rtype == "api-request-shape":
            sh = as_str(rec.get("shapeHash"))
            shape = as_mapping(rec.get("shape"))
            if sh and shape is not None:
                shapes[sh] = shape
        elif rtype == "api-request-blob":
            bh = as_str(rec.get("hash"))
            msg = as_mapping(rec.get("message"))
            if bh and msg is not None:
                blobs[bh] = msg
        elif rtype == "assistant" and not rec.get("isSidechain"):
            ref = as_str(rec.get("requestRef"))
            if ref:
                main_refs.add(ref)

    tool_titles: dict[str, str] = {}
    history: list[SectionEntry] = []
    history_digests: set[str] = set()
    seen_blob_hashes: set[str] = set()
    calls: list[_Call] = []
    calls_by_ref: dict[str, _Call] = {}
    calls_by_msg_id: dict[str, _Call] = {}

    current_turn = -1
    current_uuids: set[str] = set()
    matched_by_uuid = False

    def _extend_history(sections: list[PromptSection], at: datetime | None) -> None:
        for sec in sections:
            history.append(SectionEntry(section=sec, recorded_at=at))
            history_digests.add(sec.digest)

    for rec in rec_list:
        rtype = rec.get("type")
        at = parse_iso_timestamp(rec.get("timestamp"))

        if rtype == "user":
            if rec.get("isSidechain"):
                continue
            message = as_mapping(rec.get("message"))
            if message is None:
                continue
            content = message.get("content")
            if _is_local_command(content) or rec.get("isMeta"):
                if not _is_local_command(content):
                    _extend_history(_message_sections(message, tool_titles), at)
                continue
            if _is_tool_result_only(content):
                _extend_history(_message_sections(message, tool_titles), at)
                continue
            rec_uuid = as_str(rec.get("uuid"))
            is_steer_of_current = bool(
                rec_uuid and rec_uuid in command_set and current_uuids.intersection(command_set)
            )
            if not is_steer_of_current:
                current_turn += 1
                current_uuids = set()
            if rec_uuid:
                current_uuids.add(rec_uuid)
                if rec_uuid in command_set:
                    matched_by_uuid = True
            _extend_history(_message_sections(message, tool_titles), at)

        elif rtype == "api-request":
            req_id = as_str(rec.get("id"))
            source = as_str(rec.get("querySource"))
            if source not in _MAIN_QUERY_SOURCES and (req_id is None or req_id not in main_refs):
                continue
            for raw_hash in as_list(rec.get("tail")):
                bh = as_str(raw_hash)
                if bh and bh not in seen_blob_hashes and bh in blobs:
                    seen_blob_hashes.add(bh)
                    for sec in _message_sections(blobs[bh], tool_titles):
                        if sec.digest not in history_digests:
                            history.append(SectionEntry(section=sec, recorded_at=at))
                            history_digests.add(sec.digest)
            shape = shapes.get(as_str(rec.get("shapeHash")) or "")
            shape_entries: list[SectionEntry] = []
            has_inst = False
            has_tools = False
            if shape is not None:
                secs, has_inst, has_tools = _shape_sections(shape)
                shape_entries = [SectionEntry(section=s, recorded_at=at) for s in secs]
            params = as_mapping(rec.get("params"))
            model = as_str(params.get("model")) if params else None
            call = _Call(
                turn_index=current_turn,
                turn_uuids=frozenset(current_uuids),
                draft=CallDraft(
                    input=(*shape_entries, *history),
                    model=model,
                    sent_at=at,
                ),
                has_instructions=has_inst,
                has_tools=has_tools,
            )
            calls.append(call)
            if req_id:
                calls_by_ref[req_id] = call

        elif rtype == "assistant":
            if rec.get("isSidechain"):
                continue
            message = as_mapping(rec.get("message"))
            if message is None:
                continue
            msg_id = as_str(message.get("id"))
            req_ref = as_str(rec.get("requestRef"))
            call: _Call | None = None
            if req_ref and req_ref in calls_by_ref:
                call = calls_by_ref[req_ref]
            elif msg_id and msg_id in calls_by_msg_id:
                call = calls_by_msg_id[msg_id]
            else:
                call = _Call(
                    turn_index=current_turn,
                    turn_uuids=frozenset(current_uuids),
                    draft=CallDraft(
                        input=tuple(history),
                        model=as_str(message.get("model")),
                    ),
                )
                calls.append(call)
            if msg_id:
                calls_by_msg_id[msg_id] = call
                call.draft.response_id = msg_id
            model = as_str(message.get("model"))
            if model:
                call.draft.model = model
            if at is not None:
                call.draft.completed_at = at
            usage = _parse_usage(as_mapping(message.get("usage")))
            if usage is not None:
                call.draft.usage = usage
            stop_reason = as_str(message.get("stop_reason"))
            if stop_reason is not None:
                call.stop_reason = stop_reason
            if stop_reason is not None or usage is not None:
                call.completed = True
            _extend_history(_message_sections(message, tool_titles), at)

    if matched_by_uuid:
        turn_calls = [c for c in calls if c.turn_uuids.intersection(command_set)]
    else:
        if current_turn < turn_index:
            return None
        turn_calls = [c for c in calls if c.turn_index == turn_index]

    if not turn_calls or not all(c.completed for c in turn_calls):
        return None
    last_turn_index = turn_calls[-1].turn_index
    if current_turn <= last_turn_index and turn_calls[-1].stop_reason == "tool_use":
        return None

    unrecorded: list[PromptSectionKind] = []
    if not any(c.has_instructions for c in turn_calls):
        unrecorded.append(PromptSectionKind.INSTRUCTIONS)
    if not any(c.has_tools for c in turn_calls):
        unrecorded.append(PromptSectionKind.TOOLS)

    return build_capture(
        turn_id,
        [c.draft for c in turn_calls],
        unrecorded=tuple(unrecorded),
        redaction_patterns=redaction_patterns,
    )


# --- file reader & polling wrapper -------------------------------------------


def _read_file(
    session_id: str,
    command_ids: tuple[str, ...],
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
    config_dir: Path | None = None,
) -> tuple[bool, TurnModelCallsCapture | None]:
    path = find_session_file(session_id, config_dir)
    if path is None:
        return False, None
    records = parse_jsonl(path.read_text(encoding="utf-8"), label="claude session")
    return True, read_turn_model_calls(
        records,
        command_ids=command_ids,
        turn_index=turn_index,
        turn_id=turn_id,
        redaction_patterns=redaction_patterns,
    )


async def await_turn_model_calls(
    *,
    session_id: str,
    command_ids: tuple[str, ...],
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...] = (),
    config_dir: Path | None = None,
) -> TurnModelCallsReport:
    """The model calls of an ended Claude Code turn, read from its JSONL file."""
    return await poll_turn_model_calls(
        lambda: _read_file(
            session_id, command_ids, turn_index, turn_id, redaction_patterns, config_dir
        ),
        label="Claude Code",
        session_id=session_id,
        wait_seconds=_WAIT_SECONDS,
        poll_seconds=_POLL_SECONDS,
    )
