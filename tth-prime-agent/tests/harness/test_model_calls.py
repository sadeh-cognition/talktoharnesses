"""Reading a turn's model calls back from Prime Agent's session JSONL file."""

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

from tth_prime_agent.harness import model_calls as mc
from tth_prime_agent.harness.adapter import PrimeAgentAdapter


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _session(session_file: str) -> HarnessSession:
    return HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.PRIME_AGENT,
        native_session_id=session_file,
    )


def _sample_records() -> list[dict[str, Any]]:
    return [
        {"type": "session", "version": 3, "id": "s-1", "timestamp": "2026-10-31T10:00:00Z"},
        {
            "type": "custom_message",
            "customType": "harness_digest",
            "content": "Digest context",
            "timestamp": "2026-10-31T10:00:00Z",
        },
        {
            "type": "message",
            "timestamp": "2026-10-31T10:00:01Z",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "Compute with secret=xyz123"}],
                "timestamp": 1793440801000,
            },
        },
        {
            "type": "message",
            "timestamp": "2026-10-31T10:00:03Z",
            "message": {
                "role": "assistant",
                "provider": "prime-inference",
                "model": "z-ai/glm-5.2",
                "responseId": "resp-1",
                "stopReason": "toolUse",
                "content": [
                    {"type": "thinking", "thinking": "Run python"},
                    {
                        "type": "toolCall",
                        "id": "tc-1",
                        "name": "ipython",
                        "arguments": {"code": "1+1"},
                    },
                ],
                "usage": {"input": 1000, "cacheRead": 500, "output": 50, "totalTokens": 1550},
            },
        },
        {
            "type": "message",
            "timestamp": "2026-10-31T10:00:04Z",
            "message": {
                "role": "toolResult",
                "toolCallId": "tc-1",
                "toolName": "ipython",
                "content": [{"type": "text", "text": "2"}],
            },
        },
        {
            "type": "message",
            "timestamp": "2026-10-31T10:00:06Z",
            "message": {
                "role": "assistant",
                "provider": "prime-inference",
                "model": "z-ai/glm-5.2",
                "responseId": "resp-2",
                "stopReason": "stop",
                "content": [{"type": "text", "text": "The answer is 2."}],
                "usage": {"input": 200, "cacheRead": 1500, "output": 20, "totalTokens": 1720},
            },
        },
    ]


def test_reads_multi_call_turn_with_tool_and_steer_range() -> None:
    records = _sample_records()
    capture = mc.read_turn_model_calls(
        records, start_user_index=0, end_user_index=0, turn_id=uuid4()
    )

    assert capture is not None
    assert capture.unrecorded == (PromptSectionKind.INSTRUCTIONS, PromptSectionKind.TOOLS)
    assert len(capture.calls) == 2

    sec = {s.digest: s for s in capture.sections}
    c0, c1 = capture.calls
    assert c0.model == "prime-inference/z-ai/glm-5.2"
    assert c0.response_id == "resp-1"
    assert c0.usage is not None
    assert c0.usage.input_tokens == 1500
    assert c0.usage.cached_input_tokens == 500
    assert c0.usage.total_tokens == 1550
    assert [sec[d].title for d in c0.input] == ["Harness digest", "User message"]

    assert c1.response_id == "resp-2"
    assert c1.usage is not None
    assert c1.usage.input_tokens == 1700
    assert [sec[d].title for d in c1.input] == [
        "Harness digest",
        "User message",
        "Reasoning",
        "ipython",
        "ipython output",
    ]
    assert c1.input[:2] == c0.input


def test_unfinished_tool_use_turn_returns_none() -> None:
    records = _sample_records()[:4]  # ends on stopReason="toolUse"
    assert (
        mc.read_turn_model_calls(records, start_user_index=0, end_user_index=0, turn_id=uuid4())
        is None
    )


async def test_adapter_reads_redacted_calls_and_handles_missing_and_corrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(mc, "_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(mc, "_POLL_SECONDS", 0.01)

    session_file = tmp_path / "sess.jsonl"
    adapter = PrimeAgentAdapter()
    assert isinstance(adapter, ModelCallReader)
    adapter.set_redaction_patterns(("xyz123",))
    session = _session(str(session_file))

    unknown = await adapter.turn_model_calls(session, uuid4())
    assert unknown.status is TurnModelCallsStatus.UNAVAILABLE

    t0 = uuid4()
    adapter._turns.begin(t0)

    async def _write_late() -> None:
        await asyncio.sleep(0.03)
        _write_jsonl(session_file, _sample_records())

    writer = asyncio.create_task(_write_late())
    report = await adapter.turn_model_calls(session, t0)
    await writer

    assert report.status is TurnModelCallsStatus.RECORDED
    assert report.capture is not None
    assert all("xyz123" not in s.text for s in report.capture.sections)
    assert any("[REDACTED]" in s.text for s in report.capture.sections)
    assert mc.count_user_messages(session_file) == 1

    # Corrupt file returns UNAVAILABLE
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{corrupt\n", encoding="utf-8")
    t_bad = uuid4()
    adapter._turns.reset()
    adapter._turns.begin(t_bad)
    corrupt = await adapter.turn_model_calls(_session(str(bad)), t_bad)
    assert corrupt.status is TurnModelCallsStatus.UNAVAILABLE


def test_turn_index_tracker_seeds_rolls_back_and_extends() -> None:
    from tth_prime_agent.shared.model_calls import TurnIndexTracker

    tracker = TurnIndexTracker()
    tracker.seed(2)
    t_fail = uuid4()
    assert tracker.begin(t_fail).start == 2
    tracker.rollback(t_fail)
    assert tracker.get(t_fail) is None

    t_ok = uuid4()
    rng = tracker.begin(t_ok)
    assert (rng.start, rng.end) == (2, 2)
    tracker.extend(t_ok)
    assert (rng.start, rng.end) == (2, 3)

    t_next = uuid4()
    assert tracker.index_of(t_next) is None
    assert tracker.begin(t_next).start == 4
