"""OpenCode normalizer mapping tests."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import uuid4

import pytest
from tth_types.enums import (
    ApprovalDecision,
    ErrorCode,
    FileOperation,
    InteractionKind,
    ToolOutcome,
)
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    CostUpdatedPayload,
    InteractionRequestedPayload,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ReasoningStartedPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TurnCompletedPayload,
    TurnFailedPayload,
    TurnInterruptedPayload,
    TurnOutcomeUnknownPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import (
    CANONICAL_TOOL_TAIL_BYTES,
    ApprovalAction,
    ApprovalRequestPayload,
    CommandApprovalAction,
    FileApprovalAction,
)
from tth_types.stream_contract import streamed_items

from tests import native_stream
from tth_opencode.harness.normalizer import OpenCodeNormalizer


def _delta(
    *,
    session_id: str = "sess-1",
    message_id: str = "m1",
    part_id: str = "p1",
    field: str = "text",
    delta: str = "hi",
) -> dict[str, object]:
    return {
        "type": "message.part.delta",
        "properties": {
            "sessionID": session_id,
            "messageID": message_id,
            "partID": part_id,
            "field": field,
            "delta": delta,
        },
    }


def _status(*, session_id: str = "sess-1", status: str) -> dict[str, object]:
    return {
        "type": "session.status",
        "properties": {
            "sessionID": session_id,
            "status": status,
        },
    }


def _step(
    part_id: str,
    *,
    session_id: str = "sess-1",
    input_tokens: int = 10,
    output_tokens: int = 2,
    cached_tokens: int = 4,
    total_tokens: int | None = 12,
) -> dict[str, object]:
    tokens: dict[str, object] = {
        "input": input_tokens,
        "output": output_tokens,
        "reasoning": 1,
        "cache": {"read": cached_tokens, "write": 3},
    }
    if total_tokens is not None:
        tokens["total"] = total_tokens
    return {
        "id": part_id,
        "sessionID": session_id,
        "messageID": f"message-{part_id}",
        "type": "step-finish",
        "reason": "stop",
        "cost": 0.1,
        "tokens": tokens,
    }


def test_part_delta_emits_start_then_sequenced_deltas_with_redaction() -> None:
    n = OpenCodeNormalizer()
    n.set_redaction_patterns(("SECRET",))
    n.set_session("sess-1")
    turn = uuid4()
    n.begin_turn(turn)

    first = n.on_server_event(_delta(delta="hello SECRET"))
    assert isinstance(first[0], AssistantMessageStartedPayload)
    assert first[0].turn_id == turn
    assert isinstance(first[1], AssistantMessageDeltaPayload)
    assert first[1].sequence == 1
    # The text's end is held back while a secret could still go on in the next delta.
    assert first[1].text == "hello [REDA"

    second = n.on_server_event(_delta(delta=" world"))
    assert len(second) == 1
    assert isinstance(second[0], AssistantMessageDeltaPayload)
    assert second[0].sequence == 2
    assert second[0].message_id == first[0].message_id

    last, completed = n.on_server_event(_status(status="idle"))[:2]
    assert isinstance(last, AssistantMessageDeltaPayload) and last.sequence == 3
    assert isinstance(completed, AssistantMessageCompletedPayload)
    assert first[1].text + second[0].text + last.text == completed.text == "hello [REDACTED] world"


def test_a_secret_split_across_deltas_is_redacted() -> None:
    n = native_stream.turn(redaction=("SECRETKEY",))
    events = native_stream.feed(
        n,
        *native_stream.streamed_part("prt_r", "reasoning", ("it reads SEC", "RETKEY there")),
        *native_stream.streamed_part("prt_t", "text", ("the key SECR", "ETK", "EY is set")),
        native_stream.idle(),
    )
    assert all("SECRETKEY" not in getattr(event, "text", "") for event in events)
    (reasoning,) = streamed_items(events, "reasoning")
    (message,) = streamed_items(events, "message")
    assert reasoning.appended == reasoning.completed == "it reads [REDACTED] there"
    assert message.appended == message.completed == "the key [REDACTED] is set"


def test_reasoning_parts_stream_as_reasoning_and_stay_out_of_the_message() -> None:
    """Before 2026-11-17 a reasoning part's deltas were published as the answer's text."""
    n = native_stream.turn()
    announced = native_stream.feed(
        n, native_stream.part_updated("prt_r", "reasoning", "", ended=False)
    )
    assert announced == []
    thinking = native_stream.feed(
        n, native_stream.part_delta("prt_r", "weigh "), native_stream.part_delta("prt_r", "it")
    )
    assert [type(event) for event in thinking] == [
        ReasoningStartedPayload,
        ReasoningDeltaPayload,
        ReasoningDeltaPayload,
    ]
    ended = native_stream.feed(
        n, native_stream.part_updated("prt_r", "reasoning", "weigh it", ended=True)
    )
    assert [type(event) for event in ended] == [ReasoningCompletedPayload]
    # A delta that trails the part's end is not the answer's text either.
    assert native_stream.feed(n, native_stream.part_delta("prt_r", " late")) == []
    answer = native_stream.feed(
        n, *native_stream.streamed_part("prt_t", "text", ("Do", " it.")), native_stream.idle()
    )
    (reasoning,) = streamed_items(thinking + ended, "reasoning")
    (message,) = streamed_items(answer, "message")
    assert reasoning.completed == "weigh it"
    assert message.completed == "Do it."
    assert not any(isinstance(event, ReasoningCompletedPayload) for event in answer)


def test_each_reasoning_part_is_a_reasoning_of_its_own() -> None:
    n = native_stream.turn()
    events = native_stream.feed(
        n,
        *native_stream.streamed_part("prt_1", "reasoning", ("first ", "thought")),
        *native_stream.streamed_part("prt_2", "reasoning", ("second ", "thought")),
        native_stream.idle(),
    )
    first, second = streamed_items(events, "reasoning")
    assert first.item_id != second.item_id
    assert (first.completed, second.completed) == ("first thought", "second thought")


def test_a_reasoning_part_s_whole_text_wins_over_its_deltas() -> None:
    n = native_stream.turn()
    events = native_stream.feed(
        n,
        native_stream.part_updated("prt_lost", "reasoning", "", ended=False),
        native_stream.part_delta("prt_lost", "a tho"),
        # The stream lost its tail: the whole part supplies it.
        native_stream.part_updated("prt_lost", "reasoning", "a thought", ended=True),
        native_stream.part_updated("prt_other", "reasoning", "", ended=False),
        native_stream.part_delta("prt_other", "one thing"),
        # Deltas cannot take text back: the completion carries the whole text.
        native_stream.part_updated("prt_other", "reasoning", "another", ended=True),
        # A part that arrives whole, with no delta, is published whole.
        native_stream.part_updated("prt_whole", "reasoning", "all at once", ended=True),
        # A part with no text (the provider keeps it) is no reasoning.
        native_stream.part_updated("prt_empty", "reasoning", "", ended=True),
    )
    lost, other, whole = streamed_items(events, "reasoning")
    assert (lost.deltas, lost.completed) == (["a tho", "ught"], "a thought")
    assert (other.deltas, other.completed) == (["one thing"], "another")
    assert (whole.deltas, whole.completed) == (["all at once"], "all at once")


def test_a_reasoning_part_that_never_ended_completes_with_the_turn() -> None:
    n = native_stream.turn(redaction=("SECRETKEY",))
    streamed = native_stream.feed(
        n,
        native_stream.part_updated("prt_r", "reasoning", "", ended=False),
        native_stream.part_delta("prt_r", "half a thought"),
    )
    closing = native_stream.feed(n, native_stream.idle())
    (reasoning,) = streamed_items(streamed + closing, "reasoning")
    assert reasoning.appended == reasoning.completed == "half a thought"
    assert isinstance(closing[-1], TurnCompletedPayload)


def test_reasoning_of_another_session_or_a_resync_is_not_published() -> None:
    n = native_stream.turn()
    foreign = native_stream.part_updated("prt_r", "reasoning", "elsewhere", ended=True)
    foreign["properties"]["part"]["sessionID"] = "ses_other"
    assert native_stream.feed(n, foreign) == []
    n.set_session(native_stream.SESSION, resync=True)
    whole = native_stream.part_updated("prt_r", "reasoning", "replayed", ended=True)
    assert native_stream.feed(n, whole) == []


def _tool_event(status: str, *, session_id: str = "sess-1", **state: object) -> dict[str, object]:
    return {
        "id": f"evt_{status}",
        "type": "message.part.updated",
        "properties": {
            "part": {
                "id": "part-read",
                "sessionID": session_id,
                "messageID": "message-read",
                "type": "tool",
                "callID": "call-read",
                "tool": "read",
                "state": {"status": status, "input": {"filePath": "/tmp/file"}, **state},
            }
        },
    }


def test_tool_lifecycle_redacts_and_deduplicates_updates() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.set_redaction_patterns(("SECRET",))
    turn = uuid4()
    n.begin_turn(turn)
    assert n.on_server_event(_tool_event("pending")) == []
    running = _tool_event("running", input={"paths": ["/SECRET", {"token": "SECRET"}], "limit": 5})
    requested, started = n.on_server_event(running)
    assert isinstance(requested, ToolRequestedPayload)
    assert requested.arguments == {"paths": ["/[REDACTED]", {"token": "[REDACTED]"}], "limit": 5}
    assert isinstance(started, ToolStartedPayload)
    assert started.turn_id == turn
    assert started.tool_name == "read"
    assert requested.tool_id == started.tool_id
    assert n.on_server_event(running) == []

    completed = _tool_event("completed", output="文" * CANONICAL_TOOL_TAIL_BYTES + "SECRET")
    result = n.on_server_event(completed)
    assert len(result) == 1
    assert isinstance(result[0], ToolCompletedPayload)
    assert result[0].tool_id == started.tool_id
    assert result[0].outcome is ToolOutcome.SUCCESS
    assert result[0].output_tail.endswith("[REDACTED]")
    assert len(result[0].output_tail.encode()) <= CANONICAL_TOOL_TAIL_BYTES
    assert n.on_server_event(completed) == []
    assert n.on_server_event(running) == []

    restored = OpenCodeNormalizer()
    restored.set_session("sess-1")
    restored.begin_turn(turn)
    restored.import_seen(*n.export_seen())
    assert restored.on_server_event(completed) == []


@pytest.mark.parametrize("status", ["completed", "error"])
def test_tool_terminal_snapshot_includes_start_when_running_update_was_missed(status: str) -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.set_redaction_patterns(("SECRET",))
    n.begin_turn(uuid4())
    event = _tool_event(status, output="file contents", error="Cannot read SECRET")
    requested, started, terminal = n.on_server_event(event)
    assert isinstance(requested, ToolRequestedPayload)
    assert isinstance(started, ToolStartedPayload)
    assert isinstance(terminal, (ToolCompletedPayload, ToolFailedPayload))
    assert requested.tool_id == started.tool_id == terminal.tool_id
    if status == "error":
        assert isinstance(terminal, ToolFailedPayload)
        assert terminal.message == "Cannot read [REDACTED]"
    else:
        assert isinstance(terminal, ToolCompletedPayload)
        assert terminal.output_tail == "file contents"
    assert n.on_server_event(event) == []


def test_tool_updates_filter_nested_session_ids_and_resync() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    assert n.on_server_event(_tool_event("running")) == []
    n.begin_turn(uuid4())
    n.set_session("sess-1", resync=True)
    assert n.on_server_event(_tool_event("running")) == []
    n.set_session("sess-1")
    assert n.on_server_event(_tool_event("running", session_id="foreign")) == []
    n.on_server_event(
        {"type": "session.created", "properties": {"info": {"id": "child", "parentID": "sess-1"}}}
    )
    child = n.on_server_event(_tool_event("running", session_id="child"))
    parent = n.on_server_event(_tool_event("running"))
    assert isinstance(child[1], ToolStartedPayload)
    assert isinstance(parent[1], ToolStartedPayload)
    assert child[1].tool_id != parent[1].tool_id


def test_resync_and_no_turn_emit_empty() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1", resync=True)
    assert n.on_server_event(_delta()) == []

    n.set_session("sess-1", resync=False)
    assert n.on_server_event(_delta()) == []


def test_session_status_idle_completed_aborted_error() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")

    turn = uuid4()
    n.begin_turn(turn)
    n.on_server_event(_delta(delta="done"))
    completed = n.on_server_event(_status(status="idle"))
    assert any(isinstance(e, AssistantMessageCompletedPayload) for e in completed)
    assert any(isinstance(e, TurnCompletedPayload) for e in completed)
    assert not n.turn_active

    n.begin_turn(uuid4())
    done = n.on_server_event(_status(status="completed"))
    assert any(isinstance(e, TurnCompletedPayload) for e in done)

    n.begin_turn(uuid4())
    aborted = n.on_server_event(_status(status="aborted"))
    assert any(isinstance(e, TurnInterruptedPayload) for e in aborted)

    n.begin_turn(uuid4())
    failed = n.on_server_event(_status(status="error"))
    assert any(isinstance(e, TurnFailedPayload) for e in failed)


def _message_updated(*, session_id: str, role: str = "assistant") -> dict[str, object]:
    return {
        "type": "message.updated",
        "properties": {
            "info": {
                "id": "m1",
                "sessionID": session_id,
                "role": role,
                "providerID": "opencode",
                "modelID": "big-pickle",
            }
        },
    }


def test_completed_message_names_the_model_that_wrote_it() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.on_server_event(
        {"type": "session.created", "properties": {"info": {"id": "child-1", "parentID": "sess-1"}}}
    )
    n.begin_turn(uuid4())
    assert n.on_server_event(_message_updated(session_id="sess-1", role="user")) == []
    assert n.on_server_event(_message_updated(session_id="child-1")) == []
    n.on_server_event(_delta(delta="done"))
    unreported = n.on_server_event(_status(status="idle"))

    n.begin_turn(uuid4())
    assert n.on_server_event(_message_updated(session_id="sess-1")) == []
    n.on_server_event(_delta(message_id="m2", part_id="p2", delta="done"))
    reported = n.on_server_event(_status(status="idle"))

    def models(events: Sequence[object]) -> list[str | None]:
        return [e.model for e in events if isinstance(e, AssistantMessageCompletedPayload)]

    assert models(unreported) == [None]
    assert models(reported) == ["opencode/big-pickle"]


def _session_error(
    name: str, *, session_id: str = "sess-1", message: str = "", **data: object
) -> dict[str, object]:
    return {
        "type": "session.error",
        "properties": {
            "sessionID": session_id,
            "error": {"name": name, "data": {"message": message, **data}},
        },
    }


def test_session_error_ends_the_turn_an_abort_as_interrupted() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.on_server_event(
        {"type": "session.created", "properties": {"info": {"id": "child-1", "parentID": "sess-1"}}}
    )

    n.begin_turn(uuid4())
    assert n.on_server_event(_session_error("MessageAbortedError", session_id="child-1")) == []
    aborted = n.on_server_event(_session_error("MessageAbortedError"))
    # The idle that follows finds the turn already ended.
    assert n.on_server_event(_status(status="idle")) == []

    n.begin_turn(uuid4())
    failed = n.on_server_event(_session_error("ProviderAuthError", message="bad key"))

    assert [type(e).__name__ for e in aborted] == ["TurnInterruptedPayload"]
    assert [(e.error_code, e.message) for e in failed if isinstance(e, TurnFailedPayload)] == [
        ("provider_error", "ProviderAuthError: bad key")
    ]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # OpenCode 1.19's APIError: the provider's status and body beside the message.
        (
            _session_error("APIError", message="Too many requests", statusCode=429),
            "provider_rate_limited",
        ),
        (
            _session_error("APIError", message="Service unavailable", statusCode=529),
            "provider_overloaded",
        ),
        (
            _session_error(
                "APIError", message="The model big-pickle was not found", statusCode=404
            ),
            "model_unavailable",
        ),
        (
            _session_error(
                "APIError",
                message="Upstream error",
                statusCode=503,
                responseBody='{"type":"error","error":{"type":"overloaded_error"}}',
            ),
            "provider_overloaded",
        ),
        (_session_error("APIError", message="Overloaded"), "provider_overloaded"),
        # A status that puts the request at fault is not overturned by the words.
        (
            _session_error("APIError", message="The server is overloaded", statusCode=400),
            "provider_error",
        ),
        (
            _session_error("APIError", message="The server is overloaded", statusCode=401),
            "authentication_failed",
        ),
        (_session_error("APIError", message="Not Found", statusCode=404), "provider_error"),
        (_session_error("APIError", message="boom", statusCode="529"), "provider_error"),
        (_session_error("UnknownError"), "provider_error"),
    ],
)
def test_session_error_code_names_what_the_provider_answered(
    error: dict[str, object], expected: str
) -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())

    failed = n.on_server_event(error)

    assert [e.error_code for e in failed if isinstance(e, TurnFailedPayload)] == [expected]


@pytest.mark.parametrize("terminal_status", ["idle", "error"])
def test_assistant_message_error_fails_turn_on_terminal_status_without_session_error(
    terminal_status: str,
) -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())
    n.on_server_event(
        {
            "type": "message.updated",
            "properties": {
                "info": {
                    "id": "m1",
                    "sessionID": "sess-1",
                    "role": "assistant",
                    "error": {
                        "name": "APIError",
                        "data": {"message": "Rate limit exceeded", "statusCode": 429},
                    },
                }
            },
        }
    )
    # A non-terminal status before completion must not clear the pending message error.
    assert n.on_server_event(_status(status="busy")) == []
    terminal = n.on_server_event(_status(status=terminal_status))
    assert not any(isinstance(e, TurnCompletedPayload) for e in terminal)
    assert [(e.error_code, e.message) for e in terminal if isinstance(e, TurnFailedPayload)] == [
        ("provider_rate_limited", "APIError: Rate limit exceeded")
    ]


def test_session_error_message_is_redacted() -> None:
    n = OpenCodeNormalizer()
    n.set_redaction_patterns(("SECRET",))
    n.set_session("sess-1")
    n.begin_turn(uuid4())

    failed = n.on_server_event(_session_error("APIError", message="401 for key SECRET"))

    assert [e.message for e in failed if isinstance(e, TurnFailedPayload)] == [
        "APIError: 401 for key [REDACTED]"
    ]


def test_child_sessions_accepted_via_parent_id() -> None:
    n = OpenCodeNormalizer()
    n.set_session("parent")
    n.begin_turn(uuid4())

    assert (
        n.on_server_event(
            {
                "type": "session.created",
                "properties": {"info": {"id": "child-1", "parentID": "parent"}},
            }
        )
        == []
    )
    assert n.accepts_session("child-1")

    events = n.on_server_event(_delta(session_id="child-1", delta="from-child"))
    assert any(isinstance(e, AssistantMessageDeltaPayload) for e in events)

    # Foreign session is ignored.
    assert n.on_server_event(_delta(session_id="other", delta="x")) == []


@pytest.mark.parametrize(
    ("event_type", "status"),
    [
        ("session.idle", None),
        ("session.status", {"type": "idle"}),
    ],
)
def test_child_session_terminal_does_not_complete_parent(
    event_type: str,
    status: object,
) -> None:
    normalizer = OpenCodeNormalizer()
    normalizer.set_session("parent")
    normalizer.begin_turn(uuid4())
    normalizer.on_server_event(
        {
            "type": "session.created",
            "properties": {"info": {"id": "child-1", "parentID": "parent"}},
        }
    )
    properties: dict[str, object] = {"sessionID": "child-1"}
    if status is not None:
        properties["status"] = status

    assert normalizer.on_server_event({"type": event_type, "properties": properties}) == []
    parent_terminal = normalizer.on_server_event(_status(session_id="parent", status="idle"))
    assert any(isinstance(event, TurnCompletedPayload) for event in parent_terminal)


def test_unknown_event_type_is_unsupported() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    with pytest.raises(DomainError) as exc:
        n.on_server_event({"type": "weird.event", "properties": {"sessionID": "sess-1"}})
    assert exc.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT


def test_known_noise_event_types_are_ignored() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    for event_type in (
        "server.connected",
        "catalog.updated",
        "integration.updated",
        "plugin.added",
        "reference.updated",
        "message.updated",
        "message.part.updated",
        "session.created",
        "session.updated",
        "session.diff",
        "todo.updated",
        "permission.asked",
    ):
        assert n.on_server_event({"type": event_type, "properties": {"sessionID": "sess-1"}}) == []


def test_step_usage_aggregates_unique_parent_and_child_parts_before_terminal() -> None:
    normalizer = OpenCodeNormalizer()
    normalizer.set_session("sess-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id, root_message_id="root-message")

    parent = {
        "type": "message.part.updated",
        "properties": {"part": _step("step-1")},
    }
    normalizer.on_server_event(parent)
    normalizer.on_server_event(parent)
    normalizer.on_server_event(
        {
            "type": "session.created",
            "properties": {"info": {"id": "child-1", "parentID": "sess-1"}},
        }
    )
    normalizer.on_server_event(
        {
            "type": "message.part.updated",
            "properties": {
                "part": _step(
                    "step-2",
                    session_id="child-1",
                    input_tokens=20,
                    output_tokens=5,
                    cached_tokens=6,
                    total_tokens=None,
                )
            },
        }
    )

    terminal = normalizer.on_server_event(_status(status="idle"))
    usage = next(event for event in terminal if isinstance(event, UsageUpdatedPayload))
    # OpenCode's input leaves its cache reads out; the canonical input has them.
    assert usage.input_tokens == 10 + 4 + 20 + 6
    assert usage.output_tokens == 7
    assert usage.cached_input_tokens == 10
    assert usage.total_tokens is None
    assert terminal.index(usage) < len(terminal) - 1
    cost = next(event for event in terminal if isinstance(event, CostUpdatedPayload))
    assert cost.cost == "0.2"
    assert cost.currency == "USD"
    assert cost.turn_id == turn_id
    assert terminal.index(cost) < len(terminal) - 1


def test_history_usage_starts_at_current_root_message() -> None:
    normalizer = OpenCodeNormalizer()
    normalizer.set_session("sess-1")
    normalizer.begin_turn(uuid4(), root_message_id="root-message")
    normalizer.on_message_history(
        "sess-1",
        [
            {"info": {"id": "old"}, "parts": [_step("old-step", input_tokens=999)]},
            {"info": {"id": "root-message"}, "parts": []},
            {"info": {"id": "answer"}, "parts": [_step("current-step")]},
        ],
        after_message_id="root-message",
    )

    terminal = normalizer.on_server_event(_status(status="idle"))
    usage = next(event for event in terminal if isinstance(event, UsageUpdatedPayload))
    assert usage.input_tokens == 10 + 4
    cost = next(event for event in terminal if isinstance(event, CostUpdatedPayload))
    assert cost.cost == "0.1"

    # Resuming a session starts a new turn's total, without billing old history again.
    normalizer.begin_turn(uuid4(), root_message_id="next-root")
    free_step = {**_step("free-step"), "cost": 0}
    normalizer.on_message_history(
        "sess-1",
        [
            {"info": {"id": "answer"}, "parts": [_step("current-step")]},
            {"info": {"id": "next-root"}, "parts": []},
            {"info": {"id": "next-answer"}, "parts": [free_step]},
        ],
        after_message_id="next-root",
    )
    terminal = normalizer.on_server_event(_status(status="idle"))
    cost = next(event for event in terminal if isinstance(event, CostUpdatedPayload))
    assert cost.cost == "0.0"


def test_on_permission_and_outcome_unknown() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    turn = uuid4()
    interaction_id = uuid4()

    with pytest.raises(DomainError) as exc:
        n.on_permission(
            permission_id="p1",
            tool="bash",
            title="Run bash",
            interaction_id=interaction_id,
        )
    assert exc.value.code is ErrorCode.INVALID_STATE

    n.begin_turn(turn)
    events = n.on_permission(
        permission_id="p1",
        tool="bash",
        title="Run bash",
        interaction_id=interaction_id,
    )
    assert len(events) == 1
    assert isinstance(events[0], InteractionRequestedPayload)
    assert events[0].kind is InteractionKind.APPROVAL
    assert isinstance(events[0].request, ApprovalRequestPayload)
    assert events[0].request.available_decisions == (
        ApprovalDecision.ALLOW_ONCE,
        ApprovalDecision.DENY,
        ApprovalDecision.CANCEL,
    )

    unknown = n.on_outcome_unknown("stream lost")
    assert isinstance(unknown[-1], TurnOutcomeUnknownPayload)
    assert unknown[-1].message == "stream lost"
    assert n.on_outcome_unknown("no turn") == []


def _approval(permission: str | None, metadata: dict[str, object]) -> ApprovalRequestPayload:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())
    events = n.on_permission(
        permission_id="per_1",
        tool="tool",
        title=None,
        interaction_id=uuid4(),
        permission=permission,
        metadata=metadata,
    )
    assert isinstance(events[0], InteractionRequestedPayload)
    request = events[0].request
    assert isinstance(request, ApprovalRequestPayload)
    return request


def test_bash_permission_maps_command_from_metadata() -> None:
    request = _approval("bash", {"command": "git status --short"})
    assert request.action == CommandApprovalAction.from_shell_line("git status --short")
    assert request.command_args == ("git status --short",)
    assert request.path is None
    assert request.operation is None


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        # edit and write tools: one absolute filepath plus a diff.
        (
            {"filepath": "/w/src/a.py", "diff": "..."},
            FileApprovalAction(path="/w/src/a.py", operation=FileOperation.MODIFY),
        ),
        # apply_patch: per-file changes in ``files``.
        (
            {"filepath": "new.py", "files": [{"filePath": "/w/new.py", "type": "add"}]},
            FileApprovalAction(path="/w/new.py", operation=FileOperation.CREATE),
        ),
        (
            {"filepath": "a.py", "files": [{"filePath": "/w/a.py", "type": "update"}]},
            FileApprovalAction(path="/w/a.py", operation=FileOperation.MODIFY),
        ),
        (
            {"filepath": "old.py", "files": [{"filePath": "/w/old.py", "type": "delete"}]},
            FileApprovalAction(path="/w/old.py", operation=FileOperation.DELETE),
        ),
    ],
)
def test_edit_permission_maps_file_action(
    metadata: dict[str, object], expected: FileApprovalAction
) -> None:
    request = _approval("edit", metadata)
    assert request.action == expected
    assert request.path == expected.path
    assert request.operation is expected.operation
    assert request.command_args is None


@pytest.mark.parametrize(
    ("permission", "metadata"),
    [
        (None, {"command": "ls"}),
        ("bash", {}),
        ("bash", {"command": ["ls"]}),
        # external_directory carries the command too, but approves a directory.
        ("external_directory", {"command": "ls /etc", "directories": ["/etc"]}),
        ("webfetch", {"url": "https://example.com"}),
        ("read", {}),
        ("edit", {"diff": "..."}),
        ("edit", {"filepath": ""}),
        # A multi-file patch joins its paths into ``filepath``; never split it.
        (
            "edit",
            {
                "filepath": "a.py, b.py",
                "files": [
                    {"filePath": "/w/a.py", "type": "update"},
                    {"filePath": "/w/b.py", "type": "update"},
                ],
            },
        ),
        ("edit", {"filepath": "a.py", "files": "a.py"}),
        ("edit", {"files": [{"filePath": "/w/a.py", "type": "rename"}]}),
        ("edit", {"files": [{"type": "add"}]}),
        (
            "edit",
            {"files": [{"filePath": "/w/a.py", "type": "update", "movePath": "/w/b.py"}]},
        ),
    ],
)
def test_unmappable_permission_has_no_action(
    permission: str | None, metadata: dict[str, object]
) -> None:
    request = _approval(permission, metadata)
    action: ApprovalAction | None = request.action
    assert action is None
    assert request.command_args is None
    assert request.path is None
    assert request.operation is None


def test_part_delta_skips_non_text_and_empty() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())
    assert n.on_server_event(_delta(field="thinking", delta="x")) == []
    assert n.on_server_event(_delta(field="text", delta="")) == []


def test_export_import_seen() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())
    n.on_server_event(_delta(delta="a"))
    native_ids, offsets = n.export_seen()
    assert offsets
    other = OpenCodeNormalizer()
    other.import_seen(native_ids, offsets)
    other.set_session("sess-1")
    other.begin_turn(uuid4())
    assert other.on_server_event(_delta(delta="a")) == []


def _assistant(message_id: str, parent_id: str) -> dict[str, object]:
    info = {"id": message_id, "role": "assistant", "sessionID": "sess-1", "parentID": parent_id}
    return {"type": "message.updated", "properties": {"info": info}}


def test_a_steer_answered_in_the_busy_period_ends_with_it() -> None:
    # OpenCode 1.18.19 answers a message posted while it is busy with an
    # assistant message whose parent is the steer, before the session idles.
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    turn = uuid4()
    n.begin_turn(turn, root_message_id="msg-root")
    n.on_server_event(_delta(message_id="a1", delta="1\n2\n"))
    n.steer_sent("msg-steer")
    n.on_server_event(_assistant("a2", "msg-steer"))
    reply = n.on_server_event(_delta(message_id="a2", part_id="p2", delta="steered"))
    terminal = n.on_server_event(_status(status="idle"))
    assert [getattr(event, "turn_id", None) for event in reply] == [turn]
    assert isinstance(terminal[-1], TurnCompletedPayload)


def test_a_steer_posted_as_the_session_idles_runs_in_the_turn() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    turn = uuid4()
    n.begin_turn(turn, root_message_id="msg-root")
    n.steer_sent("msg-steer")
    # Idle before any answer: the steer starts another busy period.
    assert n.on_server_event(_status(status="idle")) == []
    assert n.turn_active
    n.on_server_event(_assistant("a2", "msg-steer"))
    reply = n.on_server_event(_delta(message_id="a2", delta="steered"))
    assert [getattr(event, "turn_id", None) for event in reply] == [turn, turn]
    terminal = n.on_server_event(_status(status="idle"))
    assert isinstance(terminal[-1], TurnCompletedPayload)
    assert not n.turn_active


def test_a_held_turn_ends_at_the_next_idle_even_unanswered() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())
    n.steer_sent("msg-steer")
    assert n.on_server_event(_status(status="idle")) == []
    assert isinstance(n.on_server_event(_status(status="idle"))[-1], TurnCompletedPayload)


def test_a_refused_steer_ends_the_turn_it_held() -> None:
    n = OpenCodeNormalizer()
    n.set_session("sess-1")
    n.begin_turn(uuid4())
    n.steer_sent("msg-steer")
    assert n.on_server_event(_status(status="idle")) == []
    assert isinstance(n.steer_rejected("msg-steer")[-1], TurnCompletedPayload)


def test_a_retrying_request_is_a_warning_and_the_turn_goes_on() -> None:
    # OpenCode 1.18.19 reports its own backoff as a session status, with no
    # other event, while it retries a failed model request.
    n = OpenCodeNormalizer()
    n.set_redaction_patterns(("SECRET",))
    n.set_session("sess-1")
    n.begin_turn(uuid4())
    n.on_server_event(_delta(delta="partial"))
    retry = {"type": "retry", "attempt": 2, "message": "Rate limited SECRET", "next": 1}
    events = n.on_server_event(
        {"type": "session.status", "properties": {"sessionID": "sess-1", "status": retry}}
    )
    assert [(type(e).__name__, getattr(e, "code", None)) for e in events] == [
        ("ProviderWarningPayload", "provider_retry")
    ]
    assert getattr(events[0], "message", None) == "OpenCode retry 2: Rate limited [REDACTED]"
    assert n.turn_active
    # The open message is not closed by the retry: the reply goes on in it.
    more = n.on_server_event(_delta(delta=" reply"))
    assert [type(e).__name__ for e in more] == ["AssistantMessageDeltaPayload"]
    assert isinstance(n.on_server_event(_status(status="idle"))[-1], TurnCompletedPayload)
