"""Prime Agent RPC event normalization."""

from uuid import uuid4

import pytest
from tth_types.events import ToolRequestedPayload, TurnFailedPayload, UsageUpdatedPayload

from tth_prime_agent.harness.normalizer import PrimeAgentNormalizer


def test_tool_stream_is_delta_normalized() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()
    started = normalizer.on_event(
        {
            "type": "tool_execution_start",
            "toolCallId": "call-1",
            "toolName": "ipython",
            "args": {"code": "print('ok')"},
        }
    )
    first = normalizer.on_event(
        {
            "type": "tool_execution_update",
            "toolCallId": "call-1",
            "partialResult": {"content": [{"type": "text", "text": "o"}]},
        }
    )
    second = normalizer.on_event(
        {
            "type": "tool_execution_end",
            "toolCallId": "call-1",
            "result": {"content": [{"type": "text", "text": "ok"}]},
            "isError": False,
        }
    )
    assert [event.type for event in started] == ["tool_requested", "tool_started"]
    assert [event.text for event in first if event.type == "tool_output_delta"] == ["o"]
    assert [event.text for event in second if event.type == "tool_output_delta"] == ["k"]
    assert second[-1].type == "tool_completed"


def test_separate_assistant_messages_get_separate_ids() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()
    first = normalizer.on_event(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "before"},
        }
    )
    normalizer.on_event({"type": "message_end", "message": {"role": "assistant"}})
    second = normalizer.on_event(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "after"},
        }
    )
    assert first[0].type == "assistant_message_started"
    assert second[0].type == "assistant_message_started"
    assert first[0].message_id != second[0].message_id


def test_assistant_message_usage_is_deduped_and_aggregated_before_terminal() -> None:
    normalizer = PrimeAgentNormalizer()
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)
    normalizer.prompt_accepted()
    first = {
        "type": "message_end",
        "message": {
            "id": "message-1",
            "role": "assistant",
            "usage": {
                "input": 10,
                "output": 2,
                "cacheRead": 4,
                "cacheWrite": 3,
                "totalTokens": 12,
            },
        },
    }
    normalizer.on_event(first)
    normalizer.on_event(first)
    normalizer.on_event(
        {
            "type": "message_end",
            "message": {
                "id": "message-2",
                "role": "assistant",
                "usage": {
                    "input": 20,
                    "output": 5,
                    "cacheRead": 6,
                    "cacheWrite": 7,
                    "totalTokens": 25,
                },
            },
        }
    )
    normalizer.on_event(
        {
            "type": "message_end",
            "message": {"id": "user-1", "role": "user", "usage": {"input": 999}},
        }
    )

    terminal = normalizer.on_event({"type": "agent_end"})
    usage = next(event for event in terminal if isinstance(event, UsageUpdatedPayload))
    # Prime Agent's input leaves its cache reads out; the canonical input has them.
    assert usage.input_tokens == 10 + 4 + 20 + 6
    assert usage.output_tokens == 7
    assert usage.cached_input_tokens == 10
    assert usage.total_tokens == 37
    assert terminal.index(usage) < len(terminal) - 1


def test_errors_and_tool_arguments_are_redacted() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.set_redaction_patterns(("SECRET",))
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)
    normalizer.prompt_accepted()

    warning = normalizer.on_event({"type": "extension_error", "error": "extension leaked SECRET"})
    requested = normalizer.on_event(
        {
            "type": "tool_execution_start",
            "toolCallId": "call-1",
            "toolName": "example",
            "args": {"SECRET-key": ["prefix-SECRET-suffix", {"token": "SECRET"}]},
        }
    )
    pending = normalizer.on_event(
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "error",
                "reason": "error",
                "error": "assistant leaked SECRET",
            },
        }
    )
    terminal = normalizer.on_event({"type": "agent_end"})

    assert warning[0].message == "extension leaked [REDACTED]"  # pyrefly: ignore[missing-attribute]
    tool = next(event for event in requested if isinstance(event, ToolRequestedPayload))
    assert tool.arguments == {
        "[REDACTED]-key": ["prefix-[REDACTED]-suffix", {"token": "[REDACTED]"}]
    }
    assert pending == []
    assert terminal[-1].type == "turn_failed"
    assert terminal[-1].message == "assistant leaked [REDACTED]"


