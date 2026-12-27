"""Raw CLI frames cross one typed boundary, ``parse_native_frame``, whatever the transport."""

from collections.abc import AsyncIterator
from typing import cast
from uuid import uuid4

import pytest
from claude_agent_sdk import ClaudeSDKClient
from claude_agent_sdk._internal.query import Query
from tth_types.enums import ErrorCode, ToolOutcome
from tth_types.errors import DomainError
from tth_types.events import ToolCompletedPayload, ToolStartedPayload

from tth_claude.harness.adapter import ClaudeAdapter
from tth_claude.harness.native_frames import NativeMessage, native_transport, parse_native_frame
from tth_claude.harness.normalizer import ClaudeNormalizer
from tth_claude.harness.schemas import (
    ClaudeAssistantMessage,
    ClaudeBlockDelta,
    ClaudeBlockStart,
    ClaudeBlockStop,
    ClaudeCommandLifecycle,
    ClaudeMessageStart,
    ClaudeResultMessage,
    ClaudeStreamEvent,
    ClaudeSystemMessage,
    ClaudeToolResultBlock,
    ClaudeUserMessage,
)


class Transport:
    def __init__(self, frames: list[dict[str, object]]) -> None:
        self.frames = frames

    async def receive_messages(self) -> AsyncIterator[dict[str, object]]:
        for frame in self.frames:
            yield frame


def parsed(frames: list[dict[str, object]]) -> list[NativeMessage]:
    """The messages ``frames`` carry, without the frames the boundary skips."""
    return [message for frame in frames if (message := parse_native_frame(frame)) is not None]


@pytest.mark.asyncio
async def test_the_adapter_reads_raw_frames_from_a_real_sdk_client() -> None:
    command = str(uuid4())
    client = ClaudeSDKClient.__new__(ClaudeSDKClient)
    client._query = cast(
        object,
        Transport(
            [
                {"type": "command_lifecycle", "command_uuid": command, "state": "started"},
                {"type": "system", "subtype": "init", "session_id": "s1"},
            ]
        ),
    )
    adapter = ClaudeAdapter()
    adapter._client = client
    messages = [m async for m in adapter._native_messages()]
    assert [type(m) for m in messages] == [ClaudeCommandLifecycle, ClaudeSystemMessage]
    assert isinstance(messages[0], ClaudeCommandLifecycle)
    assert messages[0].command_uuid == command


@pytest.mark.asyncio
async def test_an_sdk_client_without_a_message_stream_is_incompatible() -> None:
    client = ClaudeSDKClient.__new__(ClaudeSDKClient)
    client._query = None
    with pytest.raises(DomainError) as failure:
        native_transport(client)
    assert failure.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    adapter = ClaudeAdapter()
    adapter._client = client
    with pytest.raises(DomainError) as through_adapter:
        _ = [m async for m in adapter._native_messages()]
    assert through_adapter.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


