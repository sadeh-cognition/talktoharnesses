"""End-to-end tests for ``tth-harness`` adapter lifecycle, turn loop, and modes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from tth_types.adapter import (
    HarnessInteractionRequest,
    ResumeSessionRequest,
    StartSessionRequest,
    TurnRequest,
)
from tth_types.enums import ApprovalDecision, ErrorCode, HarnessKind, ToolOutcome
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    ConversationTitleUpdatedPayload,
    CostUpdatedPayload,
    InteractionRequestedPayload,
    InteractionResolvedPayload,
    PlanCreatedPayload,
    PlanUpdatedPayload,
    ProviderWarningPayload,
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
    TurnOutcomeUnknownPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
    LaunchSnapshot,
    StructuredQuestionPayload,
    WorkspaceGrant,
)
from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS
from tth_types.public_messages import public_message

from tth_harness.agent.loop import run_turn
from tth_harness.agent.tools import ToolExecutor
from tth_harness.harness.adapter import TthHarnessAdapter
from tth_harness.providers.anthropic import _format_anthropic_payload
from tth_harness.providers.base import ChatMessage
from tth_harness.providers.openai_compat import OpenAICompatProvider

# Mirrors ``dispatch_harness_event`` in the proxy: adapters must emit only
# these payload types (session and turn-start lifecycle events are proxy-owned).
_DISPATCHABLE_ADAPTER_EVENTS = (
    ConversationTitleUpdatedPayload,
    UsageUpdatedPayload,
    CostUpdatedPayload,
    InteractionRequestedPayload,
    HarnessInteractionRequest,
    TurnCompletedPayload,
    TurnInterruptedPayload,
    TurnFailedPayload,
    TurnOutcomeUnknownPayload,
    AssistantMessageStartedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageCompletedPayload,
    ReasoningStartedPayload,
    ReasoningDeltaPayload,
    ReasoningCompletedPayload,
    PlanCreatedPayload,
    PlanUpdatedPayload,
    ProviderWarningPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    ToolOutputDeltaPayload,
    ToolCompletedPayload,
    ToolFailedPayload,
    InteractionResolvedPayload,
)


def _sse(*chunks: dict[str, object]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


@pytest.mark.asyncio
async def test_probe_discovers_llama_cpp_router_and_cloud_models(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/__tth/provider/_providers":
            return httpx.Response(
                200,
                json={
                    "providers": [
                        {"id": "llama_cpp", "label": "llama.cpp", "kind": "local"},
                        {"id": "openai", "label": "OpenAI", "kind": "cloud"},
                    ]
                },
            )
        if path == "/__tth/provider/llama_cpp/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "qwen3-32b-q4", "status": {"value": "loaded"}},
                        {"id": "deepseek-r1-14b", "status": {"value": "unloaded"}},
                    ]
                },
            )
        if path == "/__tth/provider/openai/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "gpt-4.1-mini"},
                        {"id": "text-embedding-3-small"},
                    ]
                },
            )
        return httpx.Response(404)

    adapter = TthHarnessAdapter(
        gateway_base="http://tth-gateway.invalid:8080/__tth/provider",
        transport=httpx.MockTransport(handler),
    )
    caps = await adapter.probe(
        HarnessConfiguration(kind=HarnessKind.HARNESS, working_directory=str(tmp_path))
    )
    assert [p.id for p in caps.providers] == ["llama_cpp", "openai"]
    by_id = {m.id: m for m in caps.models}
    assert "llama_cpp/qwen3-32b-q4" in by_id
    assert by_id["llama_cpp/qwen3-32b-q4"].label == "qwen3-32b-q4 (loaded)"
    assert "llama_cpp/deepseek-r1-14b" in by_id
    assert by_id["llama_cpp/deepseek-r1-14b"].label == "deepseek-r1-14b"
    assert "openai/gpt-4.1-mini" in by_id
    assert "openai/text-embedding-3-small" not in by_id
    assert [m.id for m in caps.modes] == ["code", "model"]
    assert caps.command_guard == "pre_execution"


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def _answer_unavailable(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(503)


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [_refuse_connection, _answer_unavailable])
async def test_a_probe_names_a_relay_that_does_not_answer(
    tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    adapter = TthHarnessAdapter(transport=httpx.MockTransport(handler))
    with pytest.raises(DomainError) as exc:
        await adapter.probe(
            HarnessConfiguration(kind=HarnessKind.HARNESS, working_directory=str(tmp_path))
        )
    assert public_message(exc.value.code, details=exc.value.details).startswith(
        "the TalkToHarnesses provider relay did not list the model providers of tth-harness; "
    )


@pytest.mark.asyncio
async def test_a_probe_names_a_mode_it_does_not_offer(tmp_path: Path) -> None:
    with pytest.raises(DomainError) as exc:
        await TthHarnessAdapter().probe(
            HarnessConfiguration(
                kind=HarnessKind.HARNESS, working_directory=str(tmp_path), mode="plan"
            )
        )
    assert public_message(exc.value.code, details=exc.value.details) == (
        'tth-harness does not offer the mode "plan"; choose one of: code, model'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (None, "tth-harness has no model to run; "),
        ("gpt-5", "tth-harness needs a model named <provider>/<model>; "),
        ("acme/gpt-5", 'tth-harness does not offer the provider "acme"; choose one'),
    ],
)
async def test_a_turn_without_a_usable_model_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str | None, expected: str
) -> None:
    monkeypatch.setenv("TTH_HARNESS_SESSIONS_DIR", str(tmp_path / "sessions"))
    adapter = TthHarnessAdapter(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={"providers": []}))
    )
    config = HarnessConfiguration(
        kind=HarnessKind.HARNESS, working_directory=str(tmp_path), model=model, mode="model"
    )
    caps = await adapter.probe(config)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=LaunchSnapshot(
                harness_version=caps.version,
                working_directory=str(tmp_path),
                adapter_version="test",
                capabilities=caps,
            ),
        )
    )
    with pytest.raises(DomainError) as exc:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hello"))
    assert public_message(exc.value.code, details=exc.value.details).startswith(expected)
    await adapter.close(session)


@pytest.mark.asyncio
async def test_code_mode_tool_call_approval_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TTH_HARNESS_SESSIONS_DIR", str(tmp_path / "sessions"))
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        if request.url.path == "/__tth/provider/_providers":
            return httpx.Response(
                200,
                json={"providers": [{"id": "llama_cpp", "label": "llama.cpp", "kind": "local"}]},
            )
        if request.url.path == "/__tth/provider/llama_cpp/models":
            return httpx.Response(
                200, json={"data": [{"id": "qwen3-32b", "status": {"value": "loaded"}}]}
            )
        if request.url.path == "/__tth/provider/llama_cpp/v1/chat/completions":
            call_count += 1
            body = json.loads(request.content)
            if call_count == 1:
                assert body["model"] == "qwen3-32b"
                assert body["tools"]
                return httpx.Response(
                    200,
                    content=_sse(
                        {
                            "model": "qwen3-32b",
                            "choices": [
                                {
                                    "delta": {
                                        "reasoning_content": "Creating hello.txt",
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call_1",
                                                "function": {
                                                    "name": "write_file",
                                                    "arguments": json.dumps(
                                                        {"path": "hello.txt", "content": "hi\n"}
                                                    ),
                                                },
                                            }
                                        ],
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                        },
                        {
                            "usage": {
                                "prompt_tokens": 50,
                                "completion_tokens": 20,
                                "total_tokens": 70,
                            }
                        },
                    ),
                )
            if call_count == 2:
                return httpx.Response(
                    200,
                    content=_sse(
                        {
                            "model": "qwen3-32b",
                            "choices": [
                                {
                                    "delta": {"content": "Created hello.txt."},
                                    "finish_reason": "stop",
                                }
                            ],
                        },
                        {
                            "usage": {
                                "prompt_tokens": 80,
                                "completion_tokens": 10,
                                "total_tokens": 90,
                            }
                        },
                    ),
                )
            # Resumed turn sees previous assistant message in history.
            assert any(
                m["role"] == "assistant" and "Created hello.txt." in m["content"]
                for m in body["messages"]
            )
            return httpx.Response(
                200,
                content=_sse(
                    {
                        "model": "qwen3-32b",
                        "choices": [
                            {"delta": {"content": "Still remember it!"}, "finish_reason": "stop"}
                        ],
                    }
                ),
            )
        return httpx.Response(404)

    workspace = tmp_path / "repo"
    workspace.mkdir()
    adapter = TthHarnessAdapter(
        gateway_base="http://tth-gateway.invalid:8080/__tth/provider",
        transport=httpx.MockTransport(handler),
    )
    config = HarnessConfiguration(
        kind=HarnessKind.HARNESS,
        model="llama_cpp/qwen3-32b",
        mode="code",
        working_directory=str(workspace),
    )
    caps = await adapter.probe(config)
    launch = LaunchSnapshot(
        harness_version=caps.version,
        working_directory=str(workspace),
        model=config.model,
        mode=config.mode,
        adapter_version="2026.8.5",
        capabilities=caps,
    )
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=launch,
            workspace_grant=WorkspaceGrant(writable=(str(workspace),)),
        )
    )

    events: list[object] = []

    async def consume() -> None:
        async for item in adapter.events(session):
            events.append(item)
            if isinstance(item, HarnessInteractionRequest):
                await adapter.answer_interaction(
                    session,
                    InteractionAnswer(
                        interaction_id=item.payload.interaction_id,
                        decision=ApprovalDecision.ALLOW_ONCE,
                    ),
                )
            elif isinstance(item, TurnCompletedPayload):
                await adapter.close(session)

    consumer = asyncio.create_task(consume())
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="Write hello.txt"))
    await asyncio.wait_for(consumer, timeout=5.0)

    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hi\n"
    assert all(isinstance(e, _DISPATCHABLE_ADAPTER_EVENTS) for e in events), [
        type(e).__name__ for e in events if not isinstance(e, _DISPATCHABLE_ADAPTER_EVENTS)
    ]
    assert any(isinstance(e, ReasoningCompletedPayload) for e in events)
    assert any(isinstance(e, ToolCompletedPayload) for e in events)
    assert any(
        isinstance(e, AssistantMessageCompletedPayload) and e.text == "Created hello.txt."
        for e in events
    )
    usage_events = [e for e in events if isinstance(e, UsageUpdatedPayload)]
    assert usage_events[-1].input_tokens == 130
    assert usage_events[-1].output_tokens == 30

    # Resume session in a new adapter instance and verify transcript persisted.
    resumed_adapter = TthHarnessAdapter(
        gateway_base="http://tth-gateway.invalid:8080/__tth/provider",
        transport=httpx.MockTransport(handler),
    )
    assert session.native_session_id is not None
    resumed = await resumed_adapter.resume(
        ResumeSessionRequest(
            conversation_id=session.conversation_id,
            binding_id=uuid4(),
            configuration=config,
            native_session_id=session.native_session_id,
            launch=launch,
            session_model=session.session_model,
            workspace_grant=WorkspaceGrant(writable=(str(workspace),)),
        )
    )
    resumed_events: list[object] = []

    async def consume_resumed() -> None:
        async for item in resumed_adapter.events(resumed):
            resumed_events.append(item)
            if isinstance(item, TurnCompletedPayload):
                await resumed_adapter.close(resumed)

    resumed_consumer = asyncio.create_task(consume_resumed())
    await resumed_adapter.submit(resumed, TurnRequest(turn_id=uuid4(), prompt="Do you remember?"))
    await asyncio.wait_for(resumed_consumer, timeout=5.0)
    assert all(isinstance(e, _DISPATCHABLE_ADAPTER_EVENTS) for e in resumed_events), [
        type(e).__name__ for e in resumed_events if not isinstance(e, _DISPATCHABLE_ADAPTER_EVENTS)
    ]
    assert any(
        isinstance(e, AssistantMessageCompletedPayload) and e.text == "Still remember it!"
        for e in resumed_events
    )


@pytest.mark.asyncio
async def test_model_mode_sends_no_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TTH_HARNESS_SESSIONS_DIR", str(tmp_path / "sessions"))
    seen_bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/__tth/provider/_providers":
            return httpx.Response(
                200,
                json={"providers": [{"id": "openai", "label": "OpenAI", "kind": "cloud"}]},
            )
        if request.url.path == "/__tth/provider/openai/v1/models":
            return httpx.Response(200, json={"data": [{"id": "o4-mini"}]})
        if request.url.path == "/__tth/provider/openai/v1/chat/completions":
            body = json.loads(request.content)
            seen_bodies.append(body)
            return httpx.Response(
                200,
                content=_sse(
                    {
                        "model": "o4-mini",
                        "choices": [
                            {"delta": {"content": '{"answer": 42}'}, "finish_reason": "stop"}
                        ],
                    }
                ),
            )
        return httpx.Response(404)

    adapter = TthHarnessAdapter(
        gateway_base="http://tth-gateway.invalid:8080/__tth/provider",
        transport=httpx.MockTransport(handler),
    )
    config = HarnessConfiguration(
        kind=HarnessKind.HARNESS,
        model="openai/o4-mini",
        mode="model",
        effort="low",
        service_tier="flex",
        working_directory=str(tmp_path),
    )
    caps = await adapter.probe(config)
    launch = LaunchSnapshot(
        harness_version=caps.version,
        working_directory=str(tmp_path),
        model=config.model,
        mode=config.mode,
        effort=config.effort,
        adapter_version="2026.8.5",
        capabilities=caps,
    )
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=launch,
        )
    )
    reply_text = ""

    async def consume() -> None:
        nonlocal reply_text
        async for item in adapter.events(session):
            assert isinstance(item, _DISPATCHABLE_ADAPTER_EVENTS)
            if isinstance(item, AssistantMessageCompletedPayload):
                reply_text = item.text
            elif isinstance(item, TurnCompletedPayload):
                break

    consumer = asyncio.create_task(consume())
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="Return JSON"))
    await asyncio.wait_for(consumer, timeout=5.0)
    await adapter.close(session)

    assert reply_text == '{"answer": 42}'
    assert len(seen_bodies) == 1
    assert "tools" not in seen_bodies[0]
    assert seen_bodies[0]["reasoning_effort"] == "low"
    assert seen_bodies[0]["service_tier"] == "flex"


@pytest.mark.asyncio
async def test_turn_failure_and_tool_interrupt_preserve_valid_transcript(
    tmp_path: Path,
) -> None:
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )

    # 1. Provider HTTP 500 rolls back the unanswered user prompt.
    messages: list[ChatMessage] = [
        ChatMessage(role="user", content="prev"),
        ChatMessage(role="assistant", content="prev reply"),
    ]
    events: list[object] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(500, text="boom"))
    ) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="gpt-4.1-mini",
            mode="model",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="doomed prompt",
            messages=messages,
            working_directory=tmp_path,
            tool_executor=None,
            mcp_bridge=None,
            steer_queue=asyncio.Queue(),
            emit=events.append,
            on_save=lambda: None,
        )
    assert any(isinstance(ev, TurnFailedPayload) for ev in events)
    assert all(isinstance(ev, _DISPATCHABLE_ADAPTER_EVENTS) for ev in events)
    assert [m.role for m in messages] == ["user", "assistant"]

    # 2. Interrupt during the first of two tool calls still records tool results
    # for both call IDs so subsequent OpenAI/Anthropic turns remain valid.
    two_tools_sse = _sse(
        {
            "model": "gpt-4.1-mini",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_a",
                                "function": {
                                    "name": "read_file",
                                    "arguments": json.dumps({"path": "a.txt"}),
                                },
                            },
                            {
                                "index": 1,
                                "id": "call_b",
                                "function": {
                                    "name": "read_file",
                                    "arguments": json.dumps({"path": "b.txt"}),
                                },
                            },
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
    )

    started_interaction = asyncio.Event()

    async def block_until_cancelled(_payload: object) -> InteractionAnswer:
        started_interaction.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=False,
        request_interaction=block_until_cancelled,  # type: ignore[arg-type]
    )
    code_messages: list[ChatMessage] = []
    code_events: list[object] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=two_tools_sse))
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
                prompt="read both",
                messages=code_messages,
                working_directory=tmp_path,
                tool_executor=executor,
                mcp_bridge=None,
                steer_queue=asyncio.Queue(),
                emit=code_events.append,
                on_save=lambda: None,
            )
        )
        await asyncio.wait_for(started_interaction.wait(), timeout=2.0)
        task.cancel()
        await task

    assert any(isinstance(ev, TurnInterruptedPayload) for ev in code_events)
    assert all(isinstance(ev, _DISPATCHABLE_ADAPTER_EVENTS) for ev in code_events)
    tool_result_ids = [m.tool_call_id for m in code_messages if m.role == "tool"]
    assert tool_result_ids == ["call_a", "call_b"]
    # Anthropic payload formatting skips empty assistant messages safely too.
    anth_payload = _format_anthropic_payload(
        model="claude-sonnet-4-5",
        messages=[*code_messages, ChatMessage(role="assistant", content="")],
        tools=[],
    )
    assert all(
        not (m["role"] == "assistant" and m["content"] == "") for m in anth_payload["messages"]
    )


@pytest.mark.asyncio
async def test_redaction_patterns_scrub_streamed_text_and_shell_output(tmp_path: Path) -> None:
    secret = "tok-super-secret-999"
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
                                            "id": "call_sh",
                                            "function": {
                                                "name": "run_shell",
                                                "arguments": json.dumps(
                                                    {"command": f"printf '%s' {secret}"}
                                                ),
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
        return httpx.Response(
            200,
            content=_sse(
                {
                    "model": "gpt-4.1-mini",
                    "choices": [{"delta": {"content": f"found {secret}"}, "finish_reason": "stop"}],
                }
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
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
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
            prompt="run",
            messages=[],
            working_directory=tmp_path,
            tool_executor=executor,
            mcp_bridge=None,
            steer_queue=asyncio.Queue(),
            emit=events.append,
            on_save=lambda: None,
            redaction_patterns=(secret,),
        )

    assert all(isinstance(e, _DISPATCHABLE_ADAPTER_EVENTS) for e in events)
    tool_done = [e for e in events if isinstance(e, ToolCompletedPayload)]
    assert tool_done and all(secret not in (e.output_tail or "") for e in tool_done)
    msg_done = [e for e in events if isinstance(e, AssistantMessageCompletedPayload)]
    assert msg_done and secret not in msg_done[0].text
    tool_reqs = [e for e in events if isinstance(e, ToolRequestedPayload)]
    assert tool_reqs and all(secret not in json.dumps(e.arguments) for e in tool_reqs)


@pytest.mark.asyncio
async def test_stale_steer_is_drained_and_does_not_leak_to_next_turn(tmp_path: Path) -> None:
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    steer_queue: asyncio.Queue[str] = asyncio.Queue()
    steer_queue.put_nowait("stale steer from failed turn")

    # Turn 1 fails before draining steer_queue; finally block must drain it.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(500, text="boom"))
    ) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="gpt-4.1-mini",
            mode="code",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="first",
            messages=[],
            working_directory=tmp_path,
            tool_executor=None,
            mcp_bridge=None,
            steer_queue=steer_queue,
            emit=lambda _ev: None,
            on_save=lambda: None,
        )
    assert steer_queue.empty()

    # Turn 2 runs cleanly without receiving the stale steer.
    seen_bodies: list[dict[str, object]] = []

    def ok_handler(req: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(req.content))
        return httpx.Response(
            200,
            content=_sse(
                {
                    "model": "gpt-4.1-mini",
                    "choices": [{"delta": {"content": "clean"}, "finish_reason": "stop"}],
                }
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        await run_turn(
            client=client,
            provider=provider,
            raw_model="gpt-4.1-mini",
            mode="code",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            prompt="second",
            messages=[],
            working_directory=tmp_path,
            tool_executor=None,
            mcp_bridge=None,
            steer_queue=steer_queue,
            emit=lambda _ev: None,
            on_save=lambda: None,
        )
    assert len(seen_bodies) == 1
    assert "stale steer" not in json.dumps(seen_bodies[0])


@pytest.mark.asyncio
async def test_mid_stream_error_completes_open_message_and_reasoning_before_turn_failed(
    tmp_path: Path,
) -> None:
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    secret = "sk-midstream-secret-999"
    sse_payload = _sse(
        {"model": "gpt-4.1-mini", "choices": [{"delta": {"reasoning_content": "thinking..."}}]},
        {"model": "gpt-4.1-mini", "choices": [{"delta": {"content": f"partial {secret} end"}}]},
        {"error": {"type": "server_error", "message": "upstream dropped"}},
    )
    events: list[object] = []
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
            messages=[],
            working_directory=tmp_path,
            tool_executor=None,
            mcp_bridge=None,
            steer_queue=asyncio.Queue(),
            emit=events.append,
            on_save=lambda: None,
            redaction_patterns=(secret,),
        )

    assert all(isinstance(e, _DISPATCHABLE_ADAPTER_EVENTS) for e in events)
    reasoning_done_idx = next(
        i for i, e in enumerate(events) if isinstance(e, ReasoningCompletedPayload)
    )
    msg_done_idx = next(
        i for i, e in enumerate(events) if isinstance(e, AssistantMessageCompletedPayload)
    )
    failed_idx = next(i for i, e in enumerate(events) if isinstance(e, TurnFailedPayload))
    assert reasoning_done_idx < msg_done_idx < failed_idx
    msg_done = events[msg_done_idx]
    assert isinstance(msg_done, AssistantMessageCompletedPayload)
    assert "partial" in msg_done.text
    assert "end" in msg_done.text
    assert secret not in msg_done.text


@pytest.mark.asyncio
async def test_interrupted_tool_emits_cancelled_completion_before_turn_interrupted(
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
                                "id": "call_wait",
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
    events: list[object] = []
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
                prompt="read a.txt",
                messages=[],
                working_directory=tmp_path,
                tool_executor=executor,
                mcp_bridge=None,
                steer_queue=asyncio.Queue(),
                emit=events.append,
                on_save=lambda: None,
            )
        )
        await approval_started.wait()
        task.cancel()
        await task

    assert all(isinstance(e, _DISPATCHABLE_ADAPTER_EVENTS) for e in events)
    tool_done_idx = next(i for i, e in enumerate(events) if isinstance(e, ToolCompletedPayload))
    interrupted_idx = next(i for i, e in enumerate(events) if isinstance(e, TurnInterruptedPayload))
    assert tool_done_idx < interrupted_idx
    tool_done = events[tool_done_idx]
    assert isinstance(tool_done, ToolCompletedPayload)
    assert tool_done.outcome == ToolOutcome.CANCELLED


@pytest.mark.asyncio
async def test_answer_interaction_validates_before_resolving_and_keeps_waiter_pending(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    call_count = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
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
                                            "id": "call_q",
                                            "function": {
                                                "name": "ask_user",
                                                "arguments": json.dumps(
                                                    {
                                                        "question": "Pick one",
                                                        "options": ["Option A", "Option B"],
                                                        "allow_other": False,
                                                    }
                                                ),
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
        if call_count == 2:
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
                                            "id": "call_r",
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
        return httpx.Response(
            200,
            content=_sse(
                {
                    "model": "gpt-4.1-mini",
                    "choices": [{"delta": {"content": "all good"}, "finish_reason": "stop"}],
                }
            ),
        )

    adapter = TthHarnessAdapter(transport=httpx.MockTransport(handler))
    config = HarnessConfiguration(
        kind=HarnessKind.HARNESS,
        working_directory=str(tmp_path),
        model="openai/gpt-4.1-mini",
        mode="code",
        yolo=False,
    )
    launch = LaunchSnapshot(
        resolved_executable=None,
        harness_version="0.1.0",
        working_directory=str(tmp_path),
        workspace_roots=(str(tmp_path),),
        model="openai/gpt-4.1-mini",
        mode="code",
        adapter_version="2026.8.5",
        capabilities=HarnessCapabilities(kind=HarnessKind.HARNESS, version="0.1.0"),
    )
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=launch,
        )
    )
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="ask then read"))

    events: list[object] = []
    async for item in adapter.events(session):
        events.append(item)
        if isinstance(item, HarnessInteractionRequest):
            iid = item.payload.interaction_id
            if isinstance(item.payload.request, StructuredQuestionPayload):
                # Invalid answers are rejected synchronously and keep the waiter pending.
                with pytest.raises(DomainError) as bad_opt:
                    await adapter.answer_interaction(
                        session,
                        InteractionAnswer(interaction_id=iid, answers={"q1": ["Not An Option"]}),
                    )
                assert bad_opt.value.code is ErrorCode.INVALID_STATE
                await adapter.answer_interaction(
                    session,
                    InteractionAnswer(interaction_id=iid, answers={"q1": ["Option B"]}),
                )
            else:
                with pytest.raises(DomainError) as missing_dec:
                    await adapter.answer_interaction(
                        session,
                        InteractionAnswer(interaction_id=iid, decision=None),
                    )
                assert missing_dec.value.code is ErrorCode.INVALID_STATE
                await adapter.answer_interaction(
                    session,
                    InteractionAnswer(interaction_id=iid, decision=ApprovalDecision.ALLOW_ONCE),
                )
        elif isinstance(item, (TurnCompletedPayload, TurnFailedPayload)):
            break

    await adapter.close(session)
    assert any(isinstance(ev, TurnCompletedPayload) for ev in events)
    assert not any(isinstance(ev, TurnFailedPayload) for ev in events)
