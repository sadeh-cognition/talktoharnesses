"""Reading a turn's model calls back from Muse Code's session journal."""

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

from tth_muse.harness import model_calls as mc
from tth_muse.harness.adapter import MuseAdapter


def _write_journal(data_dir: Path, session_id: str, records: list[dict[str, Any]]) -> Path:
    path = data_dir / "muse" / "sessions" / "2026" / "11" / "22" / session_id / "session.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _session(session_id: str = "muse-sess-1") -> HarnessSession:
    return HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.MUSE,
        native_session_id=session_id,
    )


def _run_event(run_id: str, seq: int, recorded_at: int, event: dict[str, Any]) -> dict[str, Any]:
    return {
        "sequence": seq,
        "recorded_at": recorded_at,
        "payload_type": "runtime.session",
        "payload": {"kind": "run", "run_id": run_id, "event": event},
    }


def _sample_records(run_id: str, *, ended: bool = True) -> list[dict[str, Any]]:
    t0 = 1_788_641_918_000_000
    records: list[dict[str, Any]] = [
        {
            "sequence": 1,
            "recorded_at": t0,
            "payload_type": "run.model.configured",
            "payload": {
                "kind": "run_model",
                "record": {"run_stream": {"id": run_id}, "model_id": "muse-spark-1.3"},
            },
        },
        _run_event(run_id, 2, t0 + 1000, {"kind": "started", "prompt": "Check secret=muse777"}),
        _run_event(
            run_id,
            3,
            t0 + 2000,
            {
                "kind": "model_request_configured",
                "base_instructions": "You are Muse Code.",
                "run_context_messages": [
                    {"id": "workspace_identity", "role": "developer", "text": "Workspace: /repo"},
                    {"id": "rules_file", "role": "developer", "text": "Follow AGENTS.md"},
                ],
            },
        ),
        _run_event(run_id, 4, t0 + 3000, {"kind": "model_input_trace_recorded", "model_step": 0}),
        _run_event(
            run_id, 5, t0 + 4000, {"kind": "model_response_created", "response_id": "resp-1"}
        ),
        _run_event(
            run_id,
            6,
            t0 + 5000,
            {"kind": "reasoning_committed", "text": "", "encrypted_content": "abc123"},
        ),
        _run_event(
            run_id, 7, t0 + 6000, {"kind": "assistant_message_committed", "text": "Running bash."}
        ),
        _run_event(
            run_id,
            8,
            t0 + 7000,
            {
                "kind": "model_completed",
                "model": "muse-spark-1.3",
                "usage": {
                    "input_tokens": 2000,
                    "cache_read_tokens": 0,
                    "output_tokens": 100,
                    "reasoning_tokens": 40,
                },
            },
        ),
        # Muse commits assistant_tool_calls AFTER model_completed: must NOT open a phantom call.
        _run_event(
            run_id,
            9,
            t0 + 8000,
            {
                "kind": "assistant_tool_calls_committed",
                "response_id": "resp-1",
                "tool_calls": [{"call_id": "c1", "name": "bash", "args": '{"command":"ls"}'}],
            },
        ),
        _run_event(
            run_id,
            10,
            t0 + 9000,
            {
                "kind": "tool_result_batch_committed",
                "results": [{"tool_call_id": "c1", "text": "a.py"}],
            },
        ),
        _run_event(
            run_id,
            11,
            t0 + 10000,
            {
                "kind": "reminder_installed",
                "delivery_role": "developer",
                "rendered_text": "<system-reminder>Verify output.</system-reminder>",
            },
        ),
        _run_event(run_id, 12, t0 + 11000, {"kind": "model_input_trace_recorded", "model_step": 1}),
        _run_event(
            run_id, 13, t0 + 12000, {"kind": "model_response_created", "response_id": "resp-2"}
        ),
        _run_event(
            run_id, 14, t0 + 13000, {"kind": "assistant_message_committed", "text": "Done."}
        ),
        _run_event(
            run_id,
            15,
            t0 + 14000,
            {
                "kind": "model_completed",
                "model": "muse-spark-1.3",
                "usage": {
                    "input_tokens": 2400,
                    "cache_read_tokens": 1900,
                    "output_tokens": 20,
                    "reasoning_tokens": 0,
                },
            },
        ),
    ]
    if ended:
        records.append(
            _run_event(run_id, 16, t0 + 15000, {"kind": "terminal", "terminal": "completed"})
        )
    return records


def test_reads_multi_call_muse_run_without_phantom_calls() -> None:
    capture = mc.read_turn_model_calls(
        _sample_records("run-1"), run_ids=("run-1",), turn_id=uuid4()
    )

    assert capture is not None
    assert capture.unrecorded == (PromptSectionKind.TOOLS,)
    assert len(capture.calls) == 2

    sec = {s.digest: s for s in capture.sections}
    c0, c1 = capture.calls
    assert c0.model == "muse-spark-1.3"
    assert c0.response_id == "resp-1"
    assert c0.usage is not None
    assert c0.usage.input_tokens == 2000
    assert c0.usage.reasoning_output_tokens == 40
    assert [sec[d].title for d in c0.input] == [
        "Base instructions",
        "Workspace identity",
        "Rules file",
        "User message",
    ]

    assert c1.response_id == "resp-2"
    assert c1.usage is not None
    assert c1.usage.input_tokens == 2400
    assert c1.usage.cached_input_tokens == 1900
    assert [sec[d].title for d in c1.input] == [
        "Base instructions",
        "Workspace identity",
        "Rules file",
        "User message",
        "Reasoning",
        "Assistant message",
        "bash",
        "bash output",
        "System reminder",
    ]
    assert c1.input[:4] == c0.input


def test_unfinished_run_returns_none() -> None:
    assert (
        mc.read_turn_model_calls(
            _sample_records("run-1", ended=False), run_ids=("run-1",), turn_id=uuid4()
        )
        is None
    )


async def test_adapter_reads_redacted_calls_and_handles_missing_and_corrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(mc, "_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(mc, "_POLL_SECONDS", 0.01)

    adapter = MuseAdapter()
    assert isinstance(adapter, ModelCallReader)
    adapter.set_redaction_patterns(("muse777",))
    session = _session("muse-sess-1")

    unknown = await adapter.turn_model_calls(session, uuid4())
    assert unknown.status is TurnModelCallsStatus.UNAVAILABLE

    t0 = uuid4()
    adapter._turn_run_ids[t0] = ["run-1"]

    async def _write_late() -> None:
        await asyncio.sleep(0.03)
        _write_journal(tmp_path, "muse-sess-1", _sample_records("run-1"))

    writer = asyncio.create_task(_write_late())
    report = await adapter.turn_model_calls(session, t0)
    await writer

    assert report.status is TurnModelCallsStatus.RECORDED
    assert report.capture is not None
    assert all("muse777" not in s.text for s in report.capture.sections)
    assert any("[REDACTED]" in s.text for s in report.capture.sections)

    # Corrupt file returns UNAVAILABLE
    bad = tmp_path / "muse" / "sessions" / "2026" / "11" / "22" / "bad-sess" / "session.jsonl"
    bad.parent.mkdir(parents=True)
    bad.write_text("{bad\n", encoding="utf-8")
    t_bad = uuid4()
    adapter._turn_run_ids[t_bad] = ["run-bad"]
    corrupt = await adapter.turn_model_calls(_session("bad-sess"), t_bad)
    assert corrupt.status is TurnModelCallsStatus.UNAVAILABLE
