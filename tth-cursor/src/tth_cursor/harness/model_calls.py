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

import contextlib
import json
import os
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from tth_types.model_calls import (
    PromptSectionKind,
    TurnModelCallsCapture,
    TurnModelCallsReport,
)

from tth_cursor.shared.model_calls import (
    POLL_SECONDS,
    WAIT_SECONDS,
    CallDraft,
    SectionEntry,
    as_list,
    as_mapping,
    as_str,
    build_capture,
    make_section,
    message_title,
    poll_turn_model_calls,
    to_json,
)
from tth_cursor.shared.protobuf import proto_fields

__all__ = [
    "await_turn_model_calls",
    "count_turns",
    "cursor_home",
    "find_store_db",
    "read_turn_model_calls",
]

_WAIT_SECONDS = WAIT_SECONDS
_POLL_SECONDS = POLL_SECONDS
_SQL_BATCH_SIZE = 500


# --- paths & SQLite loading --------------------------------------------------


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


def _fetch_blobs(con: sqlite3.Connection, ids: list[str]) -> dict[str, bytes]:
    unique_ids = list(dict.fromkeys(ids))
    blobs: dict[str, bytes] = {}
    for start in range(0, len(unique_ids), _SQL_BATCH_SIZE):
        batch = unique_ids[start : start + _SQL_BATCH_SIZE]
        placeholders = ",".join("?" for _ in batch)
        rows = con.execute(
            f"SELECT id, data FROM blobs WHERE id IN ({placeholders})", batch
        ).fetchall()
        for bid, bdata in rows:
            if bdata is not None:
                blobs[str(bid)] = bytes(bdata)
    return blobs


