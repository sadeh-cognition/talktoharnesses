"""Reading a turn's model calls back from Grok CLI's session directory."""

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

from tth_grok.harness import model_calls as mc
from tth_grok.harness.adapter import GrokAdapter


def _write_session_dir(
    home: Path,
    session_id: str,
    *,
    chat: list[dict[str, Any]],
    events: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    usage: dict[str, Any] | None = None,
) -> Path:
    sdir = home / "sessions" / "%2Fworkspace" / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "chat_history.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in chat), encoding="utf-8"
    )
    (sdir / "events.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in events), encoding="utf-8"
    )
    if tools is not None:
        (sdir / "tool_definitions.json").write_text(json.dumps(tools), encoding="utf-8")
    if usage is not None:
        (sdir / "usage.json").write_text(json.dumps(usage), encoding="utf-8")
    return sdir


def _session(session_id: str = "grok-sess-1") -> HarnessSession:
    return HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.GROK,
        native_session_id=session_id,
    )


def test_reads_multi_call_grok_turn_keeping_reasoning_out_of_own_call_input() -> None:
    chat: list[dict[str, Any]] = [
        {"type": "system", "content": "You are Grok."},
        {"type": "user", "content": [{"type": "text", "text": "<user_info>\nLinux\n</user_info>"}]},
        {
            "type": "user",
            "content": [{"type": "text", "text": "<user_query>\nCheck file\n</user_query>"}],
        },
        {
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "Need to read file."}],
        },
        {
            "type": "assistant",
            "content": "Reading file.",
            "model_id": "grok-4.7-build",
            "tool_calls": [{"id": "c1", "name": "read_file", "arguments": '{"path":"a.py"}'}],
        },
        {"type": "tool_result", "tool_call_id": "c1", "content": "print(1)"},
        {
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "Got file."}],
        },
        {"type": "assistant", "content": "It prints 1.", "model_id": "grok-4.7-build"},
    ]
    events = [
        {
            "ts": "2026-10-31T10:00:00Z",
            "type": "turn_started",
            "turn_number": 0,
            "model_id": "grok-4.7",
        },
        {"ts": "2026-10-31T10:00:01Z", "type": "loop_started", "loop_index": 0},
        {"ts": "2026-10-31T10:00:03Z", "type": "tool_started", "tool_name": "read_file"},
        {"ts": "2026-10-31T10:00:04Z", "type": "loop_started", "loop_index": 1},
        {"ts": "2026-10-31T10:00:06Z", "type": "turn_ended", "outcome": "completed"},
    ]
    tools = [{"type": "function", "function": {"name": "read_file"}}]

    capture = mc.read_turn_model_calls(
        chat, events, turn_index=0, turn_id=uuid4(), tool_definitions=tools
    )

    assert capture is not None
    assert capture.unrecorded == ()
    assert len(capture.calls) == 2

    sec = {s.digest: s for s in capture.sections}
    c0, c1 = capture.calls
    assert c0.model == "grok-4.7-build"
    assert c0.usage is None  # multi-call turn: no synthetic per-call split
    assert [sec[d].title for d in c0.input] == [
        "Tools",
        "Base instructions",
        "User info",
        "User message",
    ]
    assert [sec[d].title for d in c1.input] == [
        "Tools",
        "Base instructions",
        "User info",
        "User message",
        "Reasoning",
        "Assistant message",
        "read_file",
        "read_file output",
    ]
    assert c1.input[:4] == c0.input


