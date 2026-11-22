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
  ``params.model``, ``keep``, ``tail``
- ``assistant``: ``requestRef`` linking to ``api-request.id``, ``message``
  (``id``, ``model``, ``content``, ``stop_reason``, ``usage``)
- ``user``: prompts (carrying the adapter's ``uuid``) and ``tool_result`` blocks.

Older session files without ``api-request-shape`` still reconstruct each call's
conversation history from ``user``/``assistant`` records and report
``(INSTRUCTIONS, TOOLS)`` as ``unrecorded``.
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
from tth_types.usage import input_with_cache_reads

from tth_claude.shared.redaction import redact_value

__all__ = [
    "await_turn_model_calls",
    "claude_config_dir",
    "count_turns",
    "find_session_file",
    "parse_jsonl",
    "read_turn_model_calls",
]

logger = logging.getLogger(__name__)

_WAIT_SECONDS = 3.0
_POLL_SECONDS = 0.25

_MAIN_QUERY_SOURCES = frozenset({"sdk", "repl_main_thread"})
_LEADING_TAG = re.compile(r"\s*<([A-Za-z][A-Za-z0-9_\- ]{0,63})>")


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
        msg = "claude session line is not a JSON object"
        raise ValueError(msg)
    return mapping


def count_turns(session_id: str, config_dir: Path | None = None) -> int:
    """How many user-prompt turns ``session_id``'s session file already holds."""
    path = find_session_file(session_id, config_dir)
    if path is None:
        return 0
    try:
        records = parse_jsonl(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return sum(1 for rec in records if _is_turn_prompt(rec))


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
        words = " ".join(tag.group(1).replace("_", " ").replace("-", " ").split())
        return words[:1].upper() + words[1:]
    return f"{role[:1].upper()}{role[1:]} message"


# --- message & block conversion ----------------------------------------------


def _is_tool_result_only(content: object) -> bool:
    if not isinstance(content, list):
        return False
    blocks = [m for raw in _items(content) if (m := _mapping(raw)) is not None]
    return bool(blocks) and all(b.get("type") == "tool_result" for b in blocks)


def _is_local_command(content: object) -> bool:
    if isinstance(content, str):
        stripped = content.lstrip()
        return stripped.startswith(("<command-name>", "<local-command-"))
    return False


def _is_turn_prompt(record: Mapping[str, Any]) -> bool:
    if record.get("type") != "user":
        return False
    if record.get("isSidechain") or record.get("isMeta"):
        return False
    message = _mapping(record.get("message"))
    if message is None:
        return False
    content = message.get("content")
    return not (_is_tool_result_only(content) or _is_local_command(content))


def _tool_result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for raw in _items(content):
            block = _mapping(raw)
            if block is None:
                continue
            text = _str(block.get("text"))
            if text is not None:
                parts.append(text)
            elif block.get("type") == "image":
                parts.append("[image]")
            else:
                parts.append(_json(block))
        return "\n".join(parts)
    return _json(content)


def _shape_sections(shape: Mapping[str, Any]) -> tuple[list[PromptSection], bool, bool]:
    sections: list[PromptSection] = []
    has_instructions = False
    has_tools = False
    system = shape.get("system")
    if isinstance(system, str) and system:
        has_instructions = True
        sections.append(
            _section(PromptSectionKind.INSTRUCTIONS, "system", "System instructions", system)
        )
    elif isinstance(system, list):
        for raw in _items(system):
            if isinstance(raw, str) and raw:
                has_instructions = True
                sections.append(
                    _section(PromptSectionKind.INSTRUCTIONS, "system", "System instructions", raw)
                )
            elif (block := _mapping(raw)) is not None:
                text = _str(block.get("text"))
                if text:
                    has_instructions = True
                    sections.append(
                        _section(
                            PromptSectionKind.INSTRUCTIONS, "system", "System instructions", text
                        )
                    )
    tools = shape.get("tools")
    if isinstance(tools, list) and tools:
        has_tools = True
        sections.append(_section(PromptSectionKind.TOOLS, None, "Tools", _json(tools)))
    return sections, has_instructions, has_tools


def _message_sections(
    message: Mapping[str, Any], tool_titles: dict[str, str]
) -> list[PromptSection]:
    role = _str(message.get("role")) or "user"
    content = message.get("content")
    if isinstance(content, str):
        if not content:
            return []
        return [_section(PromptSectionKind.MESSAGE, role, _message_title(role, content), content)]
    sections: list[PromptSection] = []
    for raw in _items(content):
        block = _mapping(raw)
        if block is None:
            continue
        btype = _str(block.get("type")) or ""
        if btype == "text":
            text = _str(block.get("text"))
            if text:
                sections.append(
                    _section(PromptSectionKind.MESSAGE, role, _message_title(role, text), text)
                )
        elif btype == "thinking":
            thinking = _str(block.get("thinking"))
            sig = _str(block.get("signature"))
            if thinking:
                text = thinking
            elif sig:
                text = f"[encrypted reasoning, {len(sig)} characters]"
            else:
                text = "[reasoning]"
            sections.append(_section(PromptSectionKind.REASONING, "assistant", "Reasoning", text))
        elif btype == "tool_use":
            name = _str(block.get("name")) or "tool"
            call_id = _str(block.get("id"))
            if call_id:
                tool_titles[call_id] = name
            sent = {
                key: block[key] for key in ("id", "name", "input") if block.get(key) is not None
            }
            sections.append(_section(PromptSectionKind.TOOL_CALL, "assistant", name, _json(sent)))
        elif btype == "tool_result":
            call_id = _str(block.get("tool_use_id")) or ""
            title = tool_titles.get(call_id) or "Tool"
            text = _tool_result_text(block.get("content"))
            sections.append(
                _section(PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", text)
            )
        elif btype == "image":
            sections.append(_section(PromptSectionKind.MESSAGE, role, "Image", "[image]"))
        else:
            sections.append(
                _section(
                    PromptSectionKind.OTHER,
                    role,
                    (btype.replace("_", " ") or "Block").capitalize(),
                    _json(block),
                )
            )
    return sections


def _parse_usage(usage: Mapping[str, Any] | None) -> ModelCallUsage | None:
    if not usage:
        return None
    cached = _int(usage.get("cache_read_input_tokens"))
    input_tokens = input_with_cache_reads(usage.get("input_tokens"), cached)
    output_tokens = _int(usage.get("output_tokens"))
    details = _mapping(usage.get("output_tokens_details"))
    reasoning_tokens = _int(details.get("thinking_tokens")) if details else None
    total_tokens = _int(usage.get("total_tokens"))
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


@dataclass(frozen=True, slots=True)
class _Entry:
    section: PromptSection
    recorded_at: datetime | None


@dataclass(slots=True)
class _Call:
    turn_index: int
    turn_uuids: frozenset[str]
    request_id: str | None
    input: tuple[_Entry, ...]
    model: str | None
    sent_at: datetime | None
    response_id: str | None = None
    completed_at: datetime | None = None
    usage: ModelCallUsage | None = None
    has_instructions: bool = False
    has_tools: bool = False
    completed: bool = False


def read_turn_model_calls(
    records: Iterable[Mapping[str, Any]],
    *,
    command_ids: tuple[str, ...],
    turn_index: int,
    turn_id: UUID,
) -> TurnModelCallsCapture | None:
    """The model calls of the turn identified by ``command_ids`` (or fallback
    0-based ``turn_index``); None while the session file does not show it ending."""
    command_set = frozenset(cid for cid in command_ids if cid)
    rec_list = [dict(r) for r in records]

    # Pre-index shapes, blobs and which api-requests are referenced by main-chain assistants.
    shapes: dict[str, dict[str, Any]] = {}
    blobs: dict[str, dict[str, Any]] = {}
    main_refs: set[str] = set()
    for rec in rec_list:
        rtype = rec.get("type")
        if rtype == "api-request-shape":
            sh = _str(rec.get("shapeHash"))
            shape = _mapping(rec.get("shape"))
            if sh and shape is not None:
                shapes[sh] = shape
        elif rtype == "api-request-blob":
            bh = _str(rec.get("hash"))
            msg = _mapping(rec.get("message"))
            if bh and msg is not None:
                blobs[bh] = msg
        elif rtype == "assistant" and not rec.get("isSidechain"):
            ref = _str(rec.get("requestRef"))
            if ref:
                main_refs.add(ref)

    tool_titles: dict[str, str] = {}
    history: list[_Entry] = []
    seen_blob_hashes: set[str] = set()
    calls: list[_Call] = []
    calls_by_ref: dict[str, _Call] = {}
    calls_by_msg_id: dict[str, _Call] = {}

    current_turn = -1
    current_uuids: set[str] = set()
    matched_by_uuid = False

    def _extend_history(sections: list[PromptSection], at: datetime | None) -> None:
        for sec in sections:
            history.append(_Entry(section=sec, recorded_at=at))

    for rec in rec_list:
        rtype = rec.get("type")
        at = _timestamp(rec.get("timestamp"))

        if rtype == "user":
            if rec.get("isSidechain"):
                continue
            message = _mapping(rec.get("message"))
            if message is None:
                continue
            content = message.get("content")
            if _is_local_command(content) or rec.get("isMeta"):
                # Still include non-command meta messages (e.g. skill bodies) in history.
                if not _is_local_command(content):
                    _extend_history(_message_sections(message, tool_titles), at)
                continue
            if _is_tool_result_only(content):
                _extend_history(_message_sections(message, tool_titles), at)
                continue
            rec_uuid = _str(rec.get("uuid"))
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
            req_id = _str(rec.get("id"))
            source = _str(rec.get("querySource"))
            # Ignore helper queries (title generation, prompt suggestions, etc.).
            if source not in _MAIN_QUERY_SOURCES and (req_id is None or req_id not in main_refs):
                continue
            # Include any unseen injected blobs referenced by this request's tail.
            for raw_hash in _items(rec.get("tail")):
                bh = _str(raw_hash)
                if bh and bh not in seen_blob_hashes and bh in blobs:
                    seen_blob_hashes.add(bh)
                    blob_sections = _message_sections(blobs[bh], tool_titles)
                    existing_digests = {entry.section.digest for entry in history}
                    for sec in blob_sections:
                        if sec.digest not in existing_digests:
                            history.append(_Entry(section=sec, recorded_at=at))
            shape = shapes.get(_str(rec.get("shapeHash")) or "")
            shape_entries: list[_Entry] = []
            has_inst = False
            has_tools = False
            if shape is not None:
                secs, has_inst, has_tools = _shape_sections(shape)
                shape_entries = [_Entry(section=s, recorded_at=at) for s in secs]
            params = _mapping(rec.get("params"))
            model = _str(params.get("model")) if params else None
            call = _Call(
                turn_index=current_turn,
                turn_uuids=frozenset(current_uuids),
                request_id=req_id,
                input=(*shape_entries, *history),
                model=model,
                sent_at=at,
                has_instructions=has_inst,
                has_tools=has_tools,
            )
            calls.append(call)
            if req_id:
                calls_by_ref[req_id] = call

        elif rtype == "assistant":
            if rec.get("isSidechain"):
                continue
            message = _mapping(rec.get("message"))
            if message is None:
                continue
            msg_id = _str(message.get("id"))
            req_ref = _str(rec.get("requestRef"))
            call: _Call | None = None
            if req_ref and req_ref in calls_by_ref:
                call = calls_by_ref[req_ref]
            elif msg_id and msg_id in calls_by_msg_id:
                call = calls_by_msg_id[msg_id]
            else:
                # Fallback for files without api-request lines.
                input_entries = tuple(history)
                sent_at = max(
                    (entry.recorded_at for entry in input_entries if entry.recorded_at is not None),
                    default=None,
                )
                call = _Call(
                    turn_index=current_turn,
                    turn_uuids=frozenset(current_uuids),
                    request_id=req_ref,
                    input=input_entries,
                    model=_str(message.get("model")),
                    sent_at=sent_at,
                )
                calls.append(call)
            if msg_id:
                calls_by_msg_id[msg_id] = call
                call.response_id = msg_id
            model = _str(message.get("model"))
            if model:
                call.model = model
            if at is not None:
                call.completed_at = at
            usage = _parse_usage(_mapping(message.get("usage")))
            if usage is not None:
                call.usage = usage
            if message.get("stop_reason") is not None or usage is not None:
                call.completed = True
            _extend_history(_message_sections(message, tool_titles), at)

    if matched_by_uuid:
        turn_calls = [c for c in calls if c.turn_uuids.intersection(command_set)]
    else:
        if current_turn < turn_index:
            return None
        turn_calls = [c for c in calls if c.turn_index == turn_index]

    if not turn_calls or not any(c.completed for c in turn_calls):
        return None

    # Only keep calls that actually produced a response (or all if matched).
    completed_calls = [c for c in turn_calls if c.completed]
    has_inst = any(c.has_instructions for c in completed_calls)
    has_tools = any(c.has_tools for c in completed_calls)
    unrecorded_list: list[PromptSectionKind] = []
    if not has_inst:
        unrecorded_list.append(PromptSectionKind.INSTRUCTIONS)
    if not has_tools:
        unrecorded_list.append(PromptSectionKind.TOOLS)

    sections: dict[str, PromptSection] = {}
    out_calls: list[ModelCall] = []
    for call in completed_calls:
        for entry in call.input:
            sections.setdefault(entry.section.digest, entry.section)
        sent_at = call.sent_at or max(
            (entry.recorded_at for entry in call.input if entry.recorded_at is not None),
            default=None,
        )
        out_calls.append(
            ModelCall(
                index=len(out_calls),
                response_id=call.response_id,
                model=call.model,
                sent_at=sent_at,
                completed_at=call.completed_at,
                input=tuple(entry.section.digest for entry in call.input),
                usage=call.usage,
            )
        )
    return TurnModelCallsCapture(
        turn_id=turn_id,
        calls=tuple(out_calls),
        sections=tuple(sections.values()),
        unrecorded=tuple(unrecorded_list),
    )


# --- polling wrapper ---------------------------------------------------------


def _unavailable(reason: str) -> TurnModelCallsReport:
    return TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason=reason)


def _read_file(
    session_id: str,
    command_ids: tuple[str, ...],
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
    config_dir: Path | None = None,
) -> tuple[Path | None, TurnModelCallsCapture | None]:
    path = find_session_file(session_id, config_dir)
    if path is None:
        return None, None
    records = parse_jsonl(path.read_text(encoding="utf-8"))
    if redaction_patterns:
        records = cast(list[dict[str, Any]], redact_value(records, redaction_patterns))
    return path, read_turn_model_calls(
        records, command_ids=command_ids, turn_index=turn_index, turn_id=turn_id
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
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECONDS
    while True:
        try:
            path, capture = await asyncio.to_thread(
                _read_file,
                session_id,
                command_ids,
                turn_index,
                turn_id,
                redaction_patterns,
                config_dir,
            )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning("claude session file %s could not be read: %s", session_id, exc)
            return _unavailable("Claude Code's session record could not be read.")
        if capture is not None:
            return TurnModelCallsReport(status=TurnModelCallsStatus.RECORDED, capture=capture)
        if loop.time() >= deadline:
            if path is None:
                return _unavailable("Claude Code's session record was not found.")
            return _unavailable("Claude Code's session record never showed the turn ending.")
        await asyncio.sleep(_POLL_SECONDS)
