"""Session transcript persistence and corruption-handling tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from tth_harness.agent.session_store import load_session, save_session
from tth_harness.providers.base import ChatMessage, ToolCall


def test_session_store_roundtrip_and_corrupted_entries_return_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TTH_HARNESS_SESSIONS_DIR", str(tmp_path))

    messages = (
        ChatMessage(role="user", content="hello"),
        ChatMessage(
            role="assistant",
            content="checking",
            tool_calls=(ToolCall(id="call_1", name="read_file", arguments={"path": "a.py"}),),
        ),
        ChatMessage(role="tool", content="ok", tool_call_id="call_1", name="read_file"),
    )
    save_session("sess_ok", model="openai/o4-mini", mode="code", messages=messages)
    loaded = load_session("sess_ok")
    assert loaded is not None
    assert loaded.messages == messages

    corrupted_payloads: list[object] = [
        {"messages": [{"content": "missing role"}]},
        {"messages": [{"role": "bogus", "content": "bad role"}]},
        {"messages": [{"role": "assistant", "tool_calls": [{"name": "missing_id"}]}]},
        {
            "messages": [
                {
                    "role": "assistant",
                    "tool_calls": [{"id": "c1", "name": "read_file", "arguments": ["not-a-dict"]}],
                }
            ]
        },
        {"messages": ["not-an-object"]},
    ]
    for idx, payload in enumerate(corrupted_payloads):
        session_id = f"corrupt_{idx}"
        (tmp_path / f"{session_id}.json").write_text(json.dumps(payload), encoding="utf-8")
        assert load_session(session_id) is None


def test_session_store_rejects_punctuation_only_session_id_with_domain_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TTH_HARNESS_SESSIONS_DIR", str(tmp_path))
    with pytest.raises(DomainError) as exc_info:
        load_session("../../../")
    assert exc_info.value.code is ErrorCode.INVALID_STATE
