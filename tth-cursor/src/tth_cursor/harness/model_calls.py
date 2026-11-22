"""A turn's model calls, read back from Cursor Agent's content-addressed SQLite store.

Cursor Agent stores ACP sessions in
``$CURSOR_CONFIG_DIR/acp-sessions/<session_id>/store.db`` (fallback
``$CURSOR_CONFIG_DIR/chats/*/<session_id>/store.db``; default
``~/.cursor``).

The ``meta`` table's ``key='0'`` row is hex-encoded JSON carrying
``latestRootBlobId`` (and optional ``lastUsedModel``). The root blob in the
``blobs`` table is a protobuf message whose repeated field 1 holds 32-byte
SHA-256 hashes pointing to JSON message blobs in exact prompt order:
- ``role="system"``: the base system prompt (``INSTRUCTIONS``).
- ``role="user"``: initial ``<user_info>`` context and each turn's
  ``<user_query>`` message.
- ``role="assistant"``: one model call's response (``reasoning``, ``text``,
  ``tool-call`` parts, ``id`` / ``modelProviderMessageId``, and
  ``providerOptions.cursor.modelName``).
- ``role="tool"``: ``tool-result`` blocks returned to the model.

Cursor Agent does not persist tool JSON definitions or token usage in
``store.db``, so ``TOOLS`` is reported as ``unrecorded`` (along with
``INSTRUCTIONS`` if no system blob was recorded) and call usage stays ``None``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from tth_types.model_calls import (
    ModelCall,
    PromptSection,
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
    TurnModelCallsStatus,
    section_digest,
)

from tth_cursor.shared.redaction import redact_value

__all__ = [
    "await_turn_model_calls",
    "count_turns",
    "cursor_home",
    "find_store_db",
    "read_turn_model_calls",
]

logger = logging.getLogger(__name__)

_WAIT_SECONDS = 3.0
_POLL_SECONDS = 0.25
_LEADING_TAG = re.compile(r"\s*<([A-Za-z][A-Za-z0-9_\- ]{0,63})>")


# --- paths -------------------------------------------------------------------


def cursor_home() -> Path:
    """Where Cursor Agent keeps its state: ``$CURSOR_CONFIG_DIR``, else ``~/.cursor``."""
    configured = os.environ.get("CURSOR_CONFIG_DIR")
    return Path(configured) if configured else Path.home() / ".cursor"


def find_store_db(session_id: str, home: Path | None = None) -> Path | None:
    """The SQLite blob store of ``session_id``."""
    root = home or cursor_home()
    acp = root / "acp-sessions" / session_id / "store.db"
    if acp.is_file():
        return acp
    chats = root / "chats"
    if chats.is_dir():
        matches = sorted(chats.glob(f"*/{session_id}/store.db"))
        if matches:
            return matches[-1]
    return None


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


def _root_message_blobs(
    meta: Mapping[str, Any], blobs: Mapping[str, bytes]
) -> list[dict[str, Any]]:
    root_id = meta.get("latestRootBlobId")
    if not isinstance(root_id, str) or root_id not in blobs:
        return []
    messages: list[dict[str, Any]] = []
    for fnum, wire, val in _proto_fields(blobs[root_id]):
        if fnum != 1 or wire != 2 or not isinstance(val, bytes) or len(val) != 32:
            continue
        blob = blobs.get(val.hex())
        if blob is None:
            continue
        with contextlib.suppress(UnicodeDecodeError, ValueError):
            parsed = _mapping(json.loads(blob.decode("utf-8")))
            if parsed is not None:
                messages.append(parsed)
    return messages


def count_turns(session_id: str, home: Path | None = None) -> int:
    """How many user-query turns ``session_id``'s ``store.db`` already holds; 0 if absent."""
    path = find_store_db(session_id, home)
    if path is None:
        return 0
    try:
        meta, messages = _load_store(path)
    except (OSError, ValueError, sqlite3.Error):
        return 0
    del meta
    return sum(1 for msg in messages if _is_turn_user_message(msg))


# --- JSON helpers ------------------------------------------------------------


def _mapping(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in cast(dict[object, object], value).items()}


def _items(value: object) -> list[object]:
    return list(cast(list[object], value)) if isinstance(value, list) else []


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _section(kind: PromptSectionKind, role: str | None, title: str, text: str) -> PromptSection:
    return PromptSection(
        digest=section_digest(kind, role, text), kind=kind, role=role, title=title, text=text
    )


