"""ACP session normalizer path coverage — nested content, plans, tools, usage."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from tth_types.enums import ApprovalDecision, ErrorCode, FileOperation, ToolOutcome
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    InteractionRequestedPayload,
    PlanCreatedPayload,
    PlanUpdatedPayload,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolOutputDeltaPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import (
    ApprovalRequestPayload,
    CommandApprovalAction,
    FileApprovalAction,
    NetworkApprovalAction,
)

from tth_antigravity.acp.jsonrpc import JsonRpcRemoteError
from tth_antigravity.acp.normalizer import (
    AcpSessionNormalizer,
    _optional_int,
)


def _n() -> AcpSessionNormalizer:
    n = AcpSessionNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())
    return n


def test_completed_calls_release_payloads_and_still_deduplicate_replay() -> None:
    n = _n()
    for index in range(3):
        n.begin_turn(uuid4())
        call = {
            "sessionUpdate": "tool_call",
            "toolCallId": f"large-{index}",
            "name": "read",
            "rawInput": {"value": "input" * 100_000},
        }
        terminal = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": f"large-{index}",
            "status": "completed",
            "content": "x" * 1_000_000,
        }
        n.on_session_update({"sessionId": "sess-1", "update": call})
        events = n.on_session_update({"sessionId": "sess-1", "update": terminal})
        assert any(isinstance(event, ToolCompletedPayload) for event in events)
        assert not n._tools
        assert n.on_session_update({"sessionId": "sess-1", "update": call}) == []
        assert n.on_session_update({"sessionId": "sess-1", "update": terminal}) == []
        n.on_prompt_terminal("end_turn")
        assert not n._tools
    replay = _n()
    replay.import_seen(*n.export_seen())
    assert replay.on_session_update({"sessionId": "sess-1", "update": call}) == []
    assert replay.on_session_update({"sessionId": "sess-1", "update": terminal}) == []


@pytest.mark.parametrize("stop", ["end_turn", "cancelled", "error"])
def test_turn_terminal_releases_unfinished_tool_payloads(stop: str) -> None:
    n = _n()
    n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "unfinished",
                "name": "read",
                "rawInput": {"payload": "input" * 100_000},
            },
        }
    )
    n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "unfinished",
                "content": "x" * 1_000_000,
            },
        }
    )
    n.on_prompt_terminal(stop)
    assert not n._tools


def test_nested_content_shapes_and_thought_chunks() -> None:
    n = _n()
    nested = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "messageId": "m1",
                "content": {
                    "content": [
                        {"type": "text", "text": "hello"},
                        {"type": "ignore", "text": "x"},
                        "not-a-block",
                    ]
                },
            },
        }
    )
    assert any(isinstance(e, AssistantMessageStartedPayload) for e in nested)
    assert any(isinstance(e, AssistantMessageDeltaPayload) and e.text == "hello" for e in nested)

    thought_dict = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "messageId": "m1",
                "content": {"thought": "inner-thought"},
            },
        }
    )
    assert any(
        isinstance(e, AssistantMessageDeltaPayload) and e.text == "inner-thought"
        for e in thought_dict
    )

    top_text = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "messageId": "m1",
                "text": "top-level",
            },
        }
    )
    assert any(
        isinstance(e, AssistantMessageDeltaPayload) and e.text == "top-level" for e in top_text
    )

    # Switching message ids completes the prior stream.
    switched = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "messageId": "m2",
                "content": "next",
            },
        }
    )
    assert any(isinstance(e, AssistantMessageCompletedPayload) for e in switched)
    assert any(isinstance(e, AssistantMessageStartedPayload) for e in switched)

    thoughts = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"text": "thinking"},
            },
        }
    )
    assert any(isinstance(e, ReasoningStartedPayload) for e in thoughts)
    assert any(isinstance(e, ReasoningDeltaPayload) for e in thoughts)

    terminal = n.on_prompt_terminal("end_turn")
    assert any(isinstance(e, ReasoningCompletedPayload) for e in terminal)
    assert any(isinstance(e, TurnCompletedPayload) for e in terminal)


def test_plan_create_update_and_usage_optional_int() -> None:
    n = _n()
    created = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "plan",
                "entries": [
                    {"id": "a", "title": "one", "status": "pending", "detail": "d"},
                    "skip-me",
                    {"content": "untitled"},
                ],
            },
        }
    )
    assert len(created) == 1
    assert isinstance(created[0], PlanCreatedPayload)
    assert created[0].items[0].title == "one"
    assert created[0].items[1].title == "untitled"

    updated = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "plan",
                "items": [{"id": "a", "title": "two"}],
            },
        }
    )
    assert isinstance(updated[0], PlanUpdatedPayload)
    assert updated[0].plan_id == created[0].plan_id

    usage = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "usage_update",
                "inputTokens": 1,
                "output_tokens": "2",
                "totalTokens": True,
                "cached_input_tokens": "nope",
            },
        }
    )
    assert isinstance(usage[0], UsageUpdatedPayload)
    assert usage[0].input_tokens == 1
    assert usage[0].output_tokens == 2
    assert usage[0].total_tokens is None
    assert usage[0].cached_input_tokens is None

    terminal = n.on_prompt_terminal(
        "end_turn",
        usage={
            "inputTokens": 10,
            "outputTokens": 4,
            "totalTokens": 17,
            "cachedReadTokens": 3,
        },
    )
    assert isinstance(terminal[0], UsageUpdatedPayload)
    # agy's input leaves out the cache reads; the canonical input adds them back.
    assert terminal[0].input_tokens == 13
    assert terminal[0].output_tokens == 4
    assert terminal[0].total_tokens == 17
    assert terminal[0].cached_input_tokens == 3
    assert isinstance(terminal[-1], TurnCompletedPayload)


def test_tool_call_update_branches_and_redaction_lists() -> None:
    n = _n()
    n.set_redaction_patterns(("SECRET",))
    with pytest.raises(DomainError) as missing_id:
        n.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {"sessionUpdate": "tool_call", "title": "x"},
            }
        )
    assert missing_id.value.code is ErrorCode.PROTOCOL_ERROR

    requested = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "t1",
                "title": "shell",
                "status": "in_progress",
                "rawInput": ["SECRET", {"token": "SECRET"}],
            },
        }
    )
    assert any(isinstance(e, ToolRequestedPayload) for e in requested)
    assert any(isinstance(e, ToolStartedPayload) for e in requested)
    req = next(e for e in requested if isinstance(e, ToolRequestedPayload))
    assert req.arguments == {"value": ["[REDACTED]", {"token": "[REDACTED]"}]}

    # Duplicate native id with known tool is ignored.
    assert (
        n.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "t1",
                    "title": "shell",
                },
            }
        )
        == []
    )

    with pytest.raises(DomainError):
        n.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {"sessionUpdate": "tool_call_update", "status": "completed"},
            }
        )

    delta = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "t1",
                "content": "output line one\n",
                "status": "running",
            },
        }
    )
    assert any(isinstance(e, ToolOutputDeltaPayload) for e in delta)
    assert any(isinstance(e, ToolStartedPayload) for e in delta)

    done = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "t1",
                "content": "output line one\nok",
                "status": "completed",
            },
        }
    )
    completed = next(e for e in done if isinstance(e, ToolCompletedPayload))
    assert completed.outcome is ToolOutcome.SUCCESS
    assert completed.output_tail == "output line one\nok"

    failed = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "unknown-tool",
                "status": "failed",
                "error": "boom",
            },
        }
    )
    assert any(isinstance(e, ToolFailedPayload) and e.message == "boom" for e in failed)


def test_prompt_terminals_and_protocol_edges() -> None:
    n = AcpSessionNormalizer()
    n.set_session("sess-1")
    with pytest.raises(DomainError):
        n.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": "x"},
            }
        )

    n.begin_turn(uuid4())
    with pytest.raises(DomainError):
        n.on_session_update({"sessionId": "sess-1", "update": "not-a-dict"})
    with pytest.raises(DomainError):
        n.on_session_update({"sessionId": "sess-1", "update": {"sessionUpdate": 1}})
    with pytest.raises(DomainError) as unsupported:
        n.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {"sessionUpdate": "weird_kind"},
            }
        )
    assert unsupported.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT

    # Duplicate offset short-circuits.
    n.import_seen([], [f"sess-1:{n._offset_epoch}:{n._stream_offset + 1}"])
    assert (
        n.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": "x"},
            }
        )
        == []
    )

    n2 = _n()
    n2.begin_turn(uuid4())
    cancelled = n2.on_prompt_terminal("cancelled")
    assert any(isinstance(e, TurnInterruptedPayload) for e in cancelled)

    n3 = _n()
    refusal = n3.on_prompt_terminal("refusal")
    assert any(isinstance(e, TurnFailedPayload) and e.error_code == "refusal" for e in refusal)

    n4 = _n()
    failed = n4.on_prompt_terminal("exploded", error_message="nope")
    assert [(e.error_code, e.message) for e in failed if isinstance(e, TurnFailedPayload)] == [
        ("prompt_error", "nope")
    ]

    # Only the agent's own JSON-RPC error words a provider's failure.
    n5 = _n()
    unworded = n5.on_prompt_terminal("error", error_message="The model is overloaded")
    assert [e.error_code for e in unworded if isinstance(e, TurnFailedPayload)] == ["prompt_error"]

    assert n4.note_seen_native("once") is False
    assert n4.note_seen_native("once") is True
    assert n4.note_seen_offset("off") is False
    assert n4.note_seen_offset("off") is True
    native, offsets = n4.export_seen()
    assert "once" in native and "off" in offsets


def test_permission_action_normalization_and_optional_int_edges() -> None:
    n = _n()
    options = [
        {"optionId": "allow-once", "kind": "allow_once"},
        {"optionId": "deny", "kind": "reject_once"},
    ]
    network = n.on_permission_request(
        {
            "networkAccess": True,
            "description": "net",
            "options": options,
            "toolCall": {"title": "fetch"},
        },
        interaction_id=uuid4(),
    )[0]
    assert isinstance(network, InteractionRequestedPayload)
    assert isinstance(network.request, ApprovalRequestPayload)
    assert isinstance(network.request.action, NetworkApprovalAction)
    assert ApprovalDecision.ALLOW_ONCE in network.request.available_decisions

    command = n.on_permission_request(
        {
            "options": options,
            "toolCall": {"rawInput": {"command": ["echo", "hi"]}},
        },
        interaction_id=uuid4(),
    )[0]
    assert isinstance(command, InteractionRequestedPayload)
    assert isinstance(command.request, ApprovalRequestPayload)
    assert isinstance(command.request.action, CommandApprovalAction)
    assert command.request.action.argv == ("echo", "hi")

    file_ok = n.on_permission_request(
        {
            "options": options,
            "toolCall": {"rawInput": {"path": "/tmp/a", "operation": "modify", "network": False}},
        },
        interaction_id=uuid4(),
    )[0]
    assert isinstance(file_ok, InteractionRequestedPayload)
    assert isinstance(file_ok.request, ApprovalRequestPayload)
    assert isinstance(file_ok.request.action, FileApprovalAction)
    assert file_ok.request.action.operation is FileOperation.MODIFY

    bad_op = n.on_permission_request(
        {
            "options": options,
            "toolCall": {"rawInput": {"path": "/tmp/a", "operation": "not-real"}},
        },
        interaction_id=uuid4(),
    )[0]
    assert isinstance(bad_op, InteractionRequestedPayload)
    assert isinstance(bad_op.request, ApprovalRequestPayload)
    assert bad_op.request.action is None

    assert _optional_int(None) is None
    assert _optional_int(True) is None
    assert _optional_int(7) == 7
    assert _optional_int("9") == 9
    assert _optional_int("x") is None
    assert _optional_int(object()) is None


def test_resumed_process_offsets_do_not_collide_with_the_old_process() -> None:
    """A session resumed in a new process restarts its offsets; the old process's
    seen offsets (imported by the proxy) must not swallow the new turn's updates."""
    old = _n()
    old.begin_turn(uuid4())
    for _ in range(5):
        old.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": "x"},
            }
        )
    _native, offsets = old.export_seen()

    resumed = _n()
    resumed.import_seen([], offsets)
    resumed.begin_turn(uuid4())
    events = resumed.on_session_update(
        {"sessionId": "sess-1", "update": {"sessionUpdate": "agent_message_chunk", "content": "y"}}
    )
    assert events, "the resumed turn's first update was dropped as already seen"