def _load_store(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Load only the ``latestRootBlobId`` root and the message blobs it references."""
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as con:
        row = con.execute("SELECT value FROM meta WHERE key = '0'").fetchone()
        if not row or not isinstance(row[0], str):
            return {}, []
        meta = as_mapping(json.loads(bytes.fromhex(row[0]).decode("utf-8"))) or {}
        root_id = meta.get("latestRootBlobId")
        if not isinstance(root_id, str) or not root_id:
            return meta, []
        root_row = con.execute("SELECT data FROM blobs WHERE id = ?", (root_id,)).fetchone()
        if not root_row or root_row[0] is None:
            return meta, []
        blob_ids = [
            val.hex()
            for fnum, wire, val in proto_fields(bytes(root_row[0]))
            if fnum == 1 and wire == 2 and isinstance(val, bytes) and len(val) == 32
        ]
        if not blob_ids:
            return meta, []
        blobs = _fetch_blobs(con, blob_ids)

    messages: list[dict[str, Any]] = []
    for bid in blob_ids:
        blob = blobs.get(bid)
        if blob is None:
            continue
        with contextlib.suppress(UnicodeDecodeError, ValueError):
            parsed = as_mapping(json.loads(blob.decode("utf-8")))
            if parsed is not None:
                messages.append(parsed)
    return meta, messages


def count_turns(session_id: str, home: Path | None = None) -> int:
    """How many user-query turns ``session_id``'s ``store.db`` already holds; 0 if absent."""
    path = find_store_db(session_id, home)
    if path is None:
        return 0
    try:
        _meta, messages = _load_store(path)
    except (OSError, ValueError, sqlite3.Error):
        return 0
    return sum(1 for msg in messages if _is_turn_user_message(msg))


# --- message parsing ---------------------------------------------------------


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


def _is_turn_user_message(msg: Mapping[str, Any]) -> bool:
    if msg.get("role") != "user":
        return False
    provider_opts = as_mapping(msg.get("providerOptions"))
    cursor_opts = as_mapping(provider_opts.get("cursor")) if provider_opts else None
    if cursor_opts and as_str(cursor_opts.get("requestId")):
        return True
    if cursor_opts and "requestContextCompleteness" in cursor_opts:
        return False
    texts = _user_texts(msg.get("content"))
    return not (texts and texts[0].lstrip().startswith("<user_info>"))


def _tool_result_text(part: Mapping[str, Any]) -> str:
    result = part.get("result")
    if isinstance(result, str):
        return result
    exp = part.get("experimental_content")
    if isinstance(exp, list):
        texts = [
            text
            for raw in as_list(exp)
            if (block := as_mapping(raw)) is not None
            and (text := as_str(block.get("text"))) is not None
        ]
        if texts:
            return "\n".join(texts)
    return to_json(result) if result is not None else ""


def _assistant_model(msg: Mapping[str, Any], fallback: str | None) -> str | None:
    for raw in as_list(msg.get("content")):
        part = as_mapping(raw)
        if part is None:
            continue
        provider_opts = as_mapping(part.get("providerOptions"))
        cursor_opts = as_mapping(provider_opts.get("cursor")) if provider_opts else None
        if cursor_opts and (name := as_str(cursor_opts.get("modelName"))):
            return name
    return fallback if fallback and fallback != "default" else None


@dataclass(slots=True)
class _Call:
    turn_index: int
    draft: CallDraft
    has_tool_calls: bool


def read_turn_model_calls(
    messages: Iterable[Mapping[str, Any]],
    *,
    turn_index: int,
    turn_id: UUID,
    fallback_model: str | None = None,
    redaction_patterns: tuple[str, ...] = (),
) -> TurnModelCallsCapture | None:
    """The model calls of 0-based turn ``turn_index`` in a Cursor ``store.db``;
    None while the store does not yet show that turn completing."""
    history: list[SectionEntry] = []
    calls: list[_Call] = []
    tool_titles: dict[str, str] = {}
    has_instructions = False
    current_turn = -1

    for msg in messages:
        role = as_str(msg.get("role")) or ""
        if role == "system":
            for text in _user_texts(msg.get("content")):
                has_instructions = True
                history.append(
                    SectionEntry(
                        make_section(
                            PromptSectionKind.INSTRUCTIONS, "system", "Base instructions", text
                        )
                    )
                )
        elif role == "user":
            if _is_turn_user_message(msg):
                current_turn += 1
            for text in _user_texts(msg.get("content")):
                title = message_title("user", text, user_query_tag=True)
                history.append(
                    SectionEntry(make_section(PromptSectionKind.MESSAGE, "user", title, text))
                )
        elif role == "assistant":
            provider_opts = as_mapping(msg.get("providerOptions"))
            cursor_opts = as_mapping(provider_opts.get("cursor")) if provider_opts else None
            resp_id = (
                as_str(cursor_opts.get("modelProviderMessageId")) if cursor_opts else None
            ) or as_str(msg.get("id"))
            content = msg.get("content")
            parts = [p for raw in as_list(content) if (p := as_mapping(raw)) is not None]
            has_tool_calls = any(p.get("type") == "tool-call" for p in parts)

            calls.append(
                _Call(
                    turn_index=current_turn,
                    draft=CallDraft(
                        input=tuple(history),
                        model=_assistant_model(msg, fallback_model),
                        response_id=resp_id,
                    ),
                    has_tool_calls=has_tool_calls,
                )
            )

            if isinstance(content, str) and content:
                history.append(
                    SectionEntry(
                        make_section(
                            PromptSectionKind.MESSAGE, "assistant", "Assistant message", content
                        )
                    )
                )
            for part in parts:
                ptype = as_str(part.get("type")) or ""
                if ptype == "reasoning":
                    text = as_str(part.get("text"))
                    sig = as_str(part.get("signature"))
                    if text:
                        rtext = text
                    elif sig:
                        rtext = f"[encrypted reasoning, {len(sig)} characters]"
                    else:
                        continue
                    history.append(
                        SectionEntry(
                            make_section(
                                PromptSectionKind.REASONING, "assistant", "Reasoning", rtext
                            )
                        )
                    )
                elif ptype == "text":
                    text = as_str(part.get("text"))
                    if text:
                        history.append(
                            SectionEntry(
                                make_section(
                                    PromptSectionKind.MESSAGE,
                                    "assistant",
                                    "Assistant message",
                                    text,
                                )
                            )
                        )
                elif ptype == "tool-call":
                    name = as_str(part.get("toolName")) or "tool"
                    call_id = as_str(part.get("toolCallId"))
                    if call_id:
                        tool_titles[call_id] = name
                    sent = {
                        key: part[key]
                        for key in ("toolCallId", "toolName", "args")
                        if part.get(key) is not None
                    }
                    history.append(
                        SectionEntry(
                            make_section(
                                PromptSectionKind.TOOL_CALL, "assistant", name, to_json(sent)
                            )
                        )
                    )
        elif role == "tool":
            for raw in as_list(msg.get("content")):
                part = as_mapping(raw)
                if part is None:
                    continue
                call_id = as_str(part.get("toolCallId")) or ""
                title = as_str(part.get("toolName")) or tool_titles.get(call_id) or "Tool"
                output = _tool_result_text(part)
                history.append(
                    SectionEntry(
                        make_section(
                            PromptSectionKind.TOOL_OUTPUT, "tool", f"{title} output", output
                        )
                    )
                )

    if current_turn < turn_index:
        return None
    turn_calls = [c for c in calls if c.turn_index == turn_index]
    if not turn_calls:
        return None
    if current_turn == turn_index and turn_calls[-1].has_tool_calls:
        return None

    unrecorded: list[PromptSectionKind] = []
    if not has_instructions:
        unrecorded.append(PromptSectionKind.INSTRUCTIONS)
    unrecorded.append(PromptSectionKind.TOOLS)

    return build_capture(
        turn_id,
        [c.draft for c in turn_calls],
        unrecorded=tuple(unrecorded),
        redaction_patterns=redaction_patterns,
    )


# --- polling wrapper ---------------------------------------------------------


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
    return True, read_turn_model_calls(
        messages,
        turn_index=turn_index,
        turn_id=turn_id,
        fallback_model=as_str(meta.get("lastUsedModel")),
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
    """The model calls of an ended Cursor turn, read from its ``store.db``."""
    return await poll_turn_model_calls(
        lambda: _read_db(session_id, turn_index, turn_id, redaction_patterns, home),
        label="Cursor",
        session_id=session_id,
        read_errors=(OSError, ValueError, TypeError, KeyError, sqlite3.Error),
        wait_seconds=_WAIT_SECONDS,
        poll_seconds=_POLL_SECONDS,
    )