def test_raw_stream_preserves_lifecycle_usage_and_unknown_frame_policy() -> None:
    command = str(uuid4())
    frames: list[dict[str, object]] = [
        {"type": "command_lifecycle", "command_uuid": command, "state": "started", "uuid": "u1"},
        {"type": "system", "subtype": "init", "session_id": "s1", "uuid": "u2"},
        {
            "type": "user",
            "message": {"role": "user", "content": "hi"},
            "uuid": command,
            "isReplay": True,
            "session_id": "s1",
            "parent_tool_use_id": None,
        },
        {"type": "some_future_frame", "uuid": "u3"},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
        {
            "type": "assistant",
            "session_id": "s1",
            "message": {
                "content": [{"type": "text", "text": "hi"}],
                "model": "claude",
                "id": "m1",
                "usage": {"input_tokens": 3, "output_tokens": 1},
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "duration_ms": 1,
            "duration_api_ms": 1,
            "is_error": False,
            "num_turns": 1,
            "session_id": "s1",
            "uuid": "u4",
            "usage": {"input_tokens": 3},
            "modelUsage": {"claude": {"inputTokens": 3}},
        },
        {"type": "command_lifecycle", "command_uuid": command, "state": "completed", "uuid": "u5"},
    ]
    messages = parsed(frames)
    assert [type(m) for m in messages] == [
        ClaudeCommandLifecycle,
        ClaudeSystemMessage,
        ClaudeUserMessage,
        ClaudeAssistantMessage,
        ClaudeResultMessage,
        ClaudeCommandLifecycle,
    ]
    assert isinstance(messages[0], ClaudeCommandLifecycle) and messages[0].state == "started"
    assert isinstance(messages[2], ClaudeUserMessage) and messages[2].content == "hi"
    assert isinstance(messages[3], ClaudeAssistantMessage) and messages[3].usage == {
        "input_tokens": 3,
        "output_tokens": 1,
    }
    assert isinstance(messages[4], ClaudeResultMessage)
    assert messages[4].model_usage == {"claude": {"inputTokens": 3}}
    assert messages[4].usage == {"input_tokens": 3}


@pytest.mark.parametrize(
    "frame,code",
    [
        (
            {"type": "conversation_reset", "session_id": "s1", "new_conversation_id": "s2"},
            ErrorCode.PROTOCOL_ERROR,
        ),
        ({"type": "command_lifecycle", "state": "started"}, ErrorCode.UNSUPPORTED_NATIVE_EVENT),
        ({"type": "assistant", "message": {}}, ErrorCode.UNSUPPORTED_NATIVE_EVENT),
    ],
)
def test_unusable_frames_are_refused_with_their_error_code(
    frame: dict[str, object], code: ErrorCode
) -> None:
    with pytest.raises(DomainError) as failure:
        parse_native_frame(frame)
    assert failure.value.code is code


@pytest.mark.parametrize("kind", ["assistant", "user"])
@pytest.mark.parametrize(
    "content",
    [
        [7],
        [{"type": "tool_use", "input": {}}],
        [{"type": "tool_use", "id": "t", "input": {}}],
        [{"type": "tool_use", "name": "Bash", "input": {}}],
        [{"type": "tool_use", "id": 7, "name": "Bash", "input": {}}],
        [{"type": "tool_use", "id": "t", "name": [], "input": {}}],
        [{"type": "tool_use", "id": "t", "name": "Bash", "input": []}],
        [{"type": "tool_use", "id": "t", "name": "Bash"}],
        [{"type": "text"}],
        [{"type": "text", "text": 7}],
        [{"type": "thinking"}],
        [{"type": "thinking", "thinking": {}}],
        [{"type": "tool_result", "content": "done"}],
        [{"type": "tool_result", "tool_use_id": 7}],
        [{"type": "tool_result", "tool_use_id": "t", "content": 7}],
        [{"type": "tool_result", "tool_use_id": "t", "content": [7]}],
        [{"type": "tool_result", "tool_use_id": "t", "is_error": "false"}],
        {"type": "text", "text": "not a list"},
    ],
)
def test_malformed_content_is_rejected_before_projection(kind: str, content: object) -> None:
    with pytest.raises(DomainError) as failure:
        parse_native_frame({"type": kind, "message": {"content": content}})
    assert failure.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT


@pytest.mark.parametrize("tool_content", ["done", None, [{"type": "text", "text": "done"}]])
def test_supported_content_with_metadata_parses_into_typed_blocks(tool_content: object) -> None:
    content: list[dict[str, object]] = [
        {"type": "text", "text": "hi", "citations": []},
        {"type": "thinking", "thinking": "hmm", "signature": "s"},
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"x": 1}, "caller": {}},
        {"type": "tool_result", "tool_use_id": "t1", "content": tool_content, "is_error": False},
    ]
    messages = parsed(
        [{"type": kind, "message": {"content": content}} for kind in ("assistant", "user")]
    )
    assert len(messages) == 2
    for message in messages:
        assert isinstance(message, ClaudeAssistantMessage | ClaudeUserMessage)
        assert isinstance(message.content, list)
        assert [block.type for block in message.content] == [
            "text",
            "thinking",
            "tool_use",
            "tool_result",
        ]
        result = message.content[-1]
        assert isinstance(result, ClaudeToolResultBlock)
        assert (result.tool_use_id, result.is_error) == ("t1", False)
        # Only textual output is projected; structured content has no text.
        assert result.text == (tool_content if isinstance(tool_content, str) else None)


@pytest.mark.parametrize("is_error", [False, True])
def test_user_tool_result_completes_started_tool_with_utf8_tail(is_error: bool) -> None:
    normalizer = ClaudeNormalizer()
    normalizer.set_session("session-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)
    start = parse_native_frame(
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "tool_use", "id": "tool-1", "name": "shell", "input": {}}],
                "model": "claude",
            },
        }
    )
    assert isinstance(start, ClaudeAssistantMessage)
    started = next(
        event for event in normalizer.on_message(start) if isinstance(event, ToolStartedPayload)
    )
    result = parse_native_frame(
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool-1",
                        "content": "old-output" * 300 + "é" * 1024,
                        "is_error": is_error,
                    }
                ]
            },
        }
    )
    assert isinstance(result, ClaudeUserMessage)
    completed = next(
        event for event in normalizer.on_message(result) if isinstance(event, ToolCompletedPayload)
    )
    assert completed.tool_id == started.tool_id
    assert completed.turn_id == turn_id
    assert completed.tool_name == "shell"
    assert completed.outcome is (ToolOutcome.FAILURE if is_error else ToolOutcome.SUCCESS)
    assert len(completed.output_tail.encode("utf-8")) <= 2048
    assert completed.output_tail == "é" * 1024