def test_resumed_process_does_not_reuse_offset_derived_message_ids() -> None:
    """A messageId-less chunk at the same offset in a resumed process must get a
    fresh message id; reusing the old one would move the earlier turn's message."""
    chunk = {
        "sessionId": "sess-1",
        "update": {"sessionUpdate": "agent_message_chunk", "content": "x"},
    }

    def first_message_id(n: AcpSessionNormalizer) -> object:
        n.begin_turn(uuid4())
        started = [
            e for e in n.on_session_update(chunk) if isinstance(e, AssistantMessageStartedPayload)
        ]
        assert len(started) == 1
        return started[0].message_id

    old = _n()
    old_id = first_message_id(old)
    _native, offsets = old.export_seen()

    resumed = _n()
    resumed.import_seen([], offsets)
    resumed_id = first_message_id(resumed)
    assert resumed._stream_offset == old._stream_offset == 1  # same offset, both processes
    assert resumed_id != old_id

    # Within one process the id stays stable across chunks of the same message.
    later = old.on_session_update(chunk)
    assert all(
        getattr(e, "message_id", old_id) == old_id
        for e in later
        if not isinstance(e, AssistantMessageStartedPayload)
    )
    assert not any(isinstance(e, AssistantMessageStartedPayload) for e in later)


def test_permission_action_comes_from_the_tool_calls_own_input() -> None:
    # Cursor's permission request names the tool call by id and title only;
    # the command is in the tool call it reported first.
    n = _n()
    command = "python3 -c \"open('m.txt','a').write('x')\""
    n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "t1",
                "title": f"`{command}`",
                "kind": "execute",
                "status": "pending",
                "rawInput": {"command": command},
            },
        }
    )
    options = [
        {"optionId": "allow-once", "kind": "allow_once"},
        {"optionId": "reject-once", "kind": "reject_once"},
    ]
    asked = n.on_permission_request(
        {"options": options, "toolCall": {"toolCallId": "t1", "title": f"`{command}`"}},
        interaction_id=uuid4(),
    )[0]
    assert isinstance(asked, InteractionRequestedPayload)
    assert isinstance(asked.request, ApprovalRequestPayload)
    assert asked.request.action == CommandApprovalAction.from_shell_line(command)
    assert asked.request.command_args == (command,)

    # A tool call it never reported still carries no action.
    unknown = n.on_permission_request(
        {"options": options, "toolCall": {"toolCallId": "t2", "title": "`ls`"}},
        interaction_id=uuid4(),
    )[0]
    assert isinstance(unknown, InteractionRequestedPayload)
    assert isinstance(unknown.request, ApprovalRequestPayload)
    assert unknown.request.action is None