@pytest.mark.parametrize(
    ("error", "code", "message"),
    [
        ("rate limited", "provider_rate_limited", "rate limited"),
        (
            {"errorMessage": "429 Too Many Requests", "status": 429},
            "provider_rate_limited",
            "429 Too Many Requests",
        ),
        (
            {"error": {"message": "429 Too Many Requests", "status": 429}},
            "provider_rate_limited",
            "429 Too Many Requests",
        ),
        (None, "provider_error", "prime agent turn failed"),
        ("The model is overloaded. Please try again later.", "provider_overloaded", None),
        ('529 {"type":"error","error":{"type":"overloaded_error"}}', "provider_overloaded", None),
    ],
)
def test_failed_turn_names_its_reason_and_an_overloaded_provider(
    error: object, code: str, message: str | None
) -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()

    normalizer.on_event(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "error", "reason": "error", "error": error},
        }
    )
    # A trailing message_end without stopReason must not wipe the pending failure.
    normalizer.on_event({"type": "message_end", "message": {"role": "assistant"}})
    terminal = normalizer.on_event({"type": "agent_end"})

    failed = terminal[-1]
    assert isinstance(failed, TurnFailedPayload)
    assert (failed.error_code, failed.message) == (code, message if message is not None else error)


def test_message_end_with_error_stop_reason_fails_turn() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()
    normalizer.on_event(
        {
            "type": "message_end",
            "message": {
                "id": "m1",
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": "provider_request_failed",
                "status_code": 429,
            },
        }
    )
    terminal = normalizer.on_event({"type": "agent_end"})
    failed = terminal[-1]
    assert isinstance(failed, TurnFailedPayload)
    assert (failed.error_code, failed.message) == (
        "provider_rate_limited",
        "provider_request_failed",
    )


def test_message_end_with_explicit_stop_clears_earlier_failed_terminal() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()
    normalizer.on_event(
        {
            "type": "message_end",
            "message": {
                "id": "m1",
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": "HTTP 429 Too Many Requests",
            },
        }
    )
    normalizer.on_event(
        {
            "type": "message_end",
            "message": {"id": "m2", "role": "assistant", "stopReason": "stop"},
        }
    )
    terminal = normalizer.on_event({"type": "agent_end"})
    assert terminal[-1].type == "turn_completed"


def test_message_end_error_ignores_assistant_content_prose_and_residual_frames() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    # Residual error from a previous turn before prompt_accepted must not poison this turn.
    normalizer.on_event(
        {
            "type": "message_end",
            "message": {
                "id": "m0",
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": "HTTP 429 Too Many Requests",
            },
        }
    )
    normalizer.prompt_accepted()
    normalizer.on_event(
        {
            "type": "message_end",
            "message": {
                "id": "m1",
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": "upstream connection reset",
                "content": [
                    {"type": "text", "text": "The provider was rate limited and overloaded."}
                ],
            },
        }
    )
    terminal = normalizer.on_event({"type": "agent_end"})
    failed = terminal[-1]
    assert isinstance(failed, TurnFailedPayload)
    assert (failed.error_code, failed.message) == ("provider_error", "upstream connection reset")


def test_auto_retry_keeps_turn_active_until_success() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()

    normalizer.on_event(
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "error",
                "reason": "error",
                "error": "rate limited",
            },
        }
    )
    assert normalizer.turn_active is True
    assert normalizer.on_event({"type": "auto_retry_start"}) == []
    retried = normalizer.on_event(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "recovered"},
        }
    )
    terminal = normalizer.on_event({"type": "agent_end"})

    assert [event.type for event in retried] == [
        "assistant_message_started",
        "assistant_message_delta",
    ]
    assert terminal[-1].type == "turn_completed"