def test_single_call_turn_attaches_turn_usage() -> None:
    chat = [
        {"type": "system", "content": "You are Grok."},
        {"type": "user", "content": [{"type": "text", "text": "<user_query>\nhi\n</user_query>"}]},
        {"type": "assistant", "content": "hello", "model_id": "grok-4.7-build"},
    ]
    events = [
        {
            "ts": "2026-10-31T10:00:00Z",
            "type": "turn_started",
            "turn_number": 0,
            "model_id": "grok-4.7",
        },
        {"ts": "2026-10-31T10:00:01Z", "type": "loop_started", "loop_index": 0},
        {"ts": "2026-10-31T10:00:02Z", "type": "turn_ended", "outcome": "completed"},
    ]
    usage_doc = {
        "turns": [
            {
                "turnNumber": 1,
                "modelCalls": 1,
                "inputTokens": 500,
                "cachedReadTokens": 100,
                "outputTokens": 20,
                "reasoningTokens": 5,
                "totalTokens": 520,
            }
        ]
    }
    capture = mc.read_turn_model_calls(
        chat, events, turn_index=0, turn_id=uuid4(), usage_doc=usage_doc
    )
    assert capture is not None
    assert capture.unrecorded == (PromptSectionKind.TOOLS,)
    assert len(capture.calls) == 1
    assert capture.calls[0].usage is not None
    assert capture.calls[0].usage.input_tokens == 500
    assert capture.calls[0].usage.cached_input_tokens == 100
    assert capture.calls[0].usage.output_tokens == 20