def _update(n: AcpSessionNormalizer, update: dict[str, object]) -> list[object]:
    return list(n.on_session_update({"sessionId": "sess-1", "update": update}))


# Frames Cursor Agent 2026.08.11 sent over ACP on 2026-10-17, shortened.
_OPTIONS = [
    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "allow-always", "name": "Allow always", "kind": "allow_always"},
    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
]


def _completed(n: AcpSessionNormalizer, tool_call_id: str, **fields: object) -> list[object]:
    update = {
        "sessionUpdate": "tool_call_update",
        "toolCallId": tool_call_id,
        "status": "completed",
    }
    return [
        (event.tool_name, event.outcome)
        for event in _update(n, {**update, **fields})
        if isinstance(event, ToolCompletedPayload)
    ]


def _shell(n: AcpSessionNormalizer, tool_call_id: str, command: str) -> None:
    _update(
        n,
        {
            "sessionUpdate": "tool_call",
            "toolCallId": tool_call_id,
            "title": f"`{command}`",
            "kind": "execute",
            "status": "pending",
            "rawInput": {"command": command},
        },
    )


def _answer(
    n: AcpSessionNormalizer, tool_call_id: str, title: str, decision: ApprovalDecision
) -> None:
    interaction_id = uuid4()
    n.on_permission_request(
        {"toolCall": {"toolCallId": tool_call_id, "title": title}, "options": _OPTIONS},
        interaction_id=interaction_id,
    )
    n.on_approval_answered(interaction_id, decision)