def _message_title(role: str, text: str) -> str:
    if "<user_query>" in text:
        return "User message"
    tag = _LEADING_TAG.match(text)
    if tag is not None:
        words = " ".join(tag.group(1).replace("_", " ").replace("-", " ").split())
        return words[:1].upper() + words[1:]
    return f"{role[:1].upper()}{role[1:]} message"


def _is_turn_user_message(msg: Mapping[str, Any]) -> bool:
    if msg.get("role") != "user":
        return False
    provider_opts = _mapping(msg.get("providerOptions"))
    cursor_opts = _mapping(provider_opts.get("cursor")) if provider_opts else None
    if cursor_opts and _str(cursor_opts.get("requestId")):
        return True
    if cursor_opts and "requestContextCompleteness" in cursor_opts:
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return not content.lstrip().startswith("<user_info>")
    return True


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


def _tool_result_text(part: Mapping[str, Any]) -> str:
    result = part.get("result")
    if isinstance(result, str):
        return result
    exp = part.get("experimental_content")
    if isinstance(exp, list):
        texts = [
            text
            for raw in _items(exp)
            if (block := _mapping(raw)) is not None
            and (text := _str(block.get("text"))) is not None
        ]
        if texts:
            return "\n".join(texts)
    return _json(result) if result is not None else ""


def _assistant_model(msg: Mapping[str, Any], fallback: str | None) -> str | None:
    for raw in _items(msg.get("content")):
        part = _mapping(raw)
        if part is None:
            continue
        provider_opts = _mapping(part.get("providerOptions"))
        cursor_opts = _mapping(provider_opts.get("cursor")) if provider_opts else None
        if cursor_opts and (name := _str(cursor_opts.get("modelName"))):
            return name
    return fallback if fallback and fallback != "default" else None


@dataclass(slots=True)
class _Call:
    turn_index: int
    input: tuple[PromptSection, ...]
    model: str | None
    response_id: str | None
    has_tool_calls: bool