async def test_adapter_reads_redacted_calls_and_handles_missing_and_corrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.setattr(mc, "_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(mc, "_POLL_SECONDS", 0.01)

    adapter = GrokAdapter()
    assert isinstance(adapter, ModelCallReader)
    adapter.set_redaction_patterns(("supersecret",))
    session = _session("grok-sess-1")

    unknown = await adapter.turn_model_calls(session, uuid4())
    assert unknown.status is TurnModelCallsStatus.UNAVAILABLE

    t0 = uuid4()
    adapter._turns.begin(t0)

    async def _write_late() -> None:
        await asyncio.sleep(0.03)
        _write_session_dir(
            tmp_path,
            "grok-sess-1",
            chat=[
                {"type": "system", "content": "You are Grok."},
                {"type": "user", "content": [{"type": "text", "text": "token=supersecret"}]},
                {"type": "assistant", "content": "ok", "model_id": "grok-4.7"},
            ],
            events=[
                {
                    "ts": "2026-10-31T10:00:00Z",
                    "type": "turn_started",
                    "turn_number": 0,
                    "model_id": "grok-4.7",
                },
                {"ts": "2026-10-31T10:00:01Z", "type": "loop_started", "loop_index": 0},
                {"ts": "2026-10-31T10:00:02Z", "type": "turn_ended", "outcome": "completed"},
            ],
            tools=[{"type": "function", "function": {"name": "shell"}}],
        )

    writer = asyncio.create_task(_write_late())
    report = await adapter.turn_model_calls(session, t0)
    await writer

    assert report.status is TurnModelCallsStatus.RECORDED
    assert report.capture is not None
    assert all("supersecret" not in s.text for s in report.capture.sections)
    assert any("[REDACTED]" in s.text for s in report.capture.sections)
    assert mc.count_turns("grok-sess-1") == 1

    # Corrupt file returns UNAVAILABLE
    bad_dir = tmp_path / "sessions" / "%2Fworkspace" / "bad-sess"
    bad_dir.mkdir(parents=True)
    (bad_dir / "events.jsonl").write_text("{bad\n", encoding="utf-8")
    (bad_dir / "chat_history.jsonl").write_text("{bad\n", encoding="utf-8")
    t_bad = uuid4()
    adapter._turns.reset()
    adapter._turns.begin(t_bad)
    corrupt = await adapter.turn_model_calls(_session("bad-sess"), t_bad)
    assert corrupt.status is TurnModelCallsStatus.UNAVAILABLE


def test_aborted_earlier_turn_loop_does_not_shift_later_turn_alignment() -> None:
    chat = [
        {"type": "system", "content": "You are Grok."},
        {
            "type": "user",
            "content": [{"type": "text", "text": "<user_query>\nfail\n</user_query>"}],
        },
        # Turn 0 aborted before writing an assistant row; turn 1 succeeded.
        {"type": "user", "content": [{"type": "text", "text": "<user_query>\nok\n</user_query>"}]},
        {"type": "assistant", "content": "done", "model_id": "grok-4.7-build"},
    ]
    events = [
        {"ts": "2026-10-31T10:00:00Z", "type": "turn_started", "turn_number": 0, "model_id": "m0"},
        {"ts": "2026-10-31T10:00:01Z", "type": "loop_started", "loop_index": 0},
        {"ts": "2026-10-31T10:00:02Z", "type": "turn_ended", "outcome": "failed"},
        {"ts": "2026-10-31T10:00:10Z", "type": "turn_started", "turn_number": 1, "model_id": "m1"},
        {"ts": "2026-10-31T10:00:11Z", "type": "loop_started", "loop_index": 0},
        {"ts": "2026-10-31T10:00:12Z", "type": "turn_ended", "outcome": "completed"},
    ]
    # usage.json only recorded turnNumber=1 -> must not attach turn 1 usage to turn_index=1.
    usage_doc = {"turns": [{"turnNumber": 1, "modelCalls": 1, "inputTokens": 999}]}
    capture = mc.read_turn_model_calls(
        chat, events, turn_index=1, turn_id=uuid4(), usage_doc=usage_doc
    )
    assert capture is not None
    assert len(capture.calls) == 1
    assert capture.calls[0].sent_at is not None
    assert capture.calls[0].sent_at.second == 11
    assert capture.calls[0].usage is None


def test_synthetic_system_reminder_user_entries_do_not_shift_turn_indices() -> None:
    """Grok 1.0.98 writes synthetic_reason=system_reminder user entries before turns."""
    chat: list[dict[str, Any]] = [
        {"type": "system", "content": "You are Grok 4.7."},
        {"type": "user", "content": [{"type": "text", "text": "<user_info>\nLinux\n</user_info>"}]},
        {
            "type": "user",
            "content": [
                {"type": "text", "text": "<system-reminder>\nWorkflows\n</system-reminder>"}
            ],
            "synthetic_reason": "system_reminder",
        },
        {
            "type": "user",
            "content": [{"type": "text", "text": "Injected context note"}],
            "synthetic_reason": "context_injection",
        },
        {
            "type": "user",
            "content": [{"type": "text", "text": "<user_query>\nFirst\n</user_query>"}],
            "prompt_index": 0,
        },
        {"type": "assistant", "content": "ONE", "model_id": "grok-4.7-build"},
        {
            # Untagged synthetic_reason absent: <system-reminder> prefix alone is non-turn.
            "type": "user",
            "content": [{"type": "text", "text": "<system-reminder>\nSkills\n</system-reminder>"}],
        },
        {
            "type": "user",
            "content": [{"type": "text", "text": "<user_query>\nSecond\n</user_query>"}],
            "prompt_index": 1,
        },
        {"type": "assistant", "content": "TWO", "model_id": "grok-4.7-build"},
    ]
    events = [
        {
            "ts": "2026-12-02T21:42:14Z",
            "type": "turn_started",
            "turn_number": 0,
            "model_id": "grok-4.7",
        },
        {"ts": "2026-12-02T21:42:15Z", "type": "loop_started", "loop_index": 0},
        {"ts": "2026-12-02T21:42:17Z", "type": "turn_ended", "outcome": "completed"},
        {
            "ts": "2026-12-02T21:42:18Z",
            "type": "turn_started",
            "turn_number": 1,
            "model_id": "grok-4.7",
        },
        {"ts": "2026-12-02T21:42:19Z", "type": "loop_started", "loop_index": 0},
        {"ts": "2026-12-02T21:42:20Z", "type": "turn_ended", "outcome": "completed"},
    ]

    turn0 = mc.read_turn_model_calls(chat, events, turn_index=0, turn_id=uuid4())
    assert turn0 is not None
    assert len(turn0.calls) == 1
    sec0 = {s.digest: s for s in turn0.sections}
    assert [sec0[d].title for d in turn0.calls[0].input] == [
        "Base instructions",
        "User info",
        "System reminder",
        "User message",
        "User message",
    ]
    assert any("First" in sec0[d].text for d in turn0.calls[0].input)

    turn1 = mc.read_turn_model_calls(chat, events, turn_index=1, turn_id=uuid4())
    assert turn1 is not None
    assert len(turn1.calls) == 1
    sec1 = {s.digest: s for s in turn1.sections}
    assert [sec1[d].title for d in turn1.calls[0].input] == [
        "Base instructions",
        "User info",
        "System reminder",
        "User message",
        "User message",
        "Assistant message",
        "System reminder",
        "User message",
    ]
    assert any("Second" in sec1[d].text for d in turn1.calls[0].input)