def test_a_rejected_shell_call_completes_as_a_failure() -> None:
    n = _n()
    _shell(n, "shell-1", "rm x")
    _answer(n, "shell-1", "`rm x`", ApprovalDecision.DENY)
    # Cursor reports the rejected call completed, with no output.
    assert _completed(n, "shell-1") == [("`rm x`", ToolOutcome.FAILURE)]

    _shell(n, "shell-2", "ls")
    _answer(n, "shell-2", "`ls`", ApprovalDecision.ALLOW_ONCE)
    assert _completed(n, "shell-2") == [("`ls`", ToolOutcome.SUCCESS)]


def _output_update(content: str, status: str = "in_progress", **extra: object) -> dict[str, Any]:
    return {
        "sessionId": "sess-1",
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "t1",
            "content": [{"type": "content", "content": {"type": "text", "text": content}}],
            "status": status,
            **extra,
        },
    }


def _streamed(events: list[Any]) -> str:
    return "".join(e.text for e in events if isinstance(e, ToolOutputDeltaPayload))


def test_cumulative_tool_output_is_redacted_whole_across_updates() -> None:
    """A secret split across two updates, the tail and the failure all redact it."""
    n = _n()
    n.set_redaction_patterns(("hunter2-secret",))
    first = n.on_session_update(_output_update("token: hunter2-"))
    second = n.on_session_update(_output_update("token: hunter2-secret\nmore output"))
    done = n.on_session_update(_output_update("token: hunter2-secret\nmore output", "completed"))
    streamed = _streamed(first) + _streamed(second) + _streamed(done)
    assert streamed == "token: [REDACTED]\nmore output"
    completed = next(e for e in done if isinstance(e, ToolCompletedPayload))
    assert completed.output_tail == "token: [REDACTED]\nmore output"

    n2 = _n()
    n2.set_redaction_patterns(("hunter2-secret",))
    failed = n2.on_session_update(_output_update("x" * 100_000 + "hunter2-secret", "failed"))
    message = next(e for e in failed if isinstance(e, ToolFailedPayload)).message
    assert message.endswith("[REDACTED]") and "hunter2" not in message
    assert len(message) < 100_000


