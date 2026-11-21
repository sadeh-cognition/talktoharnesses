"""Provider session records the live gate reads as evidence of a turn's model and effort.

The records follow what Codex 0.159.2, Grok 1.0.70, Prime Agent 0.7.1 and
Muse Code 1.4.13 wrote in live sandboxes on 2026-10-26.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from tests.live import native_records
from tests.live.gate import exercise_model_override
from tests.live.helpers import LiveStream
from tests.live.native_records import (
    NativeSession,
    codex_records,
    grok_records,
    grok_session,
    muse_records,
    prime_agent_records,
    session_files,
)

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.events import (
    ConversationEvent,
    TurnCompletedPayload,
    TurnStartedPayload,
)
from talktoharnesses.domain.models import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessModelInfo,
)


def test_codex_records_each_turn_context() -> None:
    def context(model: str, effort: str | None) -> dict[str, Any]:
        return {"type": "turn_context", "payload": {"model": model, "effort": effort}}

    rollout = [
        {"type": "session_meta", "payload": {"cli_version": "0.159.2"}},
        {"type": "event_msg", "payload": {"type": "task_started"}},
        context("gpt-6-astra", None),
        {"type": "response_item", "payload": {"type": "message"}},
        context("gpt-6.1-sol", "low"),
    ]
    assert codex_records(rollout) == NativeSession(
        turn_models=("gpt-6-astra", "gpt-6.1-sol"), efforts=(None, "low")
    )


def test_grok_records_turn_models_and_reply_efforts() -> None:
    events = [
        {"type": "turn_started", "turn_number": 0, "model_id": "grok-4.7"},
        {"type": "loop_started", "loop_index": 0},
        {"type": "turn_started", "turn_number": 1, "model_id": "grok-4.7-build-fast"},
    ]
    # Replies name the model that served them, not the selected id.
    history = [
        {"type": "user", "content": "hi"},
        {"type": "assistant", "model_id": "grok-4.7-build", "reasoning_effort": "low"},
        {"type": "assistant", "model_id": "grok-4.7-build-fast", "reasoning_effort": "low"},
    ]
    assert grok_records(events, history) == NativeSession(
        turn_models=("grok-4.7", "grok-4.7-build-fast"), efforts=("low", "low")
    )


def test_prime_agent_records_the_first_reply_of_each_turn() -> None:
    def message(role: str, model: str | None = None) -> dict[str, Any]:
        reply = {"provider": "prime-inference", "model": model} if model else {}
        return {"type": "message", "message": {"role": role, **reply}}

    session = [
        {"type": "model_change", "provider": "prime-inference", "modelId": "z-ai/glm-5.2"},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        message("user"),
        message("assistant", "z-ai/glm-5.2"),
        # A tool loop's later reply in the same turn.
        message("assistant", "z-ai/glm-5.2"),
        {"type": "model_change", "provider": "prime-inference", "modelId": "anthropic/x"},
        message("user"),
        message("assistant", "anthropic/x"),
    ]
    assert prime_agent_records(session) == NativeSession(
        turn_models=("prime-inference/z-ai/glm-5.2", "prime-inference/anthropic/x"),
        efforts=("medium",),
    )


def test_muse_records_each_run_model() -> None:
    def configured(model: str, source: str, run: str) -> dict[str, Any]:
        record = {"model_id": model, "source": source, "run_stream": {"id": run, "kind": "run"}}
        return {
            "payload_type": "run.model.configured",
            "payload": {"kind": "run_model", "record": record},
        }

    # Each run's record sits under its own stream, whatever set its model.
    journal = [
        {"payload_type": "runtime.session.metadata", "payload": {"record": {"model_id": "x"}}},
        configured("muse-spark-1.3", "startup", "run-1"),
        {"payload_type": "runtime.user_intent.accepted", "payload": {"intent_id": "run-1"}},
        configured("muse-wonder-1.0", "model_reconfigure", "run-2"),
        configured("muse-wonder-1.0", "replay", "run-2"),
        configured("muse-spark-1.3", "replay", "run-3"),
    ]
    assert muse_records(journal) == NativeSession(
        turn_models=("muse-spark-1.3", "muse-wonder-1.0", "muse-spark-1.3"), efforts=()
    )


def test_antigravity_records_each_turns_model_and_thinking_level() -> None:
    executions = [
        ["gemini-3.8-flash-low"],
        ["gemini-3.8-flash-low", "gemini-3.8-flash-low"],
        ["gemini-4-neon-xhigh"],
        ["claude-opus-5-5-high"],
    ]
    assert native_records.antigravity_records(executions) == NativeSession(
        turn_models=("gemini-3.8-flash", "gemini-3.8-flash", "gemini-4-neon", "claude-opus-5-5"),
        efforts=("low", "low", "xhigh", "high"),
    )
    with pytest.raises(AssertionError):
        native_records.antigravity_records([["gemini-3.8-flash-low", "gemini-4-argon-low"]])
    with pytest.raises(AssertionError):
        native_records.antigravity_records([[]])


def test_antigravity_session_reads_the_conversation_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _exec_output(monkeypatch, '[["gemini-4-argon-medium"]]')
    session = native_records.antigravity_session("sandbox", "abc")
    assert session == NativeSession(turn_models=("gemini-4-argon",), efforts=("medium",))
    (argv,) = calls
    assert argv[:3] == ["python3", "-I", "-c"]
    assert argv[-1].endswith("/.gemini/antigravity-cli/conversations/abc.db")


def _exec_output(monkeypatch: pytest.MonkeyPatch, stdout: str) -> list[list[str]]:
    """Answer every sandbox exec with ``stdout``; return the argv each one ran."""
    calls: list[list[str]] = []

    def run(container: str, argv: list[str]) -> tuple[int, str, str]:
        assert container == "sandbox"
        calls.append(argv)
        return 0, stdout, ""

    monkeypatch.setattr(native_records, "sandbox_exec", run)
    return calls


def test_session_files_reads_each_file_in_one_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _exec_output(
        monkeypatch,
        "/home/agent/a.jsonl\n"
        '{"n": 1}\n'
        '{"n": 2}\n'
        "/home/agent/b.jsonl\n"
        # The provider is still writing the last line.
        '{"n": 3}\n'
        '{"n": ',
    )
    files = session_files("sandbox", "/home/agent", "*.jsonl", "n")
    assert files == {"/home/agent/a.jsonl": [{"n": 1}, {"n": 2}], "/home/agent/b.jsonl": [{"n": 3}]}
    assert len(calls) == 1


def test_session_files_rejects_a_broken_line_before_the_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _exec_output(monkeypatch, '/home/agent/a.jsonl\n{"n": \n{"n": 2}\n')
    with pytest.raises(ValueError):
        session_files("sandbox", "/home/agent", "*.jsonl")


def test_session_files_keeps_a_record_with_a_line_separator_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # serde_json and JSON.stringify write U+2028 unescaped inside strings.
    _exec_output(monkeypatch, '/home/agent/a.jsonl\n{"text": "a\u2028b"}\n{"n": 2}\n')
    files = session_files("sandbox", "/home/agent", "*.jsonl")
    assert files == {"/home/agent/a.jsonl": [{"text": "a\u2028b"}, {"n": 2}]}


def test_grok_session_leaves_out_files_nested_in_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "/home/agent/.grok/sessions/2026/s-1"
    _exec_output(
        monkeypatch,
        f"{root}/events.jsonl\n"
        '{"type": "turn_started", "model_id": "grok-4.7"}\n'
        f"{root}/subagents/sub-1/events.jsonl\n"
        '{"type": "turn_started", "model_id": "grok-4.7-build-fast"}\n'
        f"{root}/chat_history.jsonl\n"
        '{"type": "assistant", "reasoning_effort": "low"}\n',
    )
    assert grok_session("sandbox", "s-1") == NativeSession(
        turn_models=("grok-4.7",), efforts=("low",)
    )


def test_a_record_missing_its_model_fails_by_name() -> None:
    with pytest.raises(AssertionError, match="Codex turn_context records no 'model'"):
        codex_records([{"type": "turn_context", "payload": {"effort": "low"}}])


class _TurnClient:
    """Completes every submitted turn at once, and records the model it asked for."""

    def __init__(self, conversation_id: UUID) -> None:
        self.conversation_id = conversation_id
        self.models: list[str | None] = []
        self.queue: asyncio.Queue[ConversationEvent] = asyncio.Queue()
        self.sequence = 0

    async def submit_turn(self, conversation_id: UUID, *, model: str | None, **_: Any) -> Any:
        turn_id = uuid4()
        self.models.append(model)
        for payload in (TurnStartedPayload(turn_id=turn_id), TurnCompletedPayload(turn_id=turn_id)):
            self.sequence += 1
            await self.queue.put(
                ConversationEvent(
                    conversation_id=conversation_id,
                    sequence=self.sequence,
                    timestamp=datetime.now(UTC),
                    type=payload.type,
                    payload=payload,
                )
            )
        return SimpleNamespace(turn=SimpleNamespace(id=turn_id))

    async def events(self) -> AsyncIterator[ConversationEvent]:
        while True:
            yield await self.queue.get()


async def _model_step(
    *, restores: bool, models: tuple[str, ...] = ("a", "b", "c"), default: str = "b"
) -> tuple[Any, list[str | None]]:
    """Run the step against a provider advertising ``models`` whose ``default`` is
    not listed first, which records the model of each turn; a turn naming no
    model runs on the default when it ``restores``, else on the previous turn's
    model."""
    client = _TurnClient(uuid4())
    recorded: list[str] = []

    async def native() -> NativeSession:
        for model in client.models[len(recorded) :]:
            kept = default if restores or not recorded else recorded[-1]
            recorded.append(model or kept)
        return NativeSession(turn_models=tuple(recorded), efforts=())

    async def ignore(_event: ConversationEvent) -> None:
        return None

    caps = HarnessCapabilities(
        kind=HarnessKind.MUSE,
        version="1",
        models=tuple(HarnessModelInfo(id=model) for model in models),
    )
    outcome = await exercise_model_override(
        LiveStream(lambda _sequence: client.events(), ignore),
        cast(Any, client),
        client.conversation_id,
        caps,
        HarnessConfiguration(kind=HarnessKind.MUSE, working_directory="/tmp"),
        None,
        model_evidence="native",
        native=native,
    )
    return outcome, client.models


@pytest.mark.asyncio
async def test_native_model_evidence_verifies_a_recorded_switch_and_restore() -> None:
    outcome, requested = await _model_step(restores=True)
    assert outcome.status == "verified"
    # The recorded default ("b") is avoided, though "a" is listed first.
    assert requested == [None, "a", None]


@pytest.mark.asyncio
async def test_native_model_evidence_keeps_models_named_like_the_baseline() -> None:
    # Only the recorded id itself is ruled out, not the ids it is part of.
    outcome, requested = await _model_step(
        restores=True,
        models=("grok-4.7", "grok-4.7-build", "grok-4.7-build-fast"),
        default="grok-4.7",
    )
    assert outcome.status == "verified"
    assert requested == [None, "grok-4.7-build", None]


@pytest.mark.asyncio
async def test_native_model_evidence_fails_when_the_baseline_is_not_restored() -> None:
    with pytest.raises(AssertionError, match=r"recorded the turns on \('b', 'a', 'a'\)"):
        await _model_step(restores=False)


def test_the_agy_reader_takes_each_name_by_its_protobuf_length(tmp_path: Path) -> None:
    """The byte after a name is the next field's tag, which can look like part of it."""
    database = tmp_path / "conversation.db"
    con = sqlite3.connect(database)
    con.execute("create table executor_metadata (idx integer, data blob)")
    name = b"gemini-3.8-flash-low"
    # Field 1 (the name), then field 6's varint tag, b"0".
    con.execute(
        "insert into executor_metadata values (0, ?)",
        (b"\x0a" + bytes([len(name)]) + name + b"0\x01",),
    )
    con.commit()
    con.close()
    reader = subprocess.run(
        [sys.executable, "-I", "-c", native_records._AGY_READER, str(database)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(reader.stdout) == [["gemini-3.8-flash-low"]]


def _pb_varint(value: int) -> bytes:
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _pb_bytes(field_number: int, payload: bytes) -> bytes:
    return _pb_varint((field_number << 3) | 2) + _pb_varint(len(payload)) + payload


def test_the_agy_reader_reads_field_10_1_28_ignoring_helper_models(tmp_path: Path) -> None:
    database = tmp_path / "conversation.db"
    con = sqlite3.connect(database)
    con.execute("create table executor_metadata (idx integer, data blob)")
    helper = _pb_bytes(2, b"gemini-3.8-flash-low")
    turn_gemini = _pb_bytes(10, _pb_bytes(1, _pb_bytes(28, b"gemini-4-neon-xhigh"))) + helper
    # A non-gemini turn model must come from 10.1.28 instead of falling back to helper models.
    turn_claude = _pb_bytes(10, _pb_bytes(1, _pb_bytes(28, b"claude-opus-5-5-low"))) + helper
    # Truncated length-delimited field in 10.1.28 must not crash or return partial bytes.
    truncated = _pb_bytes(
        10, _pb_bytes(1, _pb_varint((28 << 3) | 2) + _pb_varint(99) + b"gemini-4-neon-low")
    )
    con.executemany(
        "insert into executor_metadata values (?, ?)",
        [(0, turn_gemini), (1, turn_claude), (2, truncated)],
    )
    con.commit()
    con.close()
    reader = subprocess.run(
        [sys.executable, "-I", "-c", native_records._AGY_READER, str(database)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(reader.stdout) == [
        ["gemini-4-neon-xhigh"],
        ["claude-opus-5-5-low"],
        [],
    ]
