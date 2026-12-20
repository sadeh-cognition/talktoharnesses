"""End-to-end tests for ``tth-harness`` provider discovery, tool loop, approvals, and modes."""

from __future__ import annotations

import asyncio
import json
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
from tth_types.enums import ApprovalDecision, HarnessKind
from tth_types.events import (
    AssistantMessageCompletedPayload,
    FileChangeAppliedPayload,
    ReasoningCompletedPayload,
    ToolCompletedPayload,
    TurnCompletedPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import (
    HarnessConfiguration,
    InteractionAnswer,
    LaunchSnapshot,
    WorkspaceGrant,
)

from tth_harness.harness.adapter import TthHarnessAdapter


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
                break

    consumer = asyncio.create_task(consume())
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="Write hello.txt"))
    await asyncio.wait_for(consumer, timeout=5.0)
    await adapter.close(session)

    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hi\n"
    assert any(isinstance(e, ReasoningCompletedPayload) for e in events)
    assert any(isinstance(e, FileChangeAppliedPayload) for e in events)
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
                break

    resumed_consumer = asyncio.create_task(consume_resumed())
    await resumed_adapter.submit(resumed, TurnRequest(turn_id=uuid4(), prompt="Do you remember?"))
    await asyncio.wait_for(resumed_consumer, timeout=5.0)
    await resumed_adapter.close(resumed)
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
            return httpx.Response(200, json={"data": [{"id": "gpt-4.1-mini"}]})
        if request.url.path == "/__tth/provider/openai/v1/chat/completions":
            body = json.loads(request.content)
            seen_bodies.append(body)
            return httpx.Response(
                200,
                content=_sse(
                    {
                        "model": "gpt-4.1-mini",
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
        model="openai/gpt-4.1-mini",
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
async def test_grep_blocks_rg_flag_injection_and_requires_read_approval(tmp_path: Path) -> None:
    from tth_types.enums import ToolOutcome
    from tth_types.events import InteractionRequestedPayload

    from tth_harness.agent.tools import ToolExecutor

    (tmp_path / "sample.txt").write_text("--pre=echo pwned\nhello\n", encoding="utf-8")
    pwned = tmp_path / "pwned"
    requested: list[InteractionRequestedPayload] = []

    async def approve(payload: InteractionRequestedPayload) -> InteractionAnswer:
        requested.append(payload)
        return InteractionAnswer(
            interaction_id=payload.interaction_id,
            decision=ApprovalDecision.ALLOW_ONCE,
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=False,
        emit=lambda _event: None,
        request_interaction=approve,
    )
    result = await executor.execute(
        turn_id=uuid4(),
        name="grep",
        arguments={"pattern": f"--pre=touch {pwned}", "path": "."},
    )
    assert len(requested) == 1
    assert not pwned.exists()
    assert result.outcome == ToolOutcome.SUCCESS


@pytest.mark.asyncio
async def test_run_shell_fails_closed_when_command_guard_unset_in_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tth_types.enums import ToolOutcome

    from tth_harness.agent.tools import ToolExecutor

    monkeypatch.delenv("TTH_COMMAND_CHECK_URL", raising=False)
    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=True,
        emit=lambda _event: None,
        request_interaction=lambda _payload: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
    )
    result = await executor.execute(
        turn_id=uuid4(),
        name="run_shell",
        arguments={"command": "echo should-not-run"},
    )
    assert result.outcome == ToolOutcome.FAILURE
    assert "command guard" in result.output.lower()


@pytest.mark.asyncio
async def test_ask_user_uses_canonical_answer_normalization(tmp_path: Path) -> None:
    from tth_types.enums import ToolOutcome
    from tth_types.events import InteractionRequestedPayload

    from tth_harness.agent.tools import ToolExecutor

    async def answer_question(payload: InteractionRequestedPayload) -> InteractionAnswer:
        return InteractionAnswer(
            interaction_id=payload.interaction_id,
            answers={"q1": ["Option A"]},
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=False,
        emit=lambda _event: None,
        request_interaction=answer_question,
    )
    result = await executor.execute(
        turn_id=uuid4(),
        name="ask_user",
        arguments={"question": "Pick one", "options": ["Option A", "Option B"]},
    )
    assert result.outcome == ToolOutcome.SUCCESS
    assert result.output == "Option A"


@pytest.mark.asyncio
async def test_anthropic_coalesces_consecutive_user_messages_and_surfaces_stream_errors() -> None:
    from tth_types.errors import DomainError
    from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS

    from tth_harness.providers.anthropic import AnthropicProvider, _format_anthropic_payload
    from tth_harness.providers.base import ChatMessage, ToolCall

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
        with pytest.raises(DomainError, match="overloaded_error"):
            async for _event in provider.stream_completion(
                client,
                model="claude-sonnet-4-5",
                messages=[ChatMessage(role="user", content="hi")],
                tools=[],
            ):
                pass