def test_trimmed_cumulative_output_is_not_reported_twice() -> None:
    n = _n()
    first = n.on_session_update(_output_update("line 1\nline 2\n"))
    trimmed = n.on_session_update(_output_update("line 2\nline 3\n"))
    assert _streamed(first) + _streamed(trimmed) == "line 1\nline 2\nline 3\n"


def test_a_structured_tool_error_is_reported_by_its_message() -> None:
    n = _n()
    failed = n.on_session_update(
        _output_update("", "failed", rawOutput={"error": {"message": "exit 2", "code": 2}})
    )
    assert next(e for e in failed if isinstance(e, ToolFailedPayload)).message == "exit 2"


def test_a_partial_approval_input_takes_the_command_the_tool_call_reported() -> None:
    """The command guard sees the command even when the request's input lacks it."""
    n = _n()
    n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "t1",
                "name": "run_command",
                "title": "touch x",
                "status": "pending",
                "rawInput": {"CommandLine": "touch x", "Cwd": "/workspace"},
            },
        }
    )
    asked = n.on_permission_request(
        {
            "options": [{"optionId": "allow", "kind": "allow_once"}],
            "toolCall": {
                "toolCallId": "t1",
                "name": "run_command",
                "rawInput": {"toolSummary": "Create x"},
            },
        },
        interaction_id=uuid4(),
    )[0]
    assert isinstance(asked, InteractionRequestedPayload)
    assert isinstance(asked.request, ApprovalRequestPayload)
    assert asked.request.action == CommandApprovalAction.from_shell_line("touch x")


