"""Claude adapter unit tests with a fake SDK client."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk._internal.message_parser import parse_message
from tth_types.adapter import (
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import HarnessKind, ToolOutcome
from tth_types.events import ToolCompletedPayload, ToolStartedPayload, TurnFailedPayload
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessMcpHeader,
    HarnessMcpServer,
    LaunchSnapshot,
)

from tth_claude.harness.adapter import ClaudeAdapter
from tth_claude.harness.normalizer import ClaudeNormalizer


def _option_get(options: object, key: str) -> object | None:
    getter = getattr(options, "get", None)
    if callable(getter):
        value = getter(key)
        return value if value is not None else None
    return getattr(options, key, None)


@dataclass
class FakeClaudeClient:
    options: object
    session_id: str = ""
    prompts: list[str] = field(default_factory=list[str])
    interrupted: bool = False
    disconnected: bool = False
    responses: list[dict[str, object]] | None = None
    models: list[str | None] = field(default_factory=list[str | None])

    def __post_init__(self) -> None:
        resume = _option_get(self.options, "resume")
        session_id = _option_get(self.options, "session_id")
        if isinstance(session_id, str) and session_id:
            self.session_id = session_id
        elif isinstance(resume, str) and resume:
            self.session_id = resume
        elif not self.session_id:
            self.session_id = f"claude-{uuid4()}"

    async def connect(self, prompt: object | None = None) -> None:
        del prompt

    async def disconnect(self) -> None:
        self.disconnected = True

    async def query(self, prompt: str, session_id: str = "default") -> None:
        del session_id
        self.prompts.append(prompt)

    def receive_response(self) -> AsyncIterator[dict[str, object]]:
        async def _gen() -> AsyncIterator[dict[str, object]]:
            if self.responses is not None:
                for response in self.responses:
                    yield response
                return
            yield {
                "type": "assistant",
                "content": [{"type": "text", "text": "pong"}],
                "model": "claude",
                "session_id": self.session_id,
            }
            yield {
                "type": "result",
                "subtype": "success",
                "session_id": self.session_id,
                "is_error": False,
                "stop_reason": "end_turn",
            }

        return _gen()

    async def interrupt(self) -> None:
        self.interrupted = True

    async def set_model(self, model: str | None = None) -> None:
        self.models.append(model)


def _config() -> HarnessConfiguration:
    return HarnessConfiguration(
        kind=HarnessKind.CLAUDE,
        working_directory="/tmp",
        effort="medium",
    )


def _launch() -> LaunchSnapshot:
    return LaunchSnapshot(
        harness_version="0.1.53+cli-2.1.88",
        working_directory="/tmp",
        adapter_version="2026.8.1",
        capabilities=HarnessCapabilities(kind=HarnessKind.CLAUDE, version="0.1.53+cli-2.1.88"),
    )


@pytest.mark.asyncio
async def test_a_steer_runs_as_the_next_query_of_a_turn_without_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_probe(config: HarnessConfiguration):
        from tth_claude.harness.compatibility import match_release

        release = match_release(
            sdk_version="0.1.53",
            cli_version="2.1.88",
            cli_source="bundled",
            platform="linux",
        )
        return release.to_harness_capabilities(), release

    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", fake_probe)
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=_config(),
            launch=_launch(),
        )
    )
    assert session.native_session_id
    assert session.effort == "medium"
    assert _option_get(clients[0].options, "session_id") == session.native_session_id
    assert _option_get(clients[0].options, "effort") == "medium"
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="more")) is True

    async def _drain() -> list[object]:
        out: list[object] = []
        async for item in adapter.events(session):
            out.append(item)
            if getattr(item, "type", None) == "turn_completed":
                return out
        return out

    events = await asyncio.wait_for(_drain(), timeout=2.0)
    # No tool result carried the steer, so it ran as the turn's next query and
    # both replies belong to the one turn.
    assert clients[0].prompts == ["hi", "more"]
    types = [getattr(e, "type", None) for e in events]
    assert types.count("assistant_message_completed") == 2
    assert types.count("turn_completed") == 1
    # Once the turn ended, a steer is refused and the orchestrator queues it.
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="late")) is False
    await adapter.interrupt(session)
    assert clients[0].interrupted is True
    await adapter.close(session)
    assert clients[0].disconnected is True


@pytest.mark.asyncio
async def test_turn_model_override_switches_and_restores_the_configured_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", _claude_release_probe)
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    config = _config().model_copy(update={"model": "sonnet"})
    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(config)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=_launch(),
        )
    )

    async def turn(model: str | None) -> None:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi", model=model))
        async for item in adapter.events(session):
            if getattr(item, "type", None) == "turn_completed":
                return

    await asyncio.wait_for(turn("opus"), timeout=2.0)
    await asyncio.wait_for(turn("opus"), timeout=2.0)
    await asyncio.wait_for(turn(None), timeout=2.0)
    await asyncio.wait_for(turn(None), timeout=2.0)

    assert clients[0].models == ["opus", "sonnet"]
    await adapter.close(session)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("responses", "error_code"),
    [
        ([], "protocol_error"),
        ([{"type": "future_message"}], "unsupported_native_event"),
    ],
)
async def test_response_protocol_error_fails_turn_and_ends_stream(
    responses: list[dict[str, object]],
    error_code: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_probe(config: HarnessConfiguration):
        from tth_claude.harness.compatibility import match_release

        release = match_release(
            sdk_version="0.1.53",
            cli_version="2.1.88",
            cli_source="bundled",
            platform="linux",
        )
        return release.to_harness_capabilities(), release

    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", fake_probe)

    def factory(options: object) -> FakeClaudeClient:
        return FakeClaudeClient(options=options, responses=responses)

    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=_config(),
            launch=_launch(),
        )
    )
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))

    async def _drain() -> list[object]:
        return [item async for item in adapter.events(session)]

    events = await asyncio.wait_for(_drain(), timeout=2.0)
    failed = next(event for event in events if isinstance(event, TurnFailedPayload))
    assert failed.turn_id == turn_id
    assert failed.error_code == error_code
    await adapter.close(session)


@pytest.mark.parametrize("is_error", [False, True])
def test_sdk_user_tool_result_completes_started_tool_with_utf8_tail(is_error: bool) -> None:
    adapter = ClaudeAdapter()
    normalizer = ClaudeNormalizer()
    normalizer.set_session("session-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)
    start = adapter._coerce_message(
        AssistantMessage(
            content=[ToolUseBlock(id="tool-1", name="shell", input={})], model="claude"
        )
    )
    assert start is not None
    started = next(
        event for event in normalizer.on_message(start) if isinstance(event, ToolStartedPayload)
    )
    result = adapter._coerce_message(
        UserMessage(
            content=[
                ToolResultBlock(
                    tool_use_id="tool-1",
                    content="old-output" * 300 + "é" * 1024,
                    is_error=is_error,
                )
            ],
        )
    )
    assert result is not None
    events = normalizer.on_message(result)
    completed = next(event for event in events if isinstance(event, ToolCompletedPayload))
    assert completed.tool_id == started.tool_id
    assert completed.turn_id == turn_id
    assert completed.tool_name == "shell"
    assert completed.outcome is (ToolOutcome.FAILURE if is_error else ToolOutcome.SUCCESS)
    assert len(completed.output_tail.encode("utf-8")) <= 2048
    assert completed.output_tail == "é" * 1024


@pytest.mark.asyncio
async def test_can_use_tool_and_answer_interaction() -> None:
    from tth_types.adapter import HarnessInteractionRequest, HarnessSession
    from tth_types.enums import ApprovalDecision, ErrorCode
    from tth_types.errors import DomainError
    from tth_types.harness import InteractionAnswer

    adapter = ClaudeAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="claude-1",
    )
    adapter._session = session
    adapter._closed = False
    adapter._normalizer.set_session("claude-1")
    adapter._normalizer.begin_turn(uuid4())

    task = asyncio.create_task(
        adapter._can_use_tool(
            "Bash",
            {"command": "ls"},
            SimpleNamespace(tool_use_id="tool-9"),
        )
    )
    event = await asyncio.wait_for(adapter._event_q.get(), timeout=1.0)
    assert isinstance(event, HarnessInteractionRequest)
    interaction_id = event.payload.interaction_id
    await adapter.answer_interaction(
        session,
        InteractionAnswer(interaction_id=interaction_id, decision=ApprovalDecision.ALLOW_ONCE),
    )
    result = await asyncio.wait_for(task, timeout=1.0)
    if isinstance(result, dict):
        assert result.get("behavior") == "allow"
    else:
        assert type(result).__name__ == "PermissionResultAllow"

    with pytest.raises(DomainError) as exc:
        await adapter.answer_interaction(
            session,
            InteractionAnswer(interaction_id=uuid4(), decision=ApprovalDecision.DENY),
        )
    assert exc.value.code is ErrorCode.INVALID_STATE


@pytest.mark.asyncio
async def test_close_cancels_pending_and_disconnect_branches() -> None:
    from tth_types.adapter import HarnessSession
    from tth_types.enums import ApprovalDecision
    from tth_types.harness import InteractionAnswer

    adapter = ClaudeAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="claude-1",
    )
    adapter._session = session
    adapter._closed = False
    interaction_id = uuid4()
    future: asyncio.Future[InteractionAnswer] = asyncio.get_running_loop().create_future()
    adapter._pending_interactions[interaction_id] = future

    async def disconnect() -> None:
        return None

    adapter._client = SimpleNamespace(disconnect=disconnect)  # type: ignore[assignment]
    await adapter.close(session)
    assert future.done()
    assert future.result().decision is ApprovalDecision.CANCEL
    assert future.result().interaction_id == interaction_id
    await adapter.close(session)

    # __aexit__ close path
    adapter2 = ClaudeAdapter()
    adapter2._session = session
    adapter2._closed = False
    exited: list[object] = []

    async def aexit(*_a: object) -> None:
        exited.append(True)

    adapter2._client = SimpleNamespace(__aexit__=aexit)  # type: ignore[assignment]
    await adapter2.close(session)
    assert exited


def test_coerce_message_branches() -> None:
    from tth_types.enums import ErrorCode
    from tth_types.errors import DomainError

    adapter = ClaudeAdapter()

    assert adapter._coerce_message({"type": "assistant", "content": []}) == {
        "type": "assistant",
        "content": [],
    }

    class _Dump:
        def model_dump(self) -> dict[str, object]:
            return {"type": "result", "subtype": "success"}

    coerced = adapter._coerce_message(_Dump())
    assert coerced is not None
    assert coerced["type"] == "result"

    class TextBlock:
        text = "hi"

    class ToolUseBlock:
        id = "t1"
        name = "Bash"
        input = {"x": 1}

    class ThinkingBlock:
        thinking = "hmm"

    class ToolResultBlock:
        tool_use_id = "t1"
        content = "ok"
        is_error = False

    class AssistantMessage:
        content = [TextBlock(), ThinkingBlock(), ToolUseBlock(), ToolResultBlock()]
        model = "claude"
        session_id = "s1"
        message_id = "m1"

    coerced = adapter._coerce_message(AssistantMessage())
    assert coerced is not None
    assert coerced["type"] == "assistant"
    assert coerced["content"][0] == {"type": "text", "text": "hi"}
    assert coerced["content"][2]["type"] == "tool_use"

    class ResultMessage:
        subtype = "success"
        session_id = "s1"
        is_error = False
        duration_ms = 10
        duration_api_ms = 5
        num_turns = 1
        stop_reason = "end_turn"
        total_cost_usd = 0.1
        usage: None = None
        model_usage = {"claude": {"inputTokens": 3, "outputTokens": 1}}
        result = "done"
        errors: None = None

    result_msg = adapter._coerce_message(ResultMessage())
    assert result_msg is not None
    assert result_msg["type"] == "result"
    assert result_msg["total_cost_usd"] == 0.1
    assert result_msg["model_usage"] == {"claude": {"inputTokens": 3, "outputTokens": 1}}

    system_msg = adapter._coerce_message(SystemMessage(subtype="init", data={"a": 1}))
    assert system_msg is not None
    assert system_msg["subtype"] == "init"

    class RateLimitEvent:
        pass

    assert adapter._coerce_message(RateLimitEvent()) is None

    class Unknown:
        pass

    with pytest.raises(DomainError) as exc:
        adapter._coerce_message(Unknown())
    assert exc.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT


@pytest.mark.parametrize("subtype", ["task_started", "task_progress", "task_notification"])
def test_sdk_task_messages_preserve_active_turn(subtype: str) -> None:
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
    message = parse_message(raw)
    adapter = ClaudeAdapter()
    normalizer = ClaudeNormalizer()
    normalizer.set_session("session-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)

    coerced = adapter._coerce_message(message)
    assert coerced is not None
    assert coerced == {"type": "system", "subtype": subtype, "data": raw}
    assert normalizer.on_message(coerced) == []
    events = normalizer.on_message(
        {"type": "result", "subtype": "success", "session_id": "session-1"}
    )
    assert any(event.type == "turn_completed" and event.turn_id == turn_id for event in events)


async def _claude_release_probe(config: HarnessConfiguration):
    del config
    from tth_claude.harness.compatibility import match_release

    release = match_release(
        sdk_version="0.1.53",
        cli_version="2.1.88",
        cli_source="bundled",
        platform="linux",
    )
    return release.to_harness_capabilities(), release


@pytest.mark.asyncio
async def test_yolo_keeps_structured_question_callback_on_create_and_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        _claude_release_probe,
    )
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    yolo = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp", yolo=True)
    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(yolo)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=yolo,
            launch=_launch(),
        )
    )
    assert _option_get(clients[0].options, "permission_mode") == "bypassPermissions"
    assert _option_get(clients[0].options, "can_use_tool") is not None
    yolo_hooks = _option_get(clients[0].options, "hooks")
    assert isinstance(yolo_hooks, dict)
    assert [matcher.matcher for matcher in yolo_hooks["PreToolUse"]] == ["Bash"]
    await adapter.close(session)

    resume_adapter = ClaudeAdapter(client_factory=factory)
    await resume_adapter.probe(yolo)
    resumed = await resume_adapter.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=yolo,
            native_session_id="claude-resume",
            launch=_launch(),
        )
    )
    assert _option_get(clients[1].options, "permission_mode") == "bypassPermissions"
    assert _option_get(clients[1].options, "can_use_tool") is not None
    await resume_adapter.close(resumed)


@pytest.mark.asyncio
async def test_yolo_routes_ask_user_question_and_auto_allows_other_tools() -> None:
    from tth_types.adapter import HarnessInteractionRequest, HarnessSession
    from tth_types.enums import InteractionKind
    from tth_types.harness import InteractionAnswer

    adapter = ClaudeAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="claude-1",
    )
    adapter._session = session
    adapter._normalizer.set_session("claude-1")
    adapter._normalizer.begin_turn(uuid4())

    allowed = await adapter._can_use_tool_yolo(
        "Bash",
        {"command": "ls"},
        SimpleNamespace(tool_use_id="tool-1"),
    )
    allowed_input = (
        cast(dict[str, object], allowed).get("updatedInput")
        if isinstance(allowed, dict)
        else getattr(allowed, "updated_input", None)
    )
    assert allowed_input == {"command": "ls"}

    tool_input = {
        "questions": [
            {
                "question": "Pick a color",
                "header": "Color",
                "options": [{"label": "Blue", "description": "Use blue"}],
                "multiSelect": False,
            }
        ]
    }
    task = asyncio.create_task(
        adapter._can_use_tool_yolo(
            "AskUserQuestion",
            tool_input,
            SimpleNamespace(tool_use_id="tool-2"),
        )
    )
    event = await asyncio.wait_for(adapter._event_q.get(), timeout=1.0)
    assert isinstance(event, HarnessInteractionRequest)
    assert event.payload.kind is InteractionKind.STRUCTURED_QUESTION
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=event.payload.interaction_id,
            answers={"question-1": ["Blue"]},
        ),
    )
    result = await asyncio.wait_for(task, timeout=1.0)
    updated_input = (
        cast(dict[str, object], result).get("updatedInput")
        if isinstance(result, dict)
        else getattr(result, "updated_input", None)
    )
    assert updated_input == {
        **tool_input,
        "answers": {"Pick a color": "Blue"},
    }


@pytest.mark.asyncio
async def test_default_publishes_ask_user_question_as_a_structured_question() -> None:
    """Without yolo, AskUserQuestion still carries its answers, not an approval."""
    from tth_types.adapter import HarnessInteractionRequest, HarnessSession
    from tth_types.enums import InteractionKind
    from tth_types.harness import InteractionAnswer

    adapter = ClaudeAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="claude-1",
    )
    adapter._session = session
    adapter._normalizer.set_session("claude-1")
    adapter._normalizer.begin_turn(uuid4())
    tool_input = {
        "questions": [
            {
                "question": "Pick a color",
                "header": "Color",
                "options": [
                    {"label": "Red", "description": "Use red"},
                    {"label": "Blue", "description": "Use blue"},
                ],
                "multiSelect": False,
            }
        ]
    }

    task = asyncio.create_task(
        adapter._can_use_tool(
            "AskUserQuestion",
            tool_input,
            SimpleNamespace(tool_use_id="tool-1"),
        )
    )
    event = await asyncio.wait_for(adapter._event_q.get(), timeout=1.0)
    assert isinstance(event, HarnessInteractionRequest)
    assert event.payload.kind is InteractionKind.STRUCTURED_QUESTION
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=event.payload.interaction_id,
            answers={"question-1": ["Red"]},
        ),
    )
    result = await asyncio.wait_for(task, timeout=1.0)
    updated_input = (
        cast(dict[str, object], result).get("updatedInput")
        if isinstance(result, dict)
        else getattr(result, "updated_input", None)
    )
    assert updated_input == {**tool_input, "answers": {"Pick a color": "Red"}}


@pytest.mark.asyncio
async def test_default_keeps_broker_permission_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        _claude_release_probe,
    )
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=_config(),
            launch=_launch(),
        )
    )
    assert _option_get(clients[0].options, "permission_mode") == "default"
    assert _option_get(clients[0].options, "can_use_tool") is not None
    await adapter.close(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("yolo", [False, True])
async def test_start_passes_configured_mcp_servers_to_sdk_options(
    monkeypatch: pytest.MonkeyPatch, yolo: bool
) -> None:
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        _claude_release_probe,
    )
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    config = HarnessConfiguration(
        kind=HarnessKind.CLAUDE,
        working_directory="/tmp",
        yolo=yolo,
        mcp_servers=(
            HarnessMcpServer(
                name="memory",
                url="http://host.docker.internal:8001/mcp/projects/7/memory",
                headers=(HarnessMcpHeader(name="Authorization", value="Bearer tok"),),
            ),
        ),
    )
    adapter = ClaudeAdapter(client_factory=factory)
    capabilities = await adapter.probe(config)
    assert capabilities.supports_mcp_servers is True
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=_launch(),
        )
    )
    assert _option_get(clients[0].options, "mcp_servers") == {
        "memory": {
            "type": "http",
            "url": "http://host.docker.internal:8001/mcp/projects/7/memory",
            "headers": {"Authorization": "Bearer tok"},
        }
    }
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_steer_reaches_the_model_through_the_next_tool_result() -> None:
    adapter = ClaudeAdapter()
    adapter._steers.append("change of plan")
    output = await adapter._post_tool_use({"tool_name": "Bash"}, "tool-1", None)
    assert output == {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": "The user sent this message while you were working: "
            "change of plan",
        }
    }
    # Delivered once: the next tool result carries nothing.
    assert await adapter._post_tool_use({"tool_name": "Bash"}, "tool-2", None) == {}
