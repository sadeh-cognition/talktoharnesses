"""Grok normalizer mapping tests."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from tth_types.adapter import HarnessInteractionRequest
from tth_types.enums import ApprovalDecision, ErrorCode
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    CostUpdatedPayload,
    InteractionRequestedPayload,
    ToolRequestedPayload,
    TurnCompletedPayload,
    TurnInterruptedPayload,
    TurnOutcomeUnknownPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import ApprovalRequestPayload

from tth_grok.acp.pending import PendingAcpApproval
from tth_grok.acp.schemas.base import is_allowlisted_session_update
from tth_grok.harness.adapter import GrokAdapter
from tth_grok.harness.compatibility import match_release
from tth_grok.harness.normalizer import GrokNormalizer


def test_xai_turn_completed_maps_usage_and_cost() -> None:
    normalizer = GrokNormalizer()
    normalizer.set_session("sess-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)

    events = normalizer.on_xai_session_notification(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "turn_completed",
                "usage": {
                    "inputTokens": 72_738,
                    "outputTokens": 1_294,
                    "totalTokens": 74_032,
                    "cachedReadTokens": 33_408,
                    "costUsdTicks": 327_917_760,
                },
            },
        }
    )

    assert len(events) == 2
    usage = events[0]
    assert isinstance(usage, UsageUpdatedPayload)
    assert usage.turn_id == turn_id
    assert usage.input_tokens == 72_738
    assert usage.output_tokens == 1_294
    assert usage.total_tokens == 74_032
    assert usage.cached_input_tokens == 33_408
    cost = events[1]
    assert isinstance(cost, CostUpdatedPayload)
    assert cost.cost == "0.032791776"
    assert cost.currency == "USD"


def test_response_completed_usage_accumulates_to_the_turn_total() -> None:
    """Grok's live per-response usage adds up to what its turn reports.

    The responses count fresh input apart from cache reads while the turn
    counts input cache-inclusive, so the running figures must be on the
    turn's scale for them to climb rather than jump at the end. A response
    frame reports no total, so the running payloads omit that category rather
    than deriving one; the turn's terminal frame supplies it.
    """
    normalizer = GrokNormalizer()
    normalizer.set_session("sess-1")
    turn = uuid4()
    normalizer.begin_turn(turn)

    def response(input_tokens: int, output_tokens: int, cache_read: int):
        return normalizer.on_xai_session_notification(
            {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "response_completed",
                    "usage": {
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "cache_read_input_tokens": cache_read,
                        "cache_creation_input_tokens": 0,
                        "reasoning_tokens": 0,
                    },
                },
            }
        )

    first = response(10_340, 128, 6_016)
    assert first == [
        UsageUpdatedPayload(
            turn_id=turn,
            input_tokens=16_356,
            output_tokens=128,
            total_tokens=None,
            cached_input_tokens=6_016,
        )
    ]

    for values in ((6_000, 34, 10_496), (158, 34, 16_384), (76, 24, 16_512)):
        running = response(*values)

    # The observed turn's own terminal figures, reached by adding up the
    # responses it made.
    assert running == [
        UsageUpdatedPayload(
            turn_id=turn,
            input_tokens=65_982,
            output_tokens=220,
            total_tokens=None,
            cached_input_tokens=49_408,
        )
    ]

    terminal = normalizer.on_xai_session_notification(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "turn_completed",
                "usage": {
                    "inputTokens": 65_982,
                    "outputTokens": 220,
                    "totalTokens": 66_202,
                    "cachedReadTokens": 49_408,
                },
            },
        }
    )
    assert (
        UsageUpdatedPayload(
            turn_id=turn,
            input_tokens=65_982,
            output_tokens=220,
            total_tokens=66_202,
            cached_input_tokens=49_408,
        )
        in terminal
    )

    # A response frame trailing the terminal one cannot restart the total and
    # report a smaller one than the turn already settled on. Neither can a
    # protocol-level usage update: both paths report through one accumulator.
    assert response(76, 24, 16_512) == []
    assert (
        normalizer.on_session_update(
            {
                "sessionId": "sess-1",
                "update": {"sessionUpdate": "usage_update", "inputTokens": 5, "outputTokens": 1},
            }
        )
        == []
    )

    # A successor turn starts its own total rather than continuing this one.
    successor = uuid4()
    normalizer.begin_turn(successor)
    assert response(100, 5, 20) == [
        UsageUpdatedPayload(
            turn_id=successor,
            input_tokens=120,
            output_tokens=5,
            total_tokens=None,
            cached_input_tokens=20,
        )
    ]


def test_response_completed_outside_a_turn_is_ignored() -> None:
    """The xAI envelope multiplexes kinds and arrives unbound to a turn.

    Nothing this normalizer does with a session notification may raise, so a
    response frame that arrives before a turn opens is dropped.
    """
    normalizer = GrokNormalizer()
    normalizer.set_session("sess-1")

    assert (
        normalizer.on_xai_session_notification(
            {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "response_completed",
                    "usage": {"input_tokens": 10, "output_tokens": 3},
                },
            }
        )
        == []
    )
    assert (
        normalizer.on_xai_session_notification(
            {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "turn_completed",
                    "usage": {"inputTokens": 10, "outputTokens": 3},
                },
            }
        )
        == []
    )


def test_xai_session_notification_ignores_non_terminal_updates() -> None:
    normalizer = GrokNormalizer()
    normalizer.set_session("sess-1")

    assert (
        normalizer.on_xai_session_notification(
            {
                "sessionId": "sess-1",
                "update": {"sessionUpdate": "model_changed", "model_id": "grok"},
            }
        )
        == []
    )


def test_message_stream_and_terminal() -> None:
    n = GrokNormalizer()
    n.set_session("sess-1")
    turn = uuid4()
    n.begin_turn(turn)
    events = n.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "hi"},
            },
        }
    )
    assert any(isinstance(e, AssistantMessageStartedPayload) for e in events)
    assert any(isinstance(e, AssistantMessageDeltaPayload) for e in events)
    terminal = n.on_prompt_terminal("end_turn")
    assert any(isinstance(e, TurnCompletedPayload) for e in terminal)


def test_cancelled_stop_reason() -> None:
    n = GrokNormalizer()
    n.set_session("s")
    n.begin_turn(uuid4())
    terminal = n.on_prompt_terminal("cancelled")
    assert any(isinstance(e, TurnInterruptedPayload) for e in terminal)


def test_mismatched_session_is_protocol_error() -> None:
    n = GrokNormalizer()
    n.set_session("a")
    n.begin_turn(uuid4())
    with pytest.raises(DomainError) as exc:
        n.on_session_update(
            {
                "sessionId": "b",
                "update": {"sessionUpdate": "agent_message_chunk", "content": "x"},
            }
        )
    assert exc.value.code is ErrorCode.PROTOCOL_ERROR


def test_resync_mode_emits_no_events() -> None:
    n = GrokNormalizer()
    n.set_session("s", resync=True)
    events = n.on_session_update(
        {
            "sessionId": "s",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "messageId": "m1",
                "content": "old",
            },
        }
    )
    assert events == []


def test_current_mode_update_is_allowlisted_and_informational() -> None:
    params = {
        "sessionId": "s",
        "update": {
            "sessionUpdate": "current_mode_update",
            "currentModeId": "plan",
        },
    }
    assert is_allowlisted_session_update(params)

    normalizer = GrokNormalizer()
    normalizer.set_session("s")
    assert normalizer.on_session_update(params) == []


def test_config_option_update_after_a_model_switch_is_informational() -> None:
    # Captured from grok 1.0.50 right after session/set_model.
    params = {
        "sessionId": "s",
        "update": {
            "sessionUpdate": "config_option_update",
            "configOptions": [
                {
                    "id": "model",
                    "name": "Model",
                    "category": "model",
                    "type": "select",
                    "currentValue": "grok-4.5",
                    "options": [
                        {"value": "grok-4.7", "name": "Grok 4.7"},
                        {"value": "grok-4.5", "name": "Grok 4.5"},
                    ],
                }
            ],
        },
    }
    assert is_allowlisted_session_update(params)

    normalizer = GrokNormalizer()
    normalizer.set_session("s")
    normalizer.begin_turn(uuid4())
    assert normalizer.on_session_update(params) == []


def test_tool_arguments_are_redacted_before_emission() -> None:
    n = GrokNormalizer()
    n.set_redaction_patterns(("SECRET",))
    n.set_session("s")
    n.begin_turn(uuid4())
    events = n.on_session_update(
        {
            "sessionId": "s",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tool-1",
                "rawInput": {"token": "prefix-SECRET-suffix"},
            },
        }
    )
    requested = next(event for event in events if isinstance(event, ToolRequestedPayload))
    assert requested.arguments == {"token": "prefix-[REDACTED]-suffix"}


def test_permission_decision_selects_an_advertised_option_id() -> None:
    n = GrokNormalizer()
    options = [{"optionId": "native-yes", "kind": "allow_once"}]

    assert n.map_approval_decision(ApprovalDecision.ALLOW_ONCE, options) == {
        "outcome": {"outcome": "selected", "optionId": "native-yes"}
    }
    # The session grant is held by the adapter, so the native answer is once.
    assert n.map_approval_decision(ApprovalDecision.ALLOW_SESSION, options) == {
        "outcome": {"outcome": "selected", "optionId": "native-yes"}
    }
    assert n.map_approval_decision(ApprovalDecision.DENY, options) == {
        "outcome": {"outcome": "cancelled"}
    }


def test_permission_advertises_cancel_even_without_selected_option() -> None:
    n = GrokNormalizer()
    n.set_session("s")
    n.begin_turn(uuid4())

    event = n.on_permission_request({}, interaction_id=uuid4())[0]

    assert isinstance(event, InteractionRequestedPayload)
    assert isinstance(event.request, ApprovalRequestPayload)
    assert event.request.available_decisions == (ApprovalDecision.CANCEL,)


@pytest.mark.asyncio
async def test_adapter_wraps_permission_correlation_in_private_envelope() -> None:
    adapter = GrokAdapter()
    adapter._normalizer.set_session("s")
    adapter._normalizer.begin_turn(uuid4())
    request = SimpleNamespace(
        id="rpc-7",
        params={
            "sessionId": "s",
            "toolCall": {"toolCallId": "tool-3"},
            "options": [],
        },
    )

    await adapter._on_permission_request(request)
    event = adapter._event_q.get_nowait()

    assert isinstance(event, HarnessInteractionRequest)
    assert event.provider_correlation == {
        "json_rpc_request_id": "rpc-7",
        "tool_call_id": "tool-3",
        "native_session_id": "s",
    }


def test_tool_output_delta_sequences_increment() -> None:
    from tth_types.events import ToolOutputDeltaPayload

    n = GrokNormalizer()
    n.set_session("s")
    n.begin_turn(uuid4())
    first = n.on_session_update(
        {
            "sessionId": "s",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "t1",
                "content": "hello",
            },
        }
    )
    second = n.on_session_update(
        {
            "sessionId": "s",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "t1",
                "content": " world",
            },
        }
    )
    deltas = [e for e in (*first, *second) if isinstance(e, ToolOutputDeltaPayload)]
    assert [d.sequence for d in deltas] == [1, 2]


def test_delivered_protocol_fault_is_outcome_unknown() -> None:
    n = GrokNormalizer()
    n.set_session("s")
    n.begin_turn(uuid4())

    events = n.on_prompt_outcome_unknown("malformed notification")

    assert isinstance(events[-1], TurnOutcomeUnknownPayload)


def test_initialize_requires_pinned_identity_and_resume_capability() -> None:
    adapter = GrokAdapter()
    adapter._release = match_release("grok 1.0.0 (3cd0d0cbce) [stable]", platform="linux")
    with pytest.raises(DomainError) as exc:
        adapter._validate_initialize_identity({})
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE

    adapter._validate_initialize_identity(
        {
            "agentInfo": {"name": "grok", "version": "1.0.0"},
            "agentCapabilities": {"loadSession": True},
        }
    )
    adapter._validate_initialize_identity(
        {
            "_meta": {"agentVersion": "1.0.0"},
            "agentCapabilities": {"loadSession": True},
        }
    )


@pytest.mark.asyncio
async def test_grok_close_interrupt_and_watch_prompt_branches() -> None:
    import asyncio

    from tth_types.adapter import HarnessSession
    from tth_types.events import TurnFailedPayload
    from tth_types.harness import InteractionAnswer

    from tth_grok.acp.jsonrpc import JsonRpcRemoteError

    adapter = GrokAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=adapter.kind,
        native_session_id="s",
    )
    adapter._session = session
    adapter._closed = False
    adapter._normalizer.set_session("s")
    adapter._normalizer.begin_turn(uuid4())

    responded: list[object] = []
    notified: list[object] = []

    async def respond(rpc_id: object, result: object) -> None:
        responded.append((rpc_id, result))

    async def notify(method: str, params: object) -> None:
        notified.append((method, params))

    async def close() -> None:
        return None

    adapter._connection = SimpleNamespace(  # type: ignore[assignment]
        respond=respond, notify=notify, close=close
    )
    pending_id = uuid4()
    adapter._pending_interactions[pending_id] = PendingAcpApproval(
        rpc_id="rpc-1",
        options=({"optionId": "allow-once", "kind": "allow_once"},),
    )
    await adapter.interrupt(session)
    assert responded and notified

    adapter._closed = False
    adapter._normalizer.begin_turn(uuid4())
    remote = asyncio.get_running_loop().create_future()
    remote.set_exception(JsonRpcRemoteError(code=-1, message="remote"))
    await adapter._watch_prompt(remote)
    assert isinstance(adapter._event_q.get_nowait(), TurnFailedPayload)

    adapter._normalizer.begin_turn(uuid4())
    generic = asyncio.get_running_loop().create_future()
    generic.set_exception(RuntimeError("x"))
    await adapter._watch_prompt(generic)
    assert isinstance(adapter._event_q.get_nowait(), TurnFailedPayload)

    adapter._normalizer.begin_turn(uuid4())
    ok = asyncio.get_running_loop().create_future()
    ok.set_result({"stopReason": "end_turn"})
    await adapter._watch_prompt(ok)

    with pytest.raises(DomainError):
        await adapter.answer_interaction(
            session,
            InteractionAnswer(interaction_id=uuid4(), decision=ApprovalDecision.DENY),
        )
    await adapter.close(session)
    await adapter.close(session)