def test_a_zero_token_count_is_reported_not_dropped() -> None:
    """A count of 0 is a count, not a missing one: agy 1.4.12 reports
    ``cachedReadTokens: 0`` on every recorded prompt response."""
    usage = _n().on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "usage_update",
                "inputTokens": 0,
                "input_tokens": 9,
                "outputTokens": 5,
                "totalTokens": 5,
                "cachedReadTokens": 0,
                "cachedInputTokens": 7,
            },
        }
    )
    assert isinstance(usage[0], UsageUpdatedPayload)
    assert usage[0].input_tokens == 0
    assert usage[0].output_tokens == 5
    assert usage[0].cached_input_tokens == 0


@pytest.mark.parametrize(
    ("error", "expected_code", "expected_message"),
    [
        (
            JsonRpcRemoteError(-32603, "The model is overloaded"),
            "provider_overloaded",
            "The model is overloaded",
        ),
        # The reason an agent words only in the error's data.
        (
            JsonRpcRemoteError(
                -32603, "Internal error", {"details": "The model is overloaded. Try again."}
            ),
            "provider_overloaded",
            "The model is overloaded. Try again.",
        ),
        (
            JsonRpcRemoteError(-32603, "Internal error", {"error": {"type": "overloaded_error"}}),
            "provider_overloaded",
            "overloaded_error",
        ),
        (
            JsonRpcRemoteError(-32603, "Internal error", {"details": "bad prompt"}),
            "prompt_error",
            "bad prompt",
        ),
        (JsonRpcRemoteError(-32602, "Invalid params"), "prompt_error", "Invalid params"),
    ],
)
def test_a_prompt_the_agent_failed_names_an_overloaded_provider(
    error: JsonRpcRemoteError, expected_code: str, expected_message: str
) -> None:
    n = _n()

    failed = n.on_prompt_terminal("error", remote_error=error)

    assert [(e.error_code, e.message) for e in failed if isinstance(e, TurnFailedPayload)] == [
        (expected_code, expected_message)
    ]


def test_a_failed_prompt_message_is_redacted() -> None:
    n = _n()
    n.set_redaction_patterns(("SECRET",))
    remote = n.on_prompt_terminal(
        "error", remote_error=JsonRpcRemoteError(-32000, "401 for key SECRET")
    )
    n2 = _n()
    n2.set_redaction_patterns(("SECRET",))
    other = n2.on_prompt_terminal("error", error_message="bad header SECRET")
    n3 = _n()
    n3.set_redaction_patterns(("SECRET",))
    refused = n3.on_prompt_terminal("refusal", error_message="refused SECRET")

    assert [e.message for e in (*remote, *other, *refused) if isinstance(e, TurnFailedPayload)] == [
        "401 for key [REDACTED]",
        "bad header [REDACTED]",
        "refused [REDACTED]",
    ]


