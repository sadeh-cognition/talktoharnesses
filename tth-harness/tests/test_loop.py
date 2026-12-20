"""Turn loop transcript-repair, interleaving, and steering tests for ``tth-harness``."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageStartedPayload,
    ReasoningCompletedPayload,
    ReasoningStartedPayload,
)
from tth_types.harness import InteractionAnswer
from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS

from tth_harness.agent.loop import run_turn
from tth_harness.agent.tools import ToolExecutor
from tth_harness.providers.base import ChatMessage
from tth_harness.providers.openai_compat import OpenAICompatProvider


def _sse(*payloads: dict[str, object]) -> bytes:
    lines = [f"data: {json.dumps(item)}\n\n" for item in payloads]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


@pytest.mark.asyncio
async def test_repair_transcript_closes_tool_sequence_with_assistant_message(
    tmp_path: Path,
) -> None:
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    sse_payload = _sse(
        {
            "model": "gpt-4.1-mini",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {
                                    "name": "read_file",
                                    "arguments": json.dumps({"path": "a.txt"}),
                                },
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
    )
    approval_started = asyncio.Event()

    async def wait_forever(_payload: object) -> InteractionAnswer:
        approval_started.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=False,
        request_interaction=wait_forever,
    )
    messages: list[ChatMessage] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=sse_payload))
    ) as client:
        task = asyncio.create_task(
            run_turn(
                client=client,
                provider=provider,
                raw_model="gpt-4.1-mini",
                mode="code",
                effort=None,
                service_tier=None,
                turn_id=uuid4(),
                prompt="first",
                messages=messages,
                working_directory=tmp_path,
                tool_executor=executor,
                mcp_bridge=None,
                steer_queue=asyncio.Queue(),
                emit=lambda _ev: None,
                on_save=lambda: None,
            )
        )
        await approval_started.wait()
        task.cancel()
        await task

    assert [m.role for m in messages] == ["system", "user", "assistant", "tool", "assistant"]
    assert messages[-1].content == "Tool execution interrupted."

    # Next turn appends user strictly after assistant (never tool -> user).
    seen_roles: list[list[str]] = []

    def next_turn_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen_roles.append([m["role"] for m in body["messages"]])
        return httpx.Response(
            200,
            content=_sse(
                {
                    "model": "gpt-4.1-mini",
                    "choices": [{"delta": {"content": "resumed"}, "finish_reason": "stop"}],
                }
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(next_turn_handler)) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="gpt-4.1-mini",
            mode="code",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="second",
            messages=messages,
            working_directory=tmp_path,
            tool_executor=executor,
            mcp_bridge=None,
            steer_queue=asyncio.Queue(),
            emit=lambda _ev: None,
            on_save=lambda: None,
        )

    assert seen_roles == [["system", "user", "assistant", "tool", "assistant", "user"]]


@pytest.mark.asyncio
async def test_interleaved_reasoning_closes_open_message_before_reasoning(
    tmp_path: Path,
) -> None:
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    sse_payload = _sse(
        {"model": "gpt-4.1-mini", "choices": [{"delta": {"content": "first part"}}]},
        {"model": "gpt-4.1-mini", "choices": [{"delta": {"reasoning_content": "second thought"}}]},
        {"model": "gpt-4.1-mini", "choices": [{"delta": {"content": "second part"}}]},
        {"model": "gpt-4.1-mini", "choices": [{"delta": {}, "finish_reason": "stop"}]},
    )
    events: list[object] = []
    messages: list[ChatMessage] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=sse_payload))
    ) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="gpt-4.1-mini",
            mode="model",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="hi",
            messages=messages,
            working_directory=tmp_path,
            tool_executor=None,
            mcp_bridge=None,
            steer_queue=asyncio.Queue(),
            emit=events.append,
            on_save=lambda: None,
        )

    lifecycle = [
        type(e).__name__
        for e in events
        if isinstance(
            e,
            (
                AssistantMessageStartedPayload,
                AssistantMessageCompletedPayload,
                ReasoningStartedPayload,
                ReasoningCompletedPayload,
            ),
        )
    ]
    assert lifecycle == [
        "AssistantMessageStartedPayload",
        "AssistantMessageCompletedPayload",
        "ReasoningStartedPayload",
        "ReasoningCompletedPayload",
        "AssistantMessageStartedPayload",
        "AssistantMessageCompletedPayload",
    ]
    assert messages[-1].role == "assistant"
    assert "first part" in messages[-1].content
    assert "second part" in messages[-1].content


@pytest.mark.asyncio
async def test_steer_after_empty_iteration_coalesces_user_messages(tmp_path: Path) -> None:
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    steer_queue: asyncio.Queue[str] = asyncio.Queue()
    seen_bodies: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(req.content))
        if len(seen_bodies) == 1:
            steer_queue.put_nowait("extra guidance")
            return httpx.Response(
                200,
                content=_sse(
                    {"model": "gpt-4.1-mini", "choices": [{"delta": {}, "finish_reason": "stop"}]}
                ),
            )
        return httpx.Response(
            200,
            content=_sse(
                {
                    "model": "gpt-4.1-mini",
                    "choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}],
                }
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="gpt-4.1-mini",
            mode="code",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="initial",
            messages=[],
            working_directory=tmp_path,
            tool_executor=None,
            mcp_bridge=None,
            steer_queue=steer_queue,
            emit=lambda _ev: None,
            on_save=lambda: None,
        )

    assert len(seen_bodies) == 2
    second_messages = seen_bodies[1]["messages"]
    assert isinstance(second_messages, list)
    assert [m["role"] for m in second_messages] == ["system", "user"]
    assert second_messages[1]["content"] == "initial\n\nextra guidance"


@pytest.mark.asyncio
async def test_clean_exit_with_empty_post_tool_iteration_closes_tool_sequence(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                content=_sse(
                    {
                        "model": "gpt-4.1-mini",
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_1",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": json.dumps({"path": "a.txt"}),
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                    }
                ),
            )
        # Model emits only reasoning and no assistant text, ending the turn cleanly.
        return httpx.Response(
            200,
            content=_sse(
                {
                    "model": "gpt-4.1-mini",
                    "choices": [
                        {
                            "delta": {"reasoning_content": "nothing else to say"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            ),
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=True,
        request_interaction=lambda _p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
    )
    messages: list[ChatMessage] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="gpt-4.1-mini",
            mode="code",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="read a.txt",
            messages=messages,
            working_directory=tmp_path,
            tool_executor=executor,
            mcp_bridge=None,
            steer_queue=asyncio.Queue(),
            emit=lambda _ev: None,
            on_save=lambda: None,
        )

    assert [m.role for m in messages] == ["system", "user", "assistant", "tool", "assistant"]
    assert messages[-1].content == "Turn completed."


@pytest.mark.asyncio
async def test_clean_exit_with_empty_post_steer_iteration_drops_unanswered_steer(
    tmp_path: Path,
) -> None:
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    steer_queue: asyncio.Queue[str] = asyncio.Queue()
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            steer_queue.put_nowait("also check tests")
            return httpx.Response(
                200,
                content=_sse(
                    {
                        "model": "gpt-4.1-mini",
                        "choices": [
                            {"delta": {"content": "first answer"}, "finish_reason": "stop"}
                        ],
                    }
                ),
            )
        return httpx.Response(
            200,
            content=_sse(
                {"model": "gpt-4.1-mini", "choices": [{"delta": {}, "finish_reason": "stop"}]}
            ),
        )

    messages: list[ChatMessage] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="gpt-4.1-mini",
            mode="code",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="initial",
            messages=messages,
            working_directory=tmp_path,
            tool_executor=None,
            mcp_bridge=None,
            steer_queue=steer_queue,
            emit=lambda _ev: None,
            on_save=lambda: None,
        )

    assert [m.role for m in messages] == ["system", "user", "assistant"]
    assert messages[-1].content == "first answer"