def _text(delta: str) -> dict[str, object]:
    return {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": delta},
    }


def _user(text: str) -> dict[str, object]:
    return {
        "type": "message_start",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }


def _actions(**actions: object) -> dict[str, object]:
    return {
        "type": "session_action_update",
        "actions": {"steering": [], "queuedCount": 0, **actions},
    }


def test_a_queued_steer_run_belongs_to_the_steered_turn() -> None:
    # Prime Agent 0.7.1 queues a steer sent while it streams a reply without
    # tools, ends that run, and runs the steer next.
    normalizer = PrimeAgentNormalizer()
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)
    normalizer.prompt_accepted()
    normalizer.on_event({"type": "agent_start"})
    normalizer.on_event(_text("1\n2\n"))
    normalizer.steer_sent("reply steered")
    normalizer.on_event(_actions(steering=["reply steered"], queuedCount=1))
    held = normalizer.on_event({"type": "agent_end"})
    normalizer.on_event(_actions(active={"kind": "turn", "phase": "preparing"}))
    normalizer.on_event({"type": "agent_start"})
    normalizer.on_event(_user("reply steered"))
    reply = normalizer.on_event(_text("steered"))
    terminal = normalizer.on_event({"type": "agent_end"})

    assert [event.type for event in held] == ["assistant_message_completed"]
    assert normalizer.turn_active is False
    assert [(event.type, getattr(event, "turn_id", None)) for event in reply] == [
        ("assistant_message_started", turn_id),
        ("assistant_message_delta", turn_id),
    ]
    assert terminal[-1].type == "turn_completed"


def test_a_steer_delivered_within_the_run_does_not_hold_the_turn() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()
    normalizer.steer_sent("reply steered")
    # Delivered after a tool call, inside the same run.
    normalizer.on_event(_user("reply steered"))
    assert normalizer.on_event({"type": "agent_end"})[-1].type == "turn_completed"


def test_a_held_turn_ends_when_prime_agent_drops_its_steer() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()
    normalizer.steer_sent("reply steered")
    assert normalizer.on_event({"type": "agent_end"}) == []
    assert normalizer.turn_active is True
    # Nothing queued and nothing running: the steer will not run.
    assert normalizer.on_event(_actions())[-1].type == "turn_completed"
    assert normalizer.turn_active is False


def test_a_refused_steer_ends_the_turn_it_held() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()
    normalizer.steer_sent("reply steered")
    assert normalizer.on_event({"type": "agent_end"}) == []
    assert normalizer.steer_rejected("reply steered")[-1].type == "turn_completed"


def test_an_interrupt_is_not_held_for_a_pending_steer() -> None:
    normalizer = PrimeAgentNormalizer()
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()
    normalizer.steer_sent("reply steered")
    normalizer.note_interrupt_requested()
    assert normalizer.on_event({"type": "agent_end"})[-1].type == "turn_interrupted"


def test_usage_input_includes_cache_reads_only_when_input_is_reported() -> None:
    def usage_of(reported: dict[str, int]) -> UsageUpdatedPayload:
        normalizer = PrimeAgentNormalizer()
        normalizer.begin_turn(uuid4())
        normalizer.prompt_accepted()
        normalizer.on_event(
            {
                "type": "message_end",
                "message": {"id": "message-1", "role": "assistant", "usage": reported},
            }
        )
        terminal = normalizer.on_event({"type": "agent_end"})
        return next(event for event in terminal if isinstance(event, UsageUpdatedPayload))

    assert usage_of({"input": 3, "output": 1, "cacheRead": 9}).input_tokens == 12
    assert usage_of({"input": 3, "output": 1}).input_tokens == 3
    no_input = usage_of({"output": 1, "cacheRead": 9})
    assert (no_input.input_tokens, no_input.cached_input_tokens) == (None, 9)
