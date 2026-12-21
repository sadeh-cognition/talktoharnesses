"""Provider wire-protocol, SSE error, usage, and tool-call assembly tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from tth_types.events import TurnFailedPayload, UsageUpdatedPayload
from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS
from tth_types.turn_failures import (
    AUTHENTICATION_FAILED,
    PROVIDER_ERROR,
    PROVIDER_OVERLOADED,
    PROVIDER_RATE_LIMITED,
)

from tth_harness.agent.loop import run_turn
from tth_harness.agent.tools import ToolExecutor
from tth_harness.providers.anthropic import AnthropicProvider, _format_anthropic_payload
from tth_harness.providers.base import (
    ChatMessage,
    CompletionFinished,
    ProviderError,
    ToolCall,
    UsageDelta,
)
from tth_harness.providers.openai_compat import OpenAICompatProvider


def _sse(*chunks: dict[str, object]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


@pytest.mark.asyncio
async def test_anthropic_coalesces_consecutive_user_messages_and_surfaces_stream_errors() -> None:
    payload = _format_anthropic_payload(
        model="claude-sonnet-4-5",
        messages=[
            ChatMessage(role="user", content="first"),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=(ToolCall(id="toolu_1", name="read_file", arguments={"path": "a.py"}),),
            ),
            ChatMessage(role="tool", content="file contents", tool_call_id="toolu_1"),
            ChatMessage(role="user", content="steered instruction"),
        ],
        tools=[],
    )
    roles = [m["role"] for m in payload["messages"]]
    assert roles == ["user", "assistant", "user"]
    assert payload["messages"][-1]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "file contents"},
        {"type": "text", "text": "steered instruction"},
    ]

    error_sse = (
        b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error",'
        b'"message":"Overloaded"}}\n\n'
    )
    provider = AnthropicProvider(
        HARNESS_PROVIDER_DEFINITIONS["anthropic"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=error_sse))
    ) as client:
        with pytest.raises(ProviderError, match="overloaded_error") as exc_info:
            async for _event in provider.stream_completion(
                client,
                model="claude-sonnet-4-5",
                messages=[ChatMessage(role="user", content="hi")],
                tools=[],
            ):
                pass
        assert exc_info.value.code == PROVIDER_OVERLOADED


@pytest.mark.asyncio
async def test_anthropic_omits_derived_total_tokens_and_skips_unnamed_tool_blocks() -> None:
    sse = (
        b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-5",'
        b'"usage":{"input_tokens":40,"cache_read_input_tokens":10,"output_tokens":0}}}\n\n'
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"tool_use","id":"toolu_empty","name":""}}\n\n'
        b'data: {"type":"content_block_start","index":1,'
        b'"content_block":{"type":"tool_use","id":"toolu_ok","name":"read_file"}}\n\n'
        b'data: {"type":"content_block_delta","index":1,'
        b'"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":\\"a.py\\"}"}}\n\n'
        b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},'
        b'"usage":{"output_tokens":15}}\n\n'
    )
    provider = AnthropicProvider(
        HARNESS_PROVIDER_DEFINITIONS["anthropic"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    events = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=sse))
    ) as client:
        async for ev in provider.stream_completion(
            client,
            model="claude-sonnet-4-5",
            messages=[ChatMessage(role="user", content="hi")],
            tools=[],
        ):
            events.append(ev)

    usages = [e for e in events if isinstance(e, UsageDelta)]
    assert len(usages) == 1
    assert usages[0].input_tokens == 50
    assert usages[0].cached_input_tokens == 10
    assert usages[0].output_tokens == 15
    assert usages[0].total_tokens is None

    finished = next(e for e in events if isinstance(e, CompletionFinished))
    assert [tc.name for tc in finished.tool_calls] == ["read_file"]


@pytest.mark.asyncio
async def test_openai_compat_surfaces_in_stream_sse_errors() -> None:
    error_sse = (
        b'data: {"error":{"type":"rate_limit_error","message":"Too many requests"}}\n\n'
        b"data: [DONE]\n\n"
    )
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=error_sse))
    ) as client:
        with pytest.raises(ProviderError, match="Too many requests") as exc_info:
            async for _event in provider.stream_completion(
                client,
                model="gpt-4.1-mini",
                messages=[ChatMessage(role="user", content="hi")],
                tools=[],
            ):
                pass
        assert exc_info.value.code == PROVIDER_RATE_LIMITED


@pytest.mark.asyncio
async def test_openai_compat_handles_parallel_tool_calls_without_or_with_repeated_index() -> None:
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["gemini"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )

    # Case 1: index omitted on both tool calls (Gemini OpenAI-compat pattern).
    omitted_index_sse = _sse(
        {
            "model": "gemini-2.5-flash",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "function": {"name": "read_file", "arguments": '{"path":"a.py"}'},
                            },
                            {
                                "id": "call_2",
                                "function": {"name": "glob", "arguments": '{"pattern":"*.py"}'},
                            },
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=omitted_index_sse))
    ) as client:
        events = [
            ev
            async for ev in provider.stream_completion(
                client,
                model="gemini-2.5-flash",
                messages=[ChatMessage(role="user", content="inspect")],
                tools=[],
            )
        ]
    finished = next(e for e in events if isinstance(e, CompletionFinished))
    assert [(tc.id, tc.name, tc.arguments, tc.parse_error) for tc in finished.tool_calls] == [
        ("call_1", "read_file", {"path": "a.py"}, None),
        ("call_2", "glob", {"pattern": "*.py"}, None),
    ]

    # Case 2: both tool calls report index=0 with distinct IDs and chunked args.
    repeated_index_sse = _sse(
        {
            "model": "gemini-2.5-flash",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_x",
                                "function": {"name": "read_file", "arguments": '{"path":"x.py"}'},
                            }
                        ]
                    }
                }
            ],
        },
        {
            "model": "gemini-2.5-flash",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_y",
                                "function": {"name": "glob", "arguments": '{"pattern":'},
                            }
                        ]
                    }
                }
            ],
        },
        {
            "model": "gemini-2.5-flash",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": '"*.md"}'},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        },
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=repeated_index_sse))
    ) as client:
        events2 = [
            ev
            async for ev in provider.stream_completion(
                client,
                model="gemini-2.5-flash",
                messages=[ChatMessage(role="user", content="inspect")],
                tools=[],
            )
        ]
    finished2 = next(e for e in events2 if isinstance(e, CompletionFinished))
    assert [(tc.id, tc.name, tc.arguments, tc.parse_error) for tc in finished2.tool_calls] == [
        ("call_x", "read_file", {"path": "x.py"}, None),
        ("call_y", "glob", {"pattern": "*.md"}, None),
    ]


@pytest.mark.asyncio
async def test_openai_compat_deduplicates_cumulative_usage_and_replays_valid_json_after_parse_error(
    tmp_path: Path,
) -> None:
    recorded_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        recorded_bodies.append(json.loads(req.content))
        if len(recorded_bodies) == 1:
            return httpx.Response(
                200,
                content=_sse(
                    {
                        "model": "gemini-2.5-flash",
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_bad",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": '{"path": ',
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 5,
                            "total_tokens": 105,
                        },
                    },
                    {
                        "model": "gemini-2.5-flash",
                        "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 12,
                            "total_tokens": 112,
                        },
                    },
                ),
            )
        return httpx.Response(
            200,
            content=_sse(
                {
                    "model": "gemini-2.5-flash",
                    "choices": [{"delta": {"content": "ok"}, "finish_reason": None}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 2, "total_tokens": 122},
                },
                {
                    "model": "gemini-2.5-flash",
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 4, "total_tokens": 124},
                },
            ),
        )

    events: list[object] = []
    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=True,
        request_interaction=lambda _p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
    )
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["gemini"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="gemini-2.5-flash",
            mode="code",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="check",
            messages=[],
            working_directory=tmp_path,
            tool_executor=executor,
            mcp_bridge=None,
            steer_queue=asyncio.Queue(),
            emit=events.append,
            on_save=lambda: None,
        )

    # Usage should sum once per completion (100+120 input, 12+4 output), not per chunk.
    usages = [e for e in events if isinstance(e, UsageUpdatedPayload)]
    assert len(usages) == 2
    assert usages[-1].input_tokens == 220
    assert usages[-1].output_tokens == 16
    assert usages[-1].total_tokens == 236
    # Second request replays valid JSON in tool_calls[].function.arguments.
    assistant_msgs = [m for m in recorded_bodies[1]["messages"] if m["role"] == "assistant"]
    replayed_args = assistant_msgs[0]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(replayed_args) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_id", "status_code", "body", "expected_code"),
    [
        (
            "openai",
            429,
            b'{"error":"provider_request_failed","status":429}',
            PROVIDER_RATE_LIMITED,
        ),
        (
            "openai",
            401,
            b'{"error":"provider_request_failed","status":401}',
            AUTHENTICATION_FAILED,
        ),
        (
            "anthropic",
            529,
            b'{"error":"provider_request_failed","status":529}',
            PROVIDER_OVERLOADED,
        ),
        (
            "anthropic",
            500,
            b'{"error":"provider_request_failed","status":500}',
            PROVIDER_ERROR,
        ),
        (
            "anthropic",
            200,
            (
                b'event: error\ndata: {"type":"error","error":'
                b'{"type":"overloaded_error","message":"Overloaded"}}\n\n'
            ),
            PROVIDER_OVERLOADED,
        ),
    ],
)
async def test_run_turn_classifies_provider_failures_with_canonical_codes(
    tmp_path: Path,
    provider_id: str,
    status_code: int,
    body: bytes,
    expected_code: str,
) -> None:
    spec = HARNESS_PROVIDER_DEFINITIONS[provider_id]
    provider = (
        AnthropicProvider(spec, "http://tth-gateway.invalid:8080/__tth/provider")
        if spec.protocol == "anthropic"
        else OpenAICompatProvider(spec, "http://tth-gateway.invalid:8080/__tth/provider")
    )
    events: list[object] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(status_code, content=body))
    ) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="test-model",
            mode="model",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="hello",
            messages=[],
            working_directory=tmp_path,
            tool_executor=None,
            mcp_bridge=None,
            steer_queue=asyncio.Queue(),
            emit=events.append,
            on_save=lambda: None,
        )
    failed = [ev for ev in events if isinstance(ev, TurnFailedPayload)]
    assert len(failed) == 1
    assert failed[0].error_code == expected_code


@pytest.mark.asyncio
async def test_anthropic_usage_follows_input_with_cache_reads_and_preserves_zero_cache_reads(
    tmp_path: Path,
) -> None:
    from tth_types.events import UsageUpdatedPayload

    from tth_harness.agent.tools import ToolExecutor

    provider = AnthropicProvider(
        HARNESS_PROVIDER_DEFINITIONS["anthropic"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )

    # 1. cache_creation_input_tokens is not added to input_tokens, and omitted
    #    input_tokens stays None instead of being fabricated from cache reads.
    sse_with_creation = (
        b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-5",'
        b'"usage":{"input_tokens":40,"cache_read_input_tokens":10,'
        b'"cache_creation_input_tokens":99,"output_tokens":0}}}\n\n'
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        b'"usage":{"output_tokens":5}}\n\n'
    )
    sse_omitted_input = (
        b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-5",'
        b'"usage":{"cache_read_input_tokens":10,"output_tokens":0}}}\n\n'
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        b'"usage":{"output_tokens":7}}\n\n'
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=sse_with_creation))
    ) as client:
        events_1 = [
            ev
            async for ev in provider.stream_completion(
                client,
                model="claude-sonnet-4-5",
                messages=[ChatMessage(role="user", content="hi")],
                tools=[],
            )
        ]
    usage_1 = next(ev for ev in events_1 if isinstance(ev, UsageDelta))
    assert usage_1.input_tokens == 50
    assert usage_1.cached_input_tokens == 10
    assert usage_1.output_tokens == 5

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=sse_omitted_input))
    ) as client:
        events_2 = [
            ev
            async for ev in provider.stream_completion(
                client,
                model="claude-sonnet-4-5",
                messages=[ChatMessage(role="user", content="hi")],
                tools=[],
            )
        ]
    usage_2 = next(ev for ev in events_2 if isinstance(ev, UsageDelta))
    assert usage_2.input_tokens is None
    assert usage_2.cached_input_tokens == 10
    assert usage_2.output_tokens == 7

    # 2. Multi-step turn where step 1 has cache_read_input_tokens=0 and step 2 has 100:
    #    TurnUsage must retain cached_input_tokens=100 across the whole turn.
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    step_calls = 0

    def multi_step_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal step_calls
        step_calls += 1
        if step_calls == 1:
            return httpx.Response(
                200,
                content=(
                    b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-5",'
                    b'"usage":{"input_tokens":20,"cache_read_input_tokens":0,"output_tokens":0}}}\n\n'
                    b'data: {"type":"content_block_start","index":0,'
                    b'"content_block":{"type":"tool_use","id":"toolu_1","name":"read_file"}}\n\n'
                    b'data: {"type":"content_block_delta","index":0,'
                    b'"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":\\"a.txt\\"}"}}\n\n'
                    b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},'
                    b'"usage":{"output_tokens":10}}\n\n'
                ),
            )
        return httpx.Response(
            200,
            content=(
                b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-5",'
                b'"usage":{"input_tokens":30,"cache_read_input_tokens":100,"output_tokens":0}}}\n\n'
                b'data: {"type":"content_block_delta","index":0,'
                b'"delta":{"type":"text_delta","text":"done"}}\n\n'
                b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
                b'"usage":{"output_tokens":12}}\n\n'
            ),
        )

    turn_events: list[object] = []
    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=True,
        request_interaction=lambda _p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(multi_step_handler)) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="claude-sonnet-4-5",
            mode="code",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="read a.txt",
            messages=[],
            working_directory=tmp_path,
            tool_executor=executor,
            mcp_bridge=None,
            steer_queue=asyncio.Queue(),
            emit=turn_events.append,
            on_save=lambda: None,
        )
    usage_events = [ev for ev in turn_events if isinstance(ev, UsageUpdatedPayload)]
    assert usage_events[-1].input_tokens == 150
    assert usage_events[-1].cached_input_tokens == 100
    assert usage_events[-1].output_tokens == 22


@pytest.mark.asyncio
async def test_openai_only_advertises_and_sends_reasoning_effort_for_reasoning_models() -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/v1/models"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "gpt-4.1-mini"},
                        {"id": "gpt-4o"},
                        {"id": "o1-mini"},
                        {"id": "o1-preview"},
                        {"id": "gpt-5-chat-latest"},
                        {"id": "gpt-5.2-chat-latest"},
                        {"id": "gpt-5-search-api"},
                        {"id": "o1"},
                        {"id": "o3-mini"},
                        {"id": "o4-mini"},
                        {"id": "gpt-5"},
                        {"id": "gpt-5.2-codex"},
                    ]
                },
            )
        seen_bodies.append(json.loads(req.content))
        return httpx.Response(
            200,
            content=_sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}),
        )

    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        discovered = {m.id: m for m in await provider.discover_models(client)}
        for non_reasoning_id in (
            "openai/gpt-4.1-mini",
            "openai/gpt-4o",
            "openai/o1-mini",
            "openai/o1-preview",
            "openai/gpt-5-chat-latest",
            "openai/gpt-5.2-chat-latest",
            "openai/gpt-5-search-api",
        ):
            assert discovered[non_reasoning_id].efforts == ()

        for o_series_id in ("openai/o1", "openai/o3-mini", "openai/o4-mini"):
            assert [e.id for e in (discovered[o_series_id].efforts or ())] == [
                "low",
                "medium",
                "high",
            ]
        assert [e.id for e in (discovered["openai/gpt-5"].efforts or ())] == [
            "minimal",
            "low",
            "medium",
            "high",
        ]
        assert [e.id for e in (discovered["openai/gpt-5.2-codex"].efforts or ())] == [
            "none",
            "low",
            "medium",
            "high",
            "xhigh",
        ]
        assert all("max" not in {e.id for e in (m.efforts or ())} for m in discovered.values())

        for model_id, effort in (
            ("gpt-4.1-mini", "medium"),
            ("gpt-5-chat-latest", "medium"),
            ("o4-mini", "max"),
            ("o4-mini", "xhigh"),
            ("o4-mini", "medium"),
            ("gpt-5.2-codex", "xhigh"),
        ):
            async for _ in provider.stream_completion(
                client,
                model=model_id,
                messages=[ChatMessage(role="user", content="hi")],
                tools=[],
                effort=effort,
            ):
                pass

    assert "reasoning_effort" not in seen_bodies[0]
    assert "reasoning_effort" not in seen_bodies[1]
    assert "reasoning_effort" not in seen_bodies[2]
    assert "reasoning_effort" not in seen_bodies[3]
    assert seen_bodies[4]["reasoning_effort"] == "medium"
    assert seen_bodies[5]["reasoning_effort"] == "xhigh"
