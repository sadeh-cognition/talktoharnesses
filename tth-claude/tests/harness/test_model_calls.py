"""Reading a turn's model calls back from Claude Code's session JSONL file."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tth_types.adapter import HarnessSession, ModelCallReader
from tth_types.enums import HarnessKind
from tth_types.model_calls import PromptSectionKind, TurnModelCallsStatus

from tth_claude.harness import model_calls as mc
from tth_claude.harness.adapter import ClaudeAdapter


def _write_jsonl(config_dir: Path, session_id: str, records: list[dict[str, Any]]) -> Path:
    path = config_dir / "projects" / "-workspace" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _session(session_id: str = "claude-sess-1") -> HarnessSession:
    return HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id=session_id,
    )


def _modern_records(command_uuid: str, *, include_second_call: bool = True) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = [
        {
            "type": "user",
            "uuid": command_uuid,
            "isSidechain": False,
            "timestamp": "2026-11-21T10:00:00Z",
            "message": {"role": "user", "content": "Run a check with secret=s3cr3t"},
        },
        {
            "type": "api-request-shape",
            "shapeHash": "shape-1",
            "timestamp": "2026-11-21T10:00:01Z",
            "shape": {
                "system": [{"type": "text", "text": "You are Claude Code."}],
                "tools": [{"name": "Bash", "description": "Run shell"}],
            },
        },
        {
            "type": "api-request-blob",
            "hash": "blob-1",
            "message": {
                "role": "user",
                "content": [
                    {"type": "text", "text": "<system-reminder>\nCLAUDE.md\n</system-reminder>"}
                ],
            },
        },
        {
            "type": "api-request",
            "id": "req-1",
            "querySource": "sdk",
            "shapeHash": "shape-1",
            "timestamp": "2026-11-21T10:00:01Z",
            "params": {"model": "claude-opus-5-5"},
            "keep": 0,
            "tail": ["blob-1"],
        },
        {
            "type": "assistant",
            "uuid": "a-1",
            "isSidechain": False,
            "requestRef": "req-1",
            "timestamp": "2026-11-21T10:00:02Z",
            "message": {
                "id": "msg_1",
                "model": "claude-opus-5-5",
                "role": "assistant",
                "stop_reason": "tool_use",
                "content": [{"type": "thinking", "thinking": "Thinking..."}],
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 500,
                    "output_tokens": 40,
                    "output_tokens_details": {"thinking_tokens": 15},
                },
            },
        },
        {
            "type": "assistant",
            "uuid": "a-2",
            "isSidechain": False,
            "requestRef": "req-1",
            "timestamp": "2026-11-21T10:00:03Z",
            "message": {
                "id": "msg_1",
                "model": "claude-opus-5-5",
                "role": "assistant",
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu-1",
                        "name": "Bash",
                        "input": {"command": "echo hi"},
                    }
                ],
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 500,
                    "output_tokens": 40,
                    "output_tokens_details": {"thinking_tokens": 15},
                },
            },
        },
        # Helper query (must be ignored)
        {
            "type": "api-request",
            "id": "req-title",
            "querySource": "title_generator",
            "shapeHash": "shape-1",
            "timestamp": "2026-11-21T10:00:03Z",
            "params": {"model": "claude-haiku-5-5"},
            "keep": 0,
            "tail": [],
        },
    ]
    if include_second_call:
        records.extend(
            [
                {
                    "type": "user",
                    "uuid": "u-tool",
                    "isSidechain": False,
                    "timestamp": "2026-11-21T10:00:04Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "tu-1", "content": "hi"}
                        ],
                    },
                },
                {
                    "type": "api-request",
                    "id": "req-2",
                    "querySource": "sdk",
                    "shapeHash": "shape-1",
                    "timestamp": "2026-11-21T10:00:05Z",
                    "params": {"model": "claude-opus-5-5"},
                    "keep": 2,
                    "tail": [],
                },
                {
                    "type": "assistant",
                    "uuid": "a-3",
                    "isSidechain": False,
                    "requestRef": "req-2",
                    "timestamp": "2026-11-21T10:00:06Z",
                    "message": {
                        "id": "msg_2",
                        "model": "claude-opus-5-5",
                        "role": "assistant",
                        "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": "All good."}],
                        "usage": {
                            "input_tokens": 5,
                            "cache_read_input_tokens": 600,
                            "output_tokens": 20,
                        },
                    },
                },
            ]
        )
    return records


def test_reads_modern_claude_session_with_shape_and_blobs() -> None:
    cmd = str(uuid4())
    capture = mc.read_turn_model_calls(
        _modern_records(cmd), command_ids=(cmd,), turn_index=0, turn_id=uuid4()
    )

    assert capture is not None
    assert capture.unrecorded == ()
    assert len(capture.calls) == 2

    sec = {s.digest: s for s in capture.sections}
    c0, c1 = capture.calls
    assert c0.model == "claude-opus-5-5"
    assert c0.response_id == "msg_1"
    assert c0.usage is not None
    assert c0.usage.input_tokens == 510
    assert c0.usage.cached_input_tokens == 500
    assert c0.usage.reasoning_output_tokens == 15
    assert [sec[d].kind for d in c0.input[:2]] == [
        PromptSectionKind.INSTRUCTIONS,
        PromptSectionKind.TOOLS,
    ]
    assert "System reminder" in [sec[d].title for d in c0.input]

    assert c1.response_id == "msg_2"
    assert c1.usage is not None
    assert c1.usage.input_tokens == 605
    assert [sec[d].title for d in c1.input[-3:]] == ["Reasoning", "Bash", "Bash output"]
    assert c1.input[0] == c0.input[0]
    assert c1.input[1] == c0.input[1]


def test_fallback_without_api_request_marks_instructions_and_tools_unrecorded() -> None:
    cmd = str(uuid4())
    records = [
        {
            "type": "user",
            "uuid": cmd,
            "isSidechain": False,
            "timestamp": "2026-11-21T10:00:00Z",
            "message": {"role": "user", "content": "hello"},
        },
        {
            "type": "assistant",
            "uuid": "a-1",
            "isSidechain": False,
            "timestamp": "2026-11-21T10:00:01Z",
            "message": {
                "id": "msg_1",
                "model": "claude-opus-5-5",
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "hi"}],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        },
    ]
    capture = mc.read_turn_model_calls(records, command_ids=(cmd,), turn_index=0, turn_id=uuid4())
    assert capture is not None
    assert capture.unrecorded == (PromptSectionKind.INSTRUCTIONS, PromptSectionKind.TOOLS)
    assert len(capture.calls) == 1


async def test_adapter_reads_redacted_calls_and_handles_missing_and_corrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(mc, "_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(mc, "_POLL_SECONDS", 0.01)

    adapter = ClaudeAdapter()
    assert isinstance(adapter, ModelCallReader)
    adapter.set_redaction_patterns(("s3cr3t",))
    session = _session("claude-sess-1")

    unknown = await adapter.turn_model_calls(session, uuid4())
    assert unknown.status is TurnModelCallsStatus.UNAVAILABLE

    t0 = uuid4()
    cmd = str(uuid4())
    adapter._turn_commands[t0] = [cmd]
    adapter._turns.begin(t0)

    async def _write_late() -> None:
        await asyncio.sleep(0.03)
        _write_jsonl(tmp_path, "claude-sess-1", _modern_records(cmd))

    writer = asyncio.create_task(_write_late())
    report = await adapter.turn_model_calls(session, t0)
    await writer

    assert report.status is TurnModelCallsStatus.RECORDED
    assert report.capture is not None
    assert all("s3cr3t" not in s.text for s in report.capture.sections)
    assert any("[REDACTED]" in s.text for s in report.capture.sections)
    assert mc.count_turns("claude-sess-1") == 1

    # Corrupt file returns UNAVAILABLE
    bad = tmp_path / "projects" / "-workspace" / "bad-sess.jsonl"
    bad.write_text("{not-json\n", encoding="utf-8")
    t_bad = uuid4()
    adapter._turn_commands[t_bad] = [str(uuid4())]
    adapter._turns.reset()
    adapter._turns.begin(t_bad)
    corrupt = await adapter.turn_model_calls(_session("bad-sess"), t_bad)
    assert corrupt.status is TurnModelCallsStatus.UNAVAILABLE


def test_unfinished_tool_use_turn_returns_none_and_redaction_preserves_json_structure() -> None:
    cmd = str(uuid4())
    # Call 0 ended with stop_reason="tool_use" and call 1 hasn't flushed yet -> must wait.
    assert (
        mc.read_turn_model_calls(
            _modern_records(cmd, include_second_call=False),
            command_ids=(cmd,),
            turn_index=0,
            turn_id=uuid4(),
        )
        is None
    )
    # Redacting a pattern matching JSON structural words ("user", "type") must not break parsing.
    capture = mc.read_turn_model_calls(
        _modern_records(cmd),
        command_ids=(cmd,),
        turn_index=0,
        turn_id=uuid4(),
        redaction_patterns=("user", "type", "s3cr3t"),
    )
    assert capture is not None
    assert len(capture.calls) == 2
    assert all("s3cr3t" not in s.text for s in capture.sections)