def read_turn_model_calls(
    messages: Iterable[Mapping[str, Any]],
    *,
    turn_index: int,
    turn_id: UUID,
    fallback_model: str | None = None,
) -> TurnModelCallsCapture | None:
    """The model calls of 0-based turn ``turn_index`` in a Cursor ``store.db``;
    None while the store does not yet show that turn completing."""
    history: list[PromptSection] = []
    calls: list[_Call] = []
    tool_titles: dict[str, str] = {}
    has_instructions = False
    current_turn = -1

    for msg in messages:
        role = _str(msg.get("role")) or ""
        if role == "system":
            for text in _user_texts(msg.get("content")):
                has_instructions = True
                history.append(
                    _section(PromptSectionKind.INSTRUCTIONS, "system", "Base instructions", text)
                )
        elif role == "user":
            if _is_turn_user_message(msg):
                current_turn += 1
            for text in _user_texts(msg.get("content")):
                history.append(
                    _section(PromptSectionKind.MESSAGE, "user", _message_title("user", text), text)
                )
        elif role == "assistant":
            provider_opts = _mapping(msg.get("providerOptions"))
            cursor_opts = _mapping(provider_opts.get("cursor")) if provider_opts else None
            resp_id = (
                _str(cursor_opts.get("modelProviderMessageId")) if cursor_opts else None
            ) or _str(msg.get("id"))
            content = msg.get("content")
            parts = [p for raw in _items(content) if (p := _mapping(raw)) is not None]
            has_tool_calls = any(p.get("type") == "tool-call" for p in parts)

            calls.append(
                _Call(
                    turn_index=current_turn,
                    input=tuple(history),
                    model=_assistant_model(msg, fallback_model),
                    response_id=resp_id,
                    has_tool_calls=has_tool_calls,
                )
            )

            if isinstance(content, str) and content:
                history.append(
                    _section(PromptSectionKind.MESSAGE, "assistant", "Assistant message", content)
                )
            for part in parts:
                ptype = _str(part.get("type")) or ""
                if ptype == "reasoning":
                    text = _str(part.get("text"))
                    sig = _str(part.get("signature"))
                    if text:
                        rtext = text
                    elif sig:
                        rtext = f"[encrypted reasoning, {len(sig)} characters]"
                    else:
                        continue
                    history.append(
                        _section(PromptSectionKind.REASONING, "assistant", "Reasoning", rtext)
                    )
                elif ptype == "text":
                    text = _str(part.get("text"))
                    if text:
                        history.append(
                            _section(
                                PromptSectionKind.MESSAGE, "assistant", "Assistant message", text
                            )
                        )
                elif ptype == "tool-call":
                    name = _str(part.get("toolName")) or "tool"
                    call_id = _str(part.get("toolCallId"))
                    if call_id:
                        tool_titles[call_id] = name
                    sent = {
                        key: part[key]
                        for key in ("toolCallId", "toolName", "args")
                        if part.get(key) is not None
                    }
                    history.append(
                        _section(PromptSectionKind.TOOL_CALL, "assistant", name, _json(sent))
                    )
        elif role == "tool":
            for raw in _items(msg.get("content")):
                part = _mapping(raw)
                if part is None:
                    continue
                call_id = _str(part.get("toolCallId")) or ""
                title = _str(part.get("toolName")) or tool_titles.get(call_id) or "Tool"
                output = _tool_result_text(part)
                history.append(
                    _section(PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", output)
                )

    if current_turn < turn_index:
        return None
    turn_calls = [c for c in calls if c.turn_index == turn_index]
    if not turn_calls:
        return None
    if current_turn == turn_index and turn_calls[-1].has_tool_calls:
        return None

    sections: dict[str, PromptSection] = {}
    out_calls: list[ModelCall] = []
    for call in turn_calls:
        for sec in call.input:
            sections.setdefault(sec.digest, sec)
        out_calls.append(
            ModelCall(
                index=len(out_calls),
                response_id=call.response_id,
                model=call.model,
                sent_at=None,
                completed_at=None,
                input=tuple(sec.digest for sec in call.input),
                usage=None,
            )
        )
    unrecorded: list[PromptSectionKind] = []
    if not has_instructions:
        unrecorded.append(PromptSectionKind.INSTRUCTIONS)
    unrecorded.append(PromptSectionKind.TOOLS)
    return TurnModelCallsCapture(
        turn_id=turn_id,
        calls=tuple(out_calls),
        sections=tuple(sections.values()),
        unrecorded=tuple(unrecorded),
    )


# --- SQLite reader & polling wrapper -----------------------------------------


def _load_store(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as con:
        row = con.execute("SELECT value FROM meta WHERE key = '0'").fetchone()
        if not row or not isinstance(row[0], str):
            return {}, []
        meta = _mapping(json.loads(bytes.fromhex(row[0]).decode("utf-8"))) or {}
        blobs = {
            str(bid): bytes(bdata)
            for bid, bdata in con.execute("SELECT id, data FROM blobs").fetchall()
            if bdata is not None
        }
    return meta, _root_message_blobs(meta, blobs)


def _read_db(
    session_id: str,
    turn_index: int,
    turn_id: UUID,
    redaction_patterns: tuple[str, ...],
    home: Path | None = None,
) -> tuple[bool, TurnModelCallsCapture | None]:
    path = find_store_db(session_id, home)
    if path is None:
        return False, None
    meta, messages = _load_store(path)
    if redaction_patterns:
        messages = cast(list[dict[str, Any]], redact_value(messages, redaction_patterns))
    return True, read_turn_model_calls(
        messages,
        turn_index=turn_index,
        turn_id=turn_id,
        fallback_model=_str(meta.get("lastUsedModel")),
    )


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
    """The model calls of an ended Cursor turn, read from its ``store.db``."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_SECONDS
    while True:
        try:
            found, capture = await asyncio.to_thread(
                _read_db, session_id, turn_index, turn_id, redaction_patterns, home
            )
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            logger.warning("cursor store for session %s could not be read: %s", session_id, exc)
            return _unavailable("Cursor's session record could not be read.")
        if capture is not None:
            return TurnModelCallsReport(status=TurnModelCallsStatus.RECORDED, capture=capture)
        if loop.time() >= deadline:
            if not found:
                return _unavailable("Cursor's session record was not found.")
            return _unavailable("Cursor's session record never showed the turn ending.")
        await asyncio.sleep(_POLL_SECONDS)
