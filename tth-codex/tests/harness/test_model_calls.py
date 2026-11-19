"""CodexAdapter.turn_model_calls: a turn's model calls read from its rollout file."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from tth_types.adapter import HarnessSession, ModelCallReader, StartSessionRequest, TurnRequest
from tth_types.model_calls import TurnModelCallsStatus

from tests.harness.fakes import FakeCodex, harness_config
from tests.releases import compatible_release, launch_snapshot
from tth_codex.harness import rollout as rollout_mod
from tth_codex.harness.adapter import CodexAdapter


async def _started(
    monkeypatch: pytest.MonkeyPatch, home: Path
) -> tuple[CodexAdapter, HarnessSession]:
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(rollout_mod, "_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(rollout_mod, "_POLL_SECONDS", 0.01)
    adapter = CodexAdapter(client_factory=FakeCodex)
    adapter._release = compatible_release()
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=harness_config(),
            launch=launch_snapshot(),
        )
    )
    return adapter, session


async def _submit(adapter: CodexAdapter, session: HarnessSession) -> UUID:
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hello"))
    return turn_id


def _records(native_turn_id: str, *, ended: bool = True) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = [
        {"timestamp": "2026-11-19T10:00:00Z", "type": "session_meta", "payload": {}},
        {
            "timestamp": "2026-11-19T10:00:01Z",
            "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": native_turn_id},
        },
        {
            "timestamp": "2026-11-19T10:00:02Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hello"}],
            },
        },
        {
            "timestamp": "2026-11-19T10:00:03Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "hi"}],
            },
        },
        {
            "timestamp": "2026-11-19T10:00:04Z",
            "type": "token_usage_record",
            "payload": {
                "turn_id": native_turn_id,
                "response_id": "resp-1",
                "usage": {"input_tokens": 10, "cached_input_tokens": 4},
            },
        },
    ]
    if ended:
        records.append(_end(native_turn_id))
    return records


def _end(native_turn_id: str) -> dict[str, Any]:
    return {
        "timestamp": "2026-11-19T10:00:05Z",
        "type": "event_msg",
        "payload": {"type": "task_complete", "turn_id": native_turn_id},
    }


def _write(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


def _rollout(home: Path, thread_id: str) -> Path:
    return (
        home / "sessions" / "2026" / "11" / "19" / f"rollout-2026-11-19T10-00-00-{thread_id}.jsonl"
    )


async def test_the_adapter_reads_an_ended_turns_calls_by_its_codex_turn_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, session = await _started(monkeypatch, tmp_path)
    assert isinstance(adapter, ModelCallReader)
    turn_id = await _submit(adapter, session)
    assert session.native_session_id is not None
    # The fake SDK names a thread's first turn "turn-1".
    _write(_rollout(tmp_path, session.native_session_id), _records("turn-1"))

    report = await adapter.turn_model_calls(session, turn_id)

    assert report.status is TurnModelCallsStatus.RECORDED
    assert report.capture is not None
    assert report.capture.turn_id == turn_id
    (call,) = report.capture.calls
    assert call.response_id == "resp-1"
    assert call.usage is not None and call.usage.cached_input_tokens == 4
    assert [section.text for section in report.capture.sections] == ["hello"]
    await adapter.close(session)


async def test_the_adapter_reads_the_path_codex_reported_for_the_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, session = await _started(monkeypatch, tmp_path / "home")
    turn_id = await _submit(adapter, session)
    assert session.native_session_id is not None
    reported = _write(tmp_path / "elsewhere" / "thread.jsonl", _records("turn-1"))
    records = adapter._thread_records()
    assert records is not None
    records.thread_paths[session.native_session_id] = str(reported)

    report = await adapter.turn_model_calls(session, turn_id)

    assert report.status is TurnModelCallsStatus.RECORDED
    await adapter.close(session)


async def test_the_adapter_waits_for_a_turn_end_codex_writes_late(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, session = await _started(monkeypatch, tmp_path)
    turn_id = await _submit(adapter, session)
    assert session.native_session_id is not None
    path = _write(_rollout(tmp_path, session.native_session_id), _records("turn-1", ended=False))

    async def finish() -> None:
        await asyncio.sleep(0.1)
        with path.open("a") as handle:
            handle.write(json.dumps(_end("turn-1")) + "\n")

    writer = asyncio.create_task(finish())
    report = await adapter.turn_model_calls(session, turn_id)
    await writer

    assert report.status is TurnModelCallsStatus.RECORDED
    await adapter.close(session)


async def test_the_adapter_gives_up_on_a_turn_that_never_ends_in_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, session = await _started(monkeypatch, tmp_path)
    monkeypatch.setattr(rollout_mod, "_WAIT_SECONDS", 0.05)
    turn_id = await _submit(adapter, session)
    assert session.native_session_id is not None

    missing = await adapter.turn_model_calls(session, turn_id)
    assert missing.status is TurnModelCallsStatus.UNAVAILABLE
    assert missing.reason == "Codex's session record of the thread was not found."

    _write(_rollout(tmp_path, session.native_session_id), _records("turn-1", ended=False))
    unended = await adapter.turn_model_calls(session, turn_id)
    assert unended.status is TurnModelCallsStatus.UNAVAILABLE
    assert unended.reason == "Codex's session record never showed the turn ending."
    await adapter.close(session)


async def test_the_adapter_answers_unavailable_for_unknown_turns_and_bad_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, session = await _started(monkeypatch, tmp_path)
    unknown = await adapter.turn_model_calls(session, uuid4())
    assert unknown.status is TurnModelCallsStatus.UNAVAILABLE
    assert unknown.reason == "The turn is not one this Codex session ran."

    turn_id = await _submit(adapter, session)
    assert session.native_session_id is not None
    path = _rollout(tmp_path, session.native_session_id)
    path.parent.mkdir(parents=True)
    path.write_text("not json\n")
    broken = await adapter.turn_model_calls(session, turn_id)
    assert broken.status is TurnModelCallsStatus.UNAVAILABLE
    assert broken.reason == "Codex's session record could not be read."
    await adapter.close(session)


async def test_the_adapter_redacts_the_calls_it_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, session = await _started(monkeypatch, tmp_path)
    adapter.set_redaction_patterns(("hel",))
    turn_id = await _submit(adapter, session)
    assert session.native_session_id is not None
    _write(_rollout(tmp_path, session.native_session_id), _records("turn-1"))

    report = await adapter.turn_model_calls(session, turn_id)

    assert report.capture is not None
    (section,) = report.capture.sections
    assert section.text == "[REDACTED]lo"
    assert report.capture.calls[0].input == (section.digest,)
    await adapter.close(session)
