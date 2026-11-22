"""Reading a turn's model calls back from OpenCode's SQLite store (v1 and v2)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tth_types.adapter import HarnessSession, ModelCallReader
from tth_types.enums import HarnessKind
from tth_types.model_calls import PromptSectionKind, TurnModelCallsStatus

from tth_opencode.harness import model_calls as mc
from tth_opencode.harness.adapter import OpenCodeAdapter


def _session(session_id: str = "ses_1") -> HarnessSession:
    return HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.OPENCODE,
        native_session_id=session_id,
    )


def _write_v1_db(
    xdg_data: Path,
    session_id: str,
    messages: list[tuple[str, int, dict[str, Any]]],
    parts: list[tuple[str, str, int, dict[str, Any]]],
) -> Path:
    db_path = xdg_data / "opencode" / "opencode.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "CREATE TABLE message ("
            "id text PRIMARY KEY, session_id text, time_created integer, data text)"
        )
        con.execute(
            "CREATE TABLE part ("
            "id text PRIMARY KEY, message_id text, session_id text, "
            "time_created integer, data text)"
        )
        con.executemany(
            "INSERT INTO message VALUES (?, ?, ?, ?)",
            [(mid, session_id, ts, json.dumps(data)) for mid, ts, data in messages],
        )
        con.executemany(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?)",
            [(pid, mid, session_id, ts, json.dumps(data)) for pid, mid, ts, data in parts],
        )
        con.commit()
    finally:
        con.close()
    return db_path


def _write_v2_db(
    xdg_data: Path,
    session_id: str,
    rows: list[tuple[str, str, int, dict[str, Any]]],
    instructions: dict[str, Any] | None = None,
) -> Path:
    db_path = xdg_data / "opencode" / "opencode.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "CREATE TABLE session_message ("
            "id text PRIMARY KEY, session_id text, type text, seq integer, data text)"
        )
        con.execute(
            "CREATE TABLE instruction_state (session_id text PRIMARY KEY, current_values text)"
        )
        con.execute("CREATE TABLE instruction_blob (hash text PRIMARY KEY, value text)")
        con.executemany(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?)",
            [(mid, session_id, mtype, seq, json.dumps(data)) for mid, mtype, seq, data in rows],
        )
        if instructions:
            current: dict[str, str] = {}
            for idx, (key, val) in enumerate(instructions.items()):
                h = f"hash-{idx}"
                current[key] = h
                con.execute("INSERT INTO instruction_blob VALUES (?, ?)", (h, json.dumps(val)))
            con.execute(
                "INSERT INTO instruction_state VALUES (?, ?)", (session_id, json.dumps(current))
            )
        con.commit()
    finally:
        con.close()
    return db_path


def test_reads_v1_multi_call_turn_skipping_empty_placeholder() -> None:
    messages: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = [
        (
            "msg_u1",
            {"role": "user", "time": {"created": 1787250791000}},
            [{"type": "text", "text": "Run echo"}],
        ),
        (
            "msg_a1",
            {
                "role": "assistant",
                "parentID": "msg_u1",
                "providerID": "opencode",
                "modelID": "big-pickle",
                "time": {"created": 1787250792000, "completed": 1787250795000},
                "tokens": {"input": 1000, "output": 50, "reasoning": 10, "cache": {"read": 200}},
            },
            [
                {"type": "reasoning", "text": "Will run bash."},
                {
                    "type": "tool",
                    "callID": "call-1",
                    "tool": "bash",
                    "state": {
                        "status": "completed",
                        "input": {"command": "echo hi"},
                        "output": "hi\n",
                        "time": {"start": 1787250793000, "end": 1787250794000},
                    },
                },
                {"type": "step-finish", "reason": "tool-calls"},
            ],
        ),
        (
            "msg_a2",
            {
                "role": "assistant",
                "parentID": "msg_u1",
                "providerID": "opencode",
                "modelID": "big-pickle",
                "time": {"created": 1787250796000, "completed": 1787250798000},
                "tokens": {"input": 100, "output": 15, "reasoning": 0, "cache": {"read": 1200}},
            },
            [
                {"type": "text", "text": "Done."},
                {"type": "step-finish", "reason": "stop"},
            ],
        ),
        # Empty placeholder row (must be ignored)
        (
            "msg_empty",
            {
                "role": "assistant",
                "parentID": "msg_u1",
                "providerID": "opencode",
                "modelID": "big-pickle",
                "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0}},
            },
            [],
        ),
    ]
    capture = mc.read_v1_turn_model_calls(
        messages, target_message_ids=frozenset({"msg_u1"}), turn_id=uuid4()
    )
    assert capture is not None
    assert capture.unrecorded == (PromptSectionKind.INSTRUCTIONS, PromptSectionKind.TOOLS)
    assert len(capture.calls) == 2

    sec = {s.digest: s for s in capture.sections}
    c0, c1 = capture.calls
    assert c0.model == "opencode/big-pickle"
    assert c0.usage is not None
    assert c0.usage.input_tokens == 1200
    assert c0.usage.cached_input_tokens == 200
    assert [sec[d].title for d in c0.input] == ["User message"]

    assert c1.usage is not None
    assert c1.usage.input_tokens == 1300
    assert [sec[d].title for d in c1.input] == ["User message", "Reasoning", "bash", "bash output"]
    assert c1.input[0] == c0.input[0]


async def test_adapter_reads_v2_with_instructions_redaction_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(mc, "_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(mc, "_POLL_SECONDS", 0.01)

    adapter = OpenCodeAdapter()
    assert isinstance(adapter, ModelCallReader)
    adapter.set_redaction_patterns(("opencode-secret",))
    session = _session("ses_v2")

    unknown = await adapter.turn_model_calls(session, uuid4())
    assert unknown.status is TurnModelCallsStatus.UNAVAILABLE

    t0 = uuid4()
    adapter._turn_message_ids[t0] = ["msg_u1"]

    async def _write_late() -> None:
        await asyncio.sleep(0.03)
        _write_v2_db(
            tmp_path,
            "ses_v2",
            rows=[
                (
                    "msg_u1",
                    "user",
                    1,
                    {"text": "Use opencode-secret", "time": {"created": 1790000001000}},
                ),
                (
                    "msg_a1",
                    "assistant",
                    2,
                    {
                        "model": {"providerID": "opencode", "id": "glm-5.3-flash-free"},
                        "content": [{"type": "text", "text": "ok"}],
                        "finish": "stop",
                        "tokens": {
                            "input": 500,
                            "output": 5,
                            "reasoning": 0,
                            "cache": {"read": 100},
                        },
                        "time": {"created": 1790000002000, "completed": 1790000003000},
                    },
                ),
                ("msg_idle", "idle", 3, {"outcome": "succeeded"}),
            ],
            instructions={
                "core/codemode": {"tools": ["bash"]},
                "core/environment": {"os": "linux"},
            },
        )

    writer = asyncio.create_task(_write_late())
    report = await adapter.turn_model_calls(session, t0)
    await writer

    assert report.status is TurnModelCallsStatus.RECORDED
    assert report.capture is not None
    assert report.capture.unrecorded == (PromptSectionKind.INSTRUCTIONS,)
    assert all("opencode-secret" not in s.text for s in report.capture.sections)
    assert any("[REDACTED]" in s.text for s in report.capture.sections)
    sec = {s.digest: s for s in report.capture.sections}
    assert [sec[d].title for d in report.capture.calls[0].input] == [
        "Tools",
        "Environment",
        "User message",
    ]

    # Corrupt DB returns UNAVAILABLE
    bad_dir = tmp_path / "bad"
    bad_db = bad_dir / "opencode" / "opencode.db"
    bad_db.parent.mkdir(parents=True)
    bad_db.write_bytes(b"corrupt")
    monkeypatch.setenv("XDG_DATA_HOME", str(bad_dir))
    corrupt = await adapter.turn_model_calls(session, t0)
    assert corrupt.status is TurnModelCallsStatus.UNAVAILABLE


async def test_v1_db_read_through_adapter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(mc, "_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(mc, "_POLL_SECONDS", 0.01)

    _write_v1_db(
        tmp_path,
        "ses_v1",
        messages=[
            ("msg_u1", 1787250791000, {"role": "user", "time": {"created": 1787250791000}}),
            (
                "msg_a1",
                1787250792000,
                {
                    "role": "assistant",
                    "parentID": "msg_u1",
                    "providerID": "opencode",
                    "modelID": "big-pickle",
                    "time": {"created": 1787250792000, "completed": 1787250793000},
                    "tokens": {"input": 100, "output": 10, "reasoning": 0, "cache": {"read": 0}},
                },
            ),
        ],
        parts=[
            ("p1", "msg_u1", 1787250791001, {"type": "text", "text": "hello"}),
            ("p2", "msg_a1", 1787250792500, {"type": "text", "text": "hi"}),
            ("p3", "msg_a1", 1787250792600, {"type": "step-finish", "reason": "stop"}),
        ],
    )
    adapter = OpenCodeAdapter()
    t0 = uuid4()
    adapter._turn_message_ids[t0] = ["msg_u1"]
    report = await adapter.turn_model_calls(_session("ses_v1"), t0)
    assert report.status is TurnModelCallsStatus.RECORDED
    assert report.capture is not None
    assert len(report.capture.calls) == 1


def test_v1_unfinished_tool_calls_turn_returns_none() -> None:
    messages: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = [
        (
            "msg_u1",
            {"role": "user", "time": {"created": 1787250791000}},
            [{"type": "text", "text": "Run echo"}],
        ),
        (
            "msg_a1",
            {
                "role": "assistant",
                "parentID": "msg_u1",
                "providerID": "opencode",
                "modelID": "big-pickle",
                "time": {"created": 1787250792000, "completed": 1787250795000},
                "tokens": {"input": 1000, "output": 50},
            },
            [
                {
                    "type": "tool",
                    "callID": "call-1",
                    "tool": "bash",
                    "state": {
                        "status": "completed",
                        "input": {"command": "echo hi"},
                        "output": "hi",
                    },
                },
                {"type": "step-finish", "reason": "tool-calls"},
            ],
        ),
    ]
    assert (
        mc.read_v1_turn_model_calls(
            messages, target_message_ids=frozenset({"msg_u1"}), turn_id=uuid4()
        )
        is None
    )