def test_a_secret_split_across_chunks_of_one_message_is_redacted_before_the_next_starts() -> None:
    """What the model writes was published unredacted before 2026-11-17; a
    secret at the end of one message is held back until the message ends."""
    n = _n()
    n.set_redaction_patterns(("SECRET123",))

    def chunk(kind: str, text: str, message_id: str | None = None) -> list[object]:
        update: dict[str, object] = {
            "sessionUpdate": kind,
            "content": {"type": "text", "text": text},
        }
        if message_id is not None:
            update["messageId"] = message_id
        return list(n.on_session_update({"sessionId": "sess-1", "update": update}))

    events = [
        *chunk("agent_thought_chunk", "thinking SEC"),
        *chunk("agent_thought_chunk", "RET123 over"),
        *chunk("agent_message_chunk", "the key is SECR", "m1"),
        *chunk("agent_message_chunk", "ET1", "m1"),
        *chunk("agent_message_chunk", "23", "m1"),
        *chunk("agent_message_chunk", "Next.", "m2"),
        *n.on_prompt_terminal("end_turn"),
    ]

    published = [
        event.text
        for event in events
        if isinstance(event, (AssistantMessageDeltaPayload, ReasoningDeltaPayload))
    ]
    assert not any("SECRET123" in text or "RET1" in text for text in published)
    messages = [
        event.text for event in events if isinstance(event, AssistantMessageCompletedPayload)
    ]
    assert messages == ["the key is [REDACTED]", "Next."]
    (reasoning,) = [event.text for event in events if isinstance(event, ReasoningCompletedPayload)]
    assert reasoning == "thinking [REDACTED] over"
    # The deltas of each message append to its completed text.
    first = [e for e in events if isinstance(e, AssistantMessageDeltaPayload)][:-1]
    assert "".join(e.text for e in first) == "the key is [REDACTED]"


def test_context_window_usage_outside_a_turn_is_dropped() -> None:
    """agy 1.5 sends ``usage_update`` {used, size} before the first turn and after one ends."""
    n = AcpSessionNormalizer()
    n.set_session("sess-1")
    window = {
        "sessionId": "sess-1",
        "update": {"sessionUpdate": "usage_update", "used": 0, "size": 1048576},
    }
    assert n.on_session_update(window) == []

    with pytest.raises(DomainError) as exc:
        n.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "stray"},
                },
            }
        )
    assert exc.value.code is ErrorCode.PROTOCOL_ERROR

    n.begin_turn(uuid4())
    in_turn = {**window, "update": {**window["update"], "used": 8669}}
    assert n.on_session_update(in_turn) == []


def _agent_chunk(text: str) -> dict[str, object]:
    return {
        "sessionId": "sess-1",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": text},
        },
    }


@pytest.mark.parametrize(
    ("chunks", "expected_code", "expected_message"),
    [
        (
            [
                "\n⚠ request failed (code 429): "
                '{"error": "provider_request_failed", "status": 429}\n'
            ],
            "provider_rate_limited",
            '⚠ request failed (code 429): {"error": "provider_request_failed", "status": 429}',
        ),
        (
            ["\n⚠ request failed: RESOURCE_EXHAUSTED\n"],
            "provider_rate_limited",
            "⚠ request failed: RESOURCE_EXHAUSTED",
        ),
        (
            ["\n⚠ request failed (code 8): RESOURCE_EXHAUSTED\n"],
            "provider_rate_limited",
            "⚠ request failed (code 8): RESOURCE_EXHAUSTED",
        ),
        (
            [
                "Looking at the files.",
                "\n⚠ request failed (code 429): ",
                '{"error": "provider_request_failed", "status": 429}\n',
            ],
            "provider_rate_limited",
            '⚠ request failed (code 429): {"error": "provider_request_failed", "status": 429}',
        ),
    ],
)
def test_agy_provider_request_failure_banner_fails_the_turn(
    chunks: list[str], expected_code: str, expected_message: str
) -> None:
    """agy emits provider failures (like HTTP 429) as a message banner before end_turn."""
    n = _n()
    for chunk in chunks:
        n.on_session_update(_agent_chunk(chunk))
    terminal = n.on_prompt_terminal("end_turn")

    assert not any(isinstance(e, TurnCompletedPayload) for e in terminal)
    assert [(e.error_code, e.message) for e in terminal if isinstance(e, TurnFailedPayload)] == [
        (expected_code, expected_message)
    ]


