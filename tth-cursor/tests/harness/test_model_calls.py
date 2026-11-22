"""Reading a turn's model calls back from Cursor Agent's content-addressed SQLite store."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tth_types.adapter import HarnessSession, ModelCallReader
from tth_types.enums import HarnessKind
from tth_types.model_calls import PromptSectionKind, TurnModelCallsStatus

from tth_cursor.harness import model_calls as mc
from tth_cursor.harness.adapter import CursorAdapter


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field_bytes(number: int, data: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(data)) + data


def _write_store_db(
    home: Path,
    session_id: str,
    messages: list[dict[str, Any]],
    *,
    location: str = "acp-sessions",
) -> Path:
    if location == "acp-sessions":
        db_path = home / "acp-sessions" / session_id / "store.db"
    else:
        db_path = home / "chats" / "projhash" / session_id / "store.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    blobs: dict[str, bytes] = {}
    root_buf = bytearray()
    for msg in messages:
        raw = json.dumps(msg).encode("utf-8")
        digest = hashlib.sha256(raw).digest()
        blobs[digest.hex()] = raw
        root_buf.extend(_field_bytes(1, digest))

    root_bytes = bytes(root_buf)
    root_id = hashlib.sha256(root_bytes).hexdigest()
    blobs[root_id] = root_bytes

    meta = {"agentId": session_id, "latestRootBlobId": root_id, "lastUsedModel": "default"}
    meta_hex = json.dumps(meta).encode("utf-8").hex()

    con = sqlite3.connect(db_path)
    try:
        con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        con.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
        con.execute("INSERT INTO meta VALUES ('0', ?)", (meta_hex,))
        con.executemany("INSERT INTO blobs VALUES (?, ?)", list(blobs.items()))
        con.commit()
    finally:
        con.close()
    return db_path


def _session(session_id: str = "cur-sess-1") -> HarnessSession:
    return HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CURSOR,
        native_session_id=session_id,
    )


def _sample_messages() -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "You are Cursor."},
        {
            "role": "user",
            "content": "<user_info>\nOS: linux\n</user_info>",
            "providerOptions": {"cursor": {"requestContextCompleteness": {"env": True}}},
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "<user_query>\nCheck secret=cur999\n</user_query>"}
            ],
            "providerOptions": {"cursor": {"requestId": "req-t0"}},
        },
        {
            "role": "assistant",
            "id": "msg-1",
            "content": [
                {
                    "type": "reasoning",
                    "text": "",
                    "signature": "sig-bytes",
                    "providerOptions": {"cursor": {"modelName": "cursor-grok-4.5-high"}},
                },
                {"type": "text", "text": "Running shell."},
                {
                    "type": "tool-call",
                    "toolCallId": "tc-1",
                    "toolName": "Shell",
                    "args": {"command": "ls"},
                },
            ],
            "providerOptions": {"cursor": {"modelProviderMessageId": "msg-1"}},
        },
        {
            "role": "tool",
            "content": [
                {
                    "type": "tool-result",
                    "toolCallId": "tc-1",
                    "toolName": "Shell",
                    "result": "README.md",
                }
            ],
        },
        {
            "role": "assistant",
            "id": "msg-2",
            "content": [
                {
                    "type": "reasoning",
                    "text": "Saw README.",
                    "providerOptions": {"cursor": {"modelName": "cursor-grok-4.5-high"}},
                },
                {"type": "text", "text": "Found README.md."},
            ],
            "providerOptions": {"cursor": {"modelProviderMessageId": "msg-2"}},
        },
    ]


def test_reads_multi_call_cursor_turn_from_messages() -> None:
    capture = mc.read_turn_model_calls(_sample_messages(), turn_index=0, turn_id=uuid4())

    assert capture is not None
    assert capture.unrecorded == (PromptSectionKind.TOOLS,)
    assert len(capture.calls) == 2

    sec = {s.digest: s for s in capture.sections}
    c0, c1 = capture.calls
    assert c0.model == "cursor-grok-4.5-high"
    assert c0.response_id == "msg-1"
    assert c0.usage is None
    assert [sec[d].title for d in c0.input] == ["Base instructions", "User info", "User message"]

    assert c1.response_id == "msg-2"
    assert [sec[d].title for d in c1.input] == [
        "Base instructions",
        "User info",
        "User message",
        "Reasoning",
        "Assistant message",
        "Shell",
        "Shell output",
    ]
    assert c1.input[:3] == c0.input


def test_unfinished_tool_call_turn_returns_none() -> None:
    assert mc.read_turn_model_calls(_sample_messages()[:4], turn_index=0, turn_id=uuid4()) is None


async def test_adapter_reads_redacted_calls_and_handles_missing_and_corrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CURSOR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(mc, "_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(mc, "_POLL_SECONDS", 0.01)

    adapter = CursorAdapter()
    assert isinstance(adapter, ModelCallReader)
    adapter.set_redaction_patterns(("cur999",))
    session = _session("cur-sess-1")

    unknown = await adapter.turn_model_calls(session, uuid4())
    assert unknown.status is TurnModelCallsStatus.UNAVAILABLE

    t0 = uuid4()
    adapter._turns.begin(t0)

    async def _write_late() -> None:
        await asyncio.sleep(0.03)
        _write_store_db(tmp_path, "cur-sess-1", _sample_messages())

    writer = asyncio.create_task(_write_late())
    report = await adapter.turn_model_calls(session, t0)
    await writer

    assert report.status is TurnModelCallsStatus.RECORDED
    assert report.capture is not None
    assert all("cur999" not in s.text for s in report.capture.sections)
    assert any("[REDACTED]" in s.text for s in report.capture.sections)
    assert mc.count_turns("cur-sess-1") == 1

    # Fallback chats/<hash>/<session_id>/store.db path also works
    _write_store_db(tmp_path, "cur-chat-2", _sample_messages(), location="chats")
    t1 = uuid4()
    adapter._turns.reset()
    adapter._turns.begin(t1)
    chat_report = await adapter.turn_model_calls(_session("cur-chat-2"), t1)
    assert chat_report.status is TurnModelCallsStatus.RECORDED

    # Corrupt DB returns UNAVAILABLE
    bad = tmp_path / "acp-sessions" / "bad-sess" / "store.db"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"corrupt")
    t_bad = uuid4()
    adapter._turns.reset()
    adapter._turns.begin(t_bad)
    corrupt = await adapter.turn_model_calls(_session("bad-sess"), t_bad)
    assert corrupt.status is TurnModelCallsStatus.UNAVAILABLE


def test_list_formatted_user_info_is_not_counted_as_a_turn() -> None:
    messages = [
        {"role": "system", "content": "You are Cursor."},
        {"role": "user", "content": [{"type": "text", "text": "<user_info>\nLinux\n</user_info>"}]},
        {"role": "user", "content": [{"type": "text", "text": "<user_query>\nhi\n</user_query>"}]},
        {"role": "assistant", "id": "m1", "content": [{"type": "text", "text": "hello"}]},
    ]
    capture = mc.read_turn_model_calls(messages, turn_index=0, turn_id=uuid4())
    assert capture is not None
    assert len(capture.calls) == 1