@pytest.mark.parametrize("subtype", ["task_started", "task_progress", "task_notification"])
def test_task_messages_preserve_active_turn(subtype: str) -> None:
    raw = {
        "type": "system",
        "subtype": subtype,
        "task_id": "task-1",
        "description": "Inspect the project",
        "uuid": str(uuid4()),
        "session_id": "session-1",
        "tool_use_id": "tool-1",
        "usage": {"total_tokens": 20, "tool_uses": 1, "duration_ms": 100},
        "status": "completed",
        "output_file": "/tmp/task-1.output",
        "summary": "Inspection complete",
    }
    parsed = parse_native_frame(raw)
    assert isinstance(parsed, ClaudeSystemMessage)
    assert parsed.data == raw
    normalizer = ClaudeNormalizer()
    normalizer.set_session("session-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)
    assert normalizer.on_message(parsed) == []
    events = normalizer.finish_turn(
        ClaudeResultMessage(subtype="success", session_id="session-1"), interrupted=False
    )
    assert any(event.type == "turn_completed" and event.turn_id == turn_id for event in events)


def test_raw_content_and_result_fields_are_preserved() -> None:
    parsed = parse_native_frame(
        {
            "type": "assistant",
            "message": {
                "model": "claude",
                "id": "m1",
                "content": [
                    {"type": "text", "text": "hi"},
                    {"type": "thinking", "thinking": "hmm", "signature": "s"},
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"x": 1}},
                ],
            },
        }
    )
    assert isinstance(parsed, ClaudeAssistantMessage)
    assert parsed.content[0].model_dump() == {"type": "text", "text": "hi"}
    assert parsed.content[1].model_dump() == {"type": "thinking", "thinking": "hmm"}
    assert parsed.content[2].type == "tool_use"
    result = parse_native_frame(
        {
            "type": "result",
            "subtype": "success",
            "session_id": "s1",
            "duration_ms": 10,
            "duration_api_ms": 5,
            "num_turns": 1,
            "stop_reason": "end_turn",
            "total_cost_usd": 0.1,
            "modelUsage": {"claude": {"inputTokens": 3, "outputTokens": 1}},
            "api_error_status": 404,
        }
    )
    assert isinstance(result, ClaudeResultMessage)
    assert result.api_error_status == 404
    assert result.total_cost_usd == 0.1
    assert result.model_usage == {"claude": {"inputTokens": 3, "outputTokens": 1}}


@pytest.mark.parametrize(
    ("origin", "injected"),
    [(None, False), ({"kind": "human"}, False), ({"kind": "task-notification"}, True)],
)
def test_a_result_names_whether_the_cli_injected_its_message(
    origin: dict[str, str] | None, injected: bool
) -> None:
    frame: dict[str, object] = {"type": "result", "subtype": "success", "session_id": "s1"}
    if origin is not None:
        frame["origin"] = origin
    # The message it took in may be the adapter's all the same.
    frame |= {"user_message_uuid": "u1", "user_message_uuids": ["u1"]}
    result = parse_native_frame(frame)

    assert isinstance(result, ClaudeResultMessage)
    assert result.injected is injected
    assert result.took_in == {"u1"}


@pytest.mark.parametrize(
    ("named", "took_in"),
    [
        ({}, set[str]()),
        ({"user_message_uuids": []}, set[str]()),
        ({"user_message_uuid": "u2", "user_message_uuids": ["u1", "u2"]}, {"u1", "u2"}),
        # Some error results name the last message alone.
        ({"user_message_uuid": "u2"}, {"u2"}),
    ],
)
def test_a_result_names_the_messages_it_took_in(
    named: dict[str, object], took_in: set[str]
) -> None:
    result = parse_native_frame({"type": "result", "subtype": "error", "session_id": "s1", **named})
    assert isinstance(result, ClaudeResultMessage)
    assert result.took_in == took_in


@pytest.mark.parametrize("status", ["404", 404.0, True, None, {"code": 404}])
def test_a_result_status_that_is_no_number_names_none(status: object) -> None:
    result = parse_native_frame(
        {
            "type": "result",
            "subtype": "success",
            "session_id": "s1",
            "is_error": True,
            "result": "boom",
            "api_error_status": status,
        }
    )

    assert isinstance(result, ClaudeResultMessage)
    assert result.api_error_status is None
    assert result.result == "boom"


def test_a_conversation_reset_fails_the_session_plainly() -> None:
    with pytest.raises(DomainError) as failure:
        parse_native_frame(
            {
                "type": "conversation_reset",
                "new_conversation_id": "c2",
                "uuid": "u1",
                "session_id": "s1",
            }
        )
    assert failure.value.code is ErrorCode.PROTOCOL_ERROR
    assert "reset" in failure.value.message


