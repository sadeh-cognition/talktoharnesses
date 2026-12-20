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


@pytest.mark.asyncio
async def test_openai_compat_surfaces_in_stream_sse_errors() -> None:
    from tth_types.errors import DomainError
    from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS

    from tth_harness.providers.base import ChatMessage
    from tth_harness.providers.openai_compat import OpenAICompatProvider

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
        with pytest.raises(DomainError, match="Too many requests"):
            async for _event in provider.stream_completion(
                client,
                model="gpt-4.1-mini",
                messages=[ChatMessage(role="user", content="hi")],
                tools=[],
            ):
                pass


@pytest.mark.asyncio
async def test_edit_file_requires_approval_before_reading_and_read_file_validates_lines(
    tmp_path: Path,
) -> None:
    from tth_types.enums import ToolOutcome
    from tth_types.events import InteractionRequestedPayload

    from tth_harness.agent.tools import ToolExecutor

    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET_VALUE\n", encoding="utf-8")
    approvals: list[str] = []

    async def deny(payload: InteractionRequestedPayload) -> InteractionAnswer:
        approvals.append(payload.request.tool_name)  # type: ignore[union-attr]
        return InteractionAnswer(
            interaction_id=payload.interaction_id,
            decision=ApprovalDecision.DENY,
        )

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=False,
        emit=lambda _event: None,
        request_interaction=deny,
    )
    # Even when old_text is absent, edit_file must ask for approval first instead
    # of leaking whether the text matched.
    result = await executor.execute(
        turn_id=uuid4(),
        name="edit_file",
        arguments={"path": "secret.txt", "old_text": "WRONG_GUESS", "new_text": "x"},
    )
    assert approvals == ["edit_file"]
    assert result.outcome == ToolOutcome.CANCELLED

    # Invalid start_line returns a FAILURE tool result instead of raising.
    yolo_executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=WorkspaceGrant(writable=(str(tmp_path),)),
        yolo=True,
        emit=lambda _event: None,
        request_interaction=deny,
    )
    bad_line = await yolo_executor.execute(
        turn_id=uuid4(),
        name="read_file",
        arguments={"path": "secret.txt", "start_line": "not-a-number"},
    )
    assert bad_line.outcome == ToolOutcome.FAILURE
    assert "positive integer" in bad_line.output


@pytest.mark.asyncio
async def test_turn_failure_and_tool_interrupt_preserve_valid_transcript(
    tmp_path: Path,
) -> None:
    from tth_types.events import TurnFailedPayload, TurnInterruptedPayload
    from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS

    from tth_harness.agent.loop import run_turn
    from tth_harness.agent.tools import ToolExecutor
    from tth_harness.providers.anthropic import _format_anthropic_payload
    from tth_harness.providers.base import ChatMessage
    from tth_harness.providers.openai_compat import OpenAICompatProvider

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
            command_id=None,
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
        emit=lambda _ev: None,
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
                command_id=None,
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
    from tth_types.events import (
        CommandOutputPayload,
        CommandRequestedPayload,
        ToolCompletedPayload,
        ToolRequestedPayload,
    )
    from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS

    from tth_harness.agent.loop import run_turn
    from tth_harness.agent.tools import ToolExecutor
    from tth_harness.providers.openai_compat import OpenAICompatProvider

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
        emit=events.append,
        request_interaction=lambda _p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
        redaction_patterns=(secret,),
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
            command_id=None,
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

    cmd_outputs = [e for e in events if isinstance(e, CommandOutputPayload)]
    assert cmd_outputs and all(secret not in e.text for e in cmd_outputs)
    tool_done = [e for e in events if isinstance(e, ToolCompletedPayload)]
    assert tool_done and all(secret not in (e.output_tail or "") for e in tool_done)
    msg_done = [e for e in events if isinstance(e, AssistantMessageCompletedPayload)]
    assert msg_done and secret not in msg_done[0].text
    tool_reqs = [e for e in events if isinstance(e, ToolRequestedPayload)]
    assert tool_reqs and all(secret not in json.dumps(e.arguments) for e in tool_reqs)
    cmd_reqs = [e for e in events if isinstance(e, CommandRequestedPayload)]
    assert cmd_reqs and all(secret not in " ".join(e.argv) for e in cmd_reqs)


