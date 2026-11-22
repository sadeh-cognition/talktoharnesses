"""Reading a turn's model calls back from Antigravity's conversation SQLite store."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

import pytest
from tth_types.adapter import HarnessSession, ModelCallReader
from tth_types.enums import HarnessKind
from tth_types.model_calls import PromptSectionKind, TurnModelCallsStatus

from tth_antigravity.harness import model_calls as mc
from tth_antigravity.harness.adapter import AntigravityAdapter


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


def _field_varint(number: int, value: int) -> bytes:
    return _varint((number << 3) | 0) + _varint(value)


def _field_bytes(number: int, data: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(data)) + data


def _field_str(number: int, text: str) -> bytes:
    return _field_bytes(number, text.encode("utf-8"))


def _ts(seconds: int, nanos: int = 0) -> bytes:
    return _field_varint(1, seconds) + (_field_varint(2, nanos) if nanos else b"")


def _usage_blob(
    *,
    fresh_input: int,
    output: int,
    cached: int | None = None,
    response_id: str | None = None,
    reasoning: int | None = None,
) -> bytes:
    buf = _field_varint(2, fresh_input) + _field_varint(3, output)
    if cached is not None:
        buf += _field_varint(5, cached)
    if response_id is not None:
        buf += _field_str(7, response_id)
    if reasoning is not None:
        buf += _field_varint(9, reasoning)
    return buf


def _user_step(idx: int, text: str, seconds: int) -> tuple[int, int, int, bytes, bytes]:
    meta = _field_bytes(1, _ts(seconds))
    payload = _field_bytes(19, _field_str(2, text))
    return (idx, 14, 3, meta, payload)


def _system_step(idx: int, text: str, seconds: int) -> tuple[int, int, int, bytes, bytes]:
    meta = _field_bytes(1, _ts(seconds))
    payload = _field_bytes(114, _field_str(1, text))
    return (idx, 101, 3, meta, payload)


def _planner_step(
    idx: int,
    *,
    created_s: int,
    completed_s: int,
    response_id: str,
    fresh_input: int,
    output: int,
    cached: int | None = None,
    reasoning: int | None = None,
    thinking: str | None = None,
    reply: str | None = None,
    tool_calls: Sequence[tuple[str, str, str]] = (),
    status: int = 3,
) -> tuple[int, int, int, bytes, bytes]:
    meta = (
        _field_bytes(1, _ts(created_s))
        + _field_bytes(8, _ts(completed_s))
        + _field_bytes(
            9,
            _usage_blob(
                fresh_input=fresh_input,
                output=output,
                cached=cached,
                response_id=response_id,
                reasoning=reasoning,
            ),
        )
    )
    f20 = _field_str(6, response_id)
    if reply is not None:
        f20 += _field_str(1, reply)
    if thinking is not None:
        f20 += _field_str(3, thinking)
    for call_id, name, args_json in tool_calls:
        f20 += _field_bytes(
            7, _field_str(1, call_id) + _field_str(2, name) + _field_str(3, args_json)
        )
    payload = _field_bytes(20, f20)
    return (idx, 15, status, meta, payload)


def _tool_step(
    idx: int,
    *,
    call_id: str,
    name: str,
    output: str,
    seconds: int,
) -> tuple[int, int, int, bytes, bytes]:
    meta = _field_bytes(1, _ts(seconds)) + _field_bytes(
        4, _field_str(1, call_id) + _field_str(2, name)
    )
    payload = _field_bytes(140, _field_bytes(2, _field_str(1, output)))
    return (idx, 132, 3, meta, payload)


def _gen_meta(model: str, response_id: str, step_indices: list[int]) -> bytes:
    packed = b"".join(_varint(i) for i in step_indices)
    f1 = _field_bytes(4, _field_str(7, response_id)) + _field_str(19, model)
    return _field_bytes(1, f1) + _field_bytes(2, packed)


def _write_db(
    home: Path,
    session_id: str,
    steps: list[tuple[int, int, int, bytes, bytes]],
    gen_rows: list[bytes],
) -> Path:
    path = home / "conversations" / f"{session_id}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    try:
        con.execute(
            "CREATE TABLE steps ("
            "idx integer PRIMARY KEY, step_type integer, status integer, "
            "metadata blob, step_payload blob)"
        )
        con.execute("CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob)")
        con.executemany(
            "INSERT INTO steps (idx, step_type, status, metadata, step_payload) "
            "VALUES (?, ?, ?, ?, ?)",
            steps,
        )
        con.executemany(
            "INSERT INTO gen_metadata (idx, data) VALUES (?, ?)",
            [(i, blob) for i, blob in enumerate(gen_rows)],
        )
        con.commit()
    finally:
        con.close()
    return path


def _session(session_id: str = "conv-1") -> HarnessSession:
    return HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.ANTIGRAVITY,
        native_session_id=session_id,
    )


def test_reads_multi_call_turn_with_tools_system_message_and_usage() -> None:
    steps = [
        _user_step(0, "Check the secret=topsecret file", 1700000000),
        _planner_step(
            1,
            created_s=1700000001,
            completed_s=1700000004,
            response_id="resp-1",
            fresh_input=1000,
            output=80,
            reasoning=40,
            thinking="Let me read it with secret=topsecret.",
            tool_calls=[("c1", "read_file", json.dumps({"path": "a.txt"}))],
        ),
        _tool_step(2, call_id="c1", name="read_file", output="file contents", seconds=1700000005),
        _system_step(3, "Reminder: be concise.", 1700000006),
        _planner_step(
            4,
            created_s=1700000007,
            completed_s=1700000010,
            response_id="resp-2",
            fresh_input=200,
            cached=1000,
            output=50,
            reply="Done.",
        ),
    ]
    gens = [
        _gen_meta("gemini-4-neon", "resp-1", [1, 2]),
        _gen_meta("gemini-4-neon", "resp-2", [4]),
    ]

    capture = mc.read_turn_model_calls(
        steps,
        gens,
        turn_index=0,
        turn_id=uuid4(),
        redaction_patterns=("topsecret",),
    )

    assert capture is not None
    assert capture.unrecorded == (PromptSectionKind.INSTRUCTIONS, PromptSectionKind.TOOLS)
    assert len(capture.calls) == 2

    sec = {s.digest: s for s in capture.sections}
    c0, c1 = capture.calls
    assert c0.model == "gemini-4-neon"
    assert c0.response_id == "resp-1"
    assert c0.usage is not None
    assert c0.usage.input_tokens == 1000
    assert c0.usage.cached_input_tokens is None
    assert c0.usage.output_tokens == 80
    assert c0.usage.reasoning_output_tokens == 40
    assert [sec[d].title for d in c0.input] == ["User message"]
    assert "topsecret" not in sec[c0.input[0]].text
    assert "[REDACTED]" in sec[c0.input[0]].text

    assert c1.response_id == "resp-2"
    assert c1.usage is not None
    assert c1.usage.input_tokens == 1200
    assert c1.usage.cached_input_tokens == 1000
    assert [sec[d].title for d in c1.input] == [
        "User message",
        "Reasoning",
        "read_file",
        "read_file output",
        "System message",
    ]
    assert c1.input[0] == c0.input[0]
    assert all("topsecret" not in s.text for s in capture.sections)


async def test_adapter_reads_turn_and_handles_missing_and_corrupt_stores(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(tmp_path))
    monkeypatch.setattr(mc, "_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(mc, "_POLL_SECONDS", 0.01)

    adapter = AntigravityAdapter()
    assert isinstance(adapter, ModelCallReader)
    session = _session("agy-sess-1")

    unknown = await adapter.turn_model_calls(session, uuid4())
    assert unknown.status is TurnModelCallsStatus.UNAVAILABLE

    # Missing store
    t0 = uuid4()
    adapter._turns.begin(t0)
    missing = await adapter.turn_model_calls(session, t0)
    assert missing.status is TurnModelCallsStatus.UNAVAILABLE
    assert missing.reason and "not found" in missing.reason

    # Late write picked up during polling
    async def _write_late() -> None:
        await asyncio.sleep(0.03)
        _write_db(
            tmp_path,
            "agy-sess-1",
            [
                _user_step(0, "hi", 1700000000),
                _planner_step(
                    1,
                    created_s=1700000001,
                    completed_s=1700000002,
                    response_id="resp-late",
                    fresh_input=50,
                    output=10,
                    reply="hello",
                ),
            ],
            [_gen_meta("gemini-4-neon", "resp-late", [1])],
        )

    writer = asyncio.create_task(_write_late())
    recorded = await adapter.turn_model_calls(session, t0)
    await writer
    assert recorded.status is TurnModelCallsStatus.RECORDED
    assert recorded.capture is not None
    assert len(recorded.capture.calls) == 1
    assert mc.count_turns("agy-sess-1") == 1

    # Corrupt DB returns UNAVAILABLE, never raises
    bad = tmp_path / "conversations" / "bad-sess.db"
    bad.write_bytes(b"not a sqlite db")
    bad_session = _session("bad-sess")
    t_bad = uuid4()
    adapter._turns.reset()
    adapter._turns.begin(t_bad)
    corrupt = await adapter.turn_model_calls(bad_session, t_bad)
    assert corrupt.status is TurnModelCallsStatus.UNAVAILABLE


def test_unfinished_tool_call_turn_returns_none() -> None:
    steps = [
        _user_step(0, "Read a.txt", 1700000000),
        _planner_step(
            1,
            created_s=1700000001,
            completed_s=1700000004,
            response_id="resp-1",
            fresh_input=100,
            output=20,
            tool_calls=[("c1", "read_file", json.dumps({"path": "a.txt"}))],
            status=3,
        ),
    ]
    assert mc.read_turn_model_calls(steps, [], turn_index=0, turn_id=uuid4()) is None


def test_corrupt_protobuf_step_raises_value_error() -> None:
    # Truncated length-delimited field must raise instead of silently decoding empty.
    bad_steps = [(0, 14, 3, b"\x0a\x10short", b"")]
    with pytest.raises(ValueError, match="truncated protobuf"):
        mc.read_turn_model_calls(bad_steps, [], turn_index=0, turn_id=uuid4())