def test_the_pinned_sdk_has_the_private_stream() -> None:
    """The other tests set ``_query`` themselves, so only this one sees the SDK move it."""
    assert "_query" in vars(ClaudeSDKClient())
    assert callable(getattr(Query, "receive_messages", None))


def test_an_sdk_without_its_private_stream_is_incompatible() -> None:
    client = ClaudeSDKClient.__new__(ClaudeSDKClient)
    with pytest.raises(DomainError) as exc:
        native_transport(client)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


def _stream(event: object, **envelope: object) -> dict[str, object]:
    """A ``stream_event`` frame as the pinned SDK reads one."""
    return {
        "type": "stream_event",
        "uuid": "u1",
        "session_id": "s1",
        "parent_tool_use_id": None,
        "event": event,
        **envelope,
    }


def test_stream_events_parse_into_the_steps_a_block_streams_through() -> None:
    frames = [
        _stream(
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-x",
                    "content": [],
                    "usage": {"input_tokens": 3, "output_tokens": 1},
                },
            }
        ),
        _stream(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            }
        ),
        _stream(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "hmm"},
            }
        ),
        _stream({"type": "content_block_stop", "index": 0}),
        _stream(
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "text", "text": "", "citations": None},
            }
        ),
        _stream(
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "hi"},
            }
        ),
    ]
    assert list(parsed(frames)) == [
        ClaudeMessageStart(message_id="msg_1", model="claude-x"),
        ClaudeBlockStart(index=0, block="thinking", text=""),
        ClaudeBlockDelta(index=0, block="thinking", text="hmm"),
        ClaudeBlockStop(index=0),
        ClaudeBlockStart(index=1, block="text", text=""),
        ClaudeBlockDelta(index=1, block="text", text="hi"),
    ]
    assert all(isinstance(message, ClaudeStreamEvent) for message in parsed(frames))


@pytest.mark.parametrize(
    "frame",
    [
        # A subagent's stream: its complete messages are published instead.
        _stream(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "x"},
            },
            parent_tool_use_id="toolu_1",
        ),
        _stream(
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
            }
        ),
        _stream(
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "input_json_delta", "partial_json": '{"a"'},
            }
        ),
        _stream(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "abc"},
            }
        ),
        _stream({"type": "content_block_delta", "index": 0, "delta": {"type": 7}}),
        _stream(
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 9},
            }
        ),
        _stream({"type": "message_stop"}),
        _stream({"type": "ping"}),
        _stream({"type": "some_future_event", "index": "x"}),
    ],
)
def test_stream_events_nothing_consumes_are_skipped(frame: dict[str, object]) -> None:
    assert parse_native_frame(frame) is None


@pytest.mark.parametrize(
    "frame",
    [
        {"type": "stream_event", "uuid": "u1", "session_id": "s1"},
        _stream("content_block_stop"),
        _stream({"type": "message_start"}),
        _stream({"type": "message_start", "message": "msg_1"}),
        _stream({"type": "message_start", "message": {"id": 7, "model": "claude"}}),
        _stream({"type": "message_start", "message": {"id": "msg_1", "model": None}}),
        _stream({"type": "content_block_start", "index": 0}),
        _stream({"type": "content_block_start", "index": 0, "content_block": "text"}),
        _stream({"type": "content_block_start", "content_block": {"type": "text", "text": ""}}),
        _stream(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": 7},
            }
        ),
        _stream({"type": "content_block_delta", "index": 0}),
        _stream({"type": "content_block_delta", "index": 0, "delta": "hi"}),
        _stream({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta"}}),
        _stream(
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": 7}}
        ),
        _stream(
            {
                "type": "content_block_delta",
                "index": "0",
                "delta": {"type": "text_delta", "text": "x"},
            }
        ),
        _stream(
            {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "x"}}
        ),
        _stream({"type": "content_block_stop"}),
        _stream({"type": "content_block_stop", "index": True}),
    ],
)
def test_malformed_stream_events_are_refused(frame: dict[str, object]) -> None:
    with pytest.raises(DomainError) as failure:
        parse_native_frame(frame)
    assert failure.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT


@pytest.mark.parametrize(
    ("raw_error", "expected"),
    [
        ("rate_limit", "rate_limit"),
        ("", None),
        (429, None),
        ({"code": "rate_limit"}, None),
        (None, None),
    ],
)
def test_assistant_frame_projects_string_error_tag(raw_error: object, expected: str | None) -> None:
    frame = {
        "type": "assistant",
        "session_id": "s1",
        "error": raw_error,
        "message": {"content": [{"type": "text", "text": "You've hit your limit"}]},
    }
    msg = parse_native_frame(frame)
    assert isinstance(msg, ClaudeAssistantMessage)
    assert msg.error == expected