@pytest.mark.asyncio
async def test_mcp_bridge_sends_initialized_notification_and_gates_approvals(
    tmp_path: Path,
) -> None:
    from tth_types.enums import ApprovalDecision, InteractionKind, ToolOutcome
    from tth_types.events import ToolCompletedPayload
    from tth_types.harness import HarnessMcpServer, InteractionAnswer
    from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS

    from tth_harness.agent.loop import run_turn
    from tth_harness.agent.mcp_bridge import McpBridge
    from tth_harness.agent.tools import ToolExecutor
    from tth_harness.providers.openai_compat import OpenAICompatProvider

    initialized_servers: set[str] = set()
    mcp_calls: list[dict[str, object]] = []
    llm_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        if req.url.host == "mcp.example":
            body = json.loads(req.content)
            server = req.url.path.strip("/")
            method = body.get("method")
            if method == "initialize":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"capabilities": {}}},
                    headers={"mcp-session-id": f"sess-{server}"},
                )
            if method == "notifications/initialized":
                initialized_servers.add(server)
                return httpx.Response(202)
            if method == "tools/list":
                if server not in initialized_servers:
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "error": {"code": -32600, "message": "not initialized"},
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "tools": [
                                {
                                    "name": "ping",
                                    "description": "Ping",
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                            ]
                        },
                    },
                )
            if method == "tools/call":
                mcp_calls.append(body["params"])
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"content": [{"type": "text", "text": "pong"}]},
                    },
                )
        llm_calls += 1
        if llm_calls == 1:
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
                                            "id": "call_mcp_1",
                                            "function": {
                                                "name": "mcp__srv_a__ping",
                                                "arguments": "{}",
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
                    "choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}],
                }
            ),
        )

    bridge = McpBridge(
        (
            HarnessMcpServer(name="srv_a", url="http://mcp.example/srv_a"),
            HarnessMcpServer(name="srv_b", url="http://mcp.example/srv_b"),
        )
    )
    approval_requests: list[object] = []

    async def deny_all(payload: object) -> InteractionAnswer:
        approval_requests.append(payload)
        return InteractionAnswer(
            interaction_id=payload.interaction_id,  # type: ignore[attr-defined]
            decision=ApprovalDecision.DENY,
        )

    events: list[object] = []
    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=False,
        emit=events.append,
        request_interaction=deny_all,
    )
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await bridge.initialize(client)
        assert initialized_servers == {"srv_a", "srv_b"}
        assert bridge.has_tool("mcp__srv_a__ping")
        assert bridge.has_tool("mcp__srv_b__ping")
        await run_turn(
            client=client,
            provider=provider,
            raw_model="gpt-4.1-mini",
            mode="code",
            effort=None,
            service_tier=None,
            turn_id=uuid4(),
            command_id=None,
            prompt="call mcp",
            messages=[],
            working_directory=tmp_path,
            tool_executor=executor,
            mcp_bridge=bridge,
            steer_queue=asyncio.Queue(),
            emit=events.append,
            on_save=lambda: None,
        )

    assert len(approval_requests) == 1
    req_payload = approval_requests[0]
    assert req_payload.kind == InteractionKind.APPROVAL  # type: ignore[attr-defined]
    assert req_payload.request.tool_name == "mcp__srv_a__ping"  # type: ignore[attr-defined]
    assert mcp_calls == []
    completed = [e for e in events if isinstance(e, ToolCompletedPayload)]
    assert completed and completed[0].outcome == ToolOutcome.CANCELLED


@pytest.mark.asyncio
async def test_openai_compat_deduplicates_cumulative_usage_and_replays_valid_json_after_parse_error(
    tmp_path: Path,
) -> None:
    from tth_types.events import UsageUpdatedPayload
    from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS

    from tth_harness.agent.loop import run_turn
    from tth_harness.agent.tools import ToolExecutor
    from tth_harness.providers.openai_compat import OpenAICompatProvider

    recorded_bodies: list[dict[str, object]] = []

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
        emit=events.append,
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
            command_id=None,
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
    assistant_msgs = [
        m for m in recorded_bodies[1]["messages"] if m["role"] == "assistant"  # type: ignore[index]
    ]
    replayed_args = assistant_msgs[0]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(replayed_args) == {}


@pytest.mark.asyncio
async def test_tools_edge_cases_and_session_store_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import stat

    from tth_types.enums import ToolOutcome

    from tth_harness.agent.session_store import SESSIONS_DIR_ENV, save_session
    from tth_harness.agent.tools import ToolExecutor
    from tth_harness.providers.base import ChatMessage

    target = tmp_path / "sample.txt"
    target.write_text("hello", encoding="utf-8")
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("needle-in-git\n", encoding="utf-8")
    (tmp_path / "visible.txt").write_text("needle-visible\n", encoding="utf-8")

    executor = ToolExecutor(
        working_directory=tmp_path,
        workspace_grant=None,
        yolo=True,
        emit=lambda _e: None,
        request_interaction=lambda _p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
    )

    empty_edit = await executor.execute(
        turn_id=uuid4(),
        name="edit_file",
        arguments={"path": str(target), "old_text": "", "new_text": "X", "replace_all": True},
    )
    assert empty_edit.outcome == ToolOutcome.FAILURE
    assert target.read_text(encoding="utf-8") == "hello"

    inf_shell = await executor.execute(
        turn_id=uuid4(),
        name="run_shell",
        arguments={"command": "echo ok", "timeout_seconds": float("inf")},
    )
    assert inf_shell.outcome == ToolOutcome.SUCCESS

    def _no_which(_name: str) -> None:
        return None

    monkeypatch.setattr(shutil, "which", _no_which)
    grep_res = await executor.execute(
        turn_id=uuid4(),
        name="grep",
        arguments={"pattern": "needle", "path": str(tmp_path)},
    )
    assert grep_res.outcome == ToolOutcome.SUCCESS
    assert "needle-visible" in grep_res.output
    assert "needle-in-git" not in grep_res.output

    sessions_dir = tmp_path / "sessions"
    monkeypatch.setenv(SESSIONS_DIR_ENV, str(sessions_dir))
    save_session(
        "sess-perm",
        model="openai/gpt-4.1-mini",
        mode="code",
        messages=[ChatMessage(role="user", content="hi")],
    )
    mode = stat.S_IMODE((sessions_dir / "sess-perm.json").stat().st_mode)
    assert mode == 0o600