def test_agy_provider_failure_banner_classifies_http_status_and_redacts() -> None:
    n = _n()
    n.set_redaction_patterns(("SECRET",))
    banner = '\n⚠ request failed (code 529): {"error": "overloaded", "token": "SECRET"}\n'
    n.on_session_update(_agent_chunk(banner))
    terminal = n.on_prompt_terminal("end_turn")

    assert [(e.error_code, e.message) for e in terminal if isinstance(e, TurnFailedPayload)] == [
        (
            "provider_overloaded",
            '⚠ request failed (code 529): {"error": "overloaded", "token": "[REDACTED]"}',
        )
    ]


@pytest.mark.parametrize(
    "chunks",
    [
        [
            "The harness printed ⚠ request failed (code 429): "
            '{"error": "provider_request_failed", "status": 429} in the log.'
        ],
        [
            "The harness printed ",
            '⚠ request failed (code 429): {"error": "provider_request_failed", "status": 429}',
        ],
        [
            'Observed:\n⚠ request failed (code 429): {"status": 429}\nThat was fixed.',
        ],
        [
            '⚠ request failed (code 429): {"status": 429}\nThat came from rate limiting.',
        ],
    ],
)
def test_prose_mentioning_request_failed_banner_still_completes(chunks: list[str]) -> None:
    n = _n()
    for chunk in chunks:
        n.on_session_update(_agent_chunk(chunk))
    terminal = n.on_prompt_terminal("end_turn")

    assert any(isinstance(e, TurnCompletedPayload) for e in terminal)
    assert not any(isinstance(e, TurnFailedPayload) for e in terminal)


def test_tool_output_deltas_redact_split_secrets_and_flush_on_completion() -> None:
    n = _n()
    n.set_redaction_patterns(("SECRET123",))
    n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {"sessionUpdate": "tool_call", "toolCallId": "t1", "name": "run_command"},
        }
    )

    def tool_update(**fields: object) -> list[object]:
        return list(
            n.on_session_update(
                {
                    "sessionId": "sess-1",
                    "update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1", **fields},
                }
            )
        )

    events = [
        *tool_update(content="token=SEC"),
        *tool_update(content="token=SECRET123 tail"),
        *tool_update(content="token=SECRET123 tail end=SECR"),
        *tool_update(status="completed"),
    ]

    deltas = [e.text for e in events if isinstance(e, ToolOutputDeltaPayload)]
    assert not any("SECRET123" in text or "RET123" in text for text in deltas)
    assert "".join(deltas) == "token=[REDACTED] tail end=SECR"
    (completed,) = [e for e in events if isinstance(e, ToolCompletedPayload)]
    assert completed.output_tail == "token=[REDACTED] tail end=SECR"

    plain = _n()
    plain.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {"sessionUpdate": "tool_call", "toolCallId": "t2", "name": "run_command"},
        }
    )
    plain_events = [
        *plain.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "t2",
                    "content": "hello ",
                },
            }
        ),
        *plain.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "t2",
                    "content": "hello world",
                    "status": "completed",
                },
            }
        ),
    ]
    assert [e.text for e in plain_events if isinstance(e, ToolOutputDeltaPayload)] == [
        "hello ",
        "world",
    ]
