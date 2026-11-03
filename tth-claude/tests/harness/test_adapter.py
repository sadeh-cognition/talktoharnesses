from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from tth_types.adapter import (
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    TurnRequest,
)
from tth_types.enums import HarnessKind
from tth_types.events import (
    TurnFailedPayload,
)
from tth_types.harness import (
    HarnessConfiguration,
    HarnessMcpHeader,
    HarnessMcpServer,
)

from tests.claude_transport import FakeClaudeClient, _option_get
from tests.harness.helpers import (
    _claude_release_probe,
    _config,
    _launch,
)
from tth_claude.harness.adapter import ClaudeAdapter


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
        ([{"type": "assistant"}], "unsupported_native_event"),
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
            sdk_version="0.2.176",
            cli_version="2.1.316",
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


@pytest.mark.asyncio
async def test_can_use_tool_and_answer_interaction() -> None:
    from tth_types.adapter import HarnessInteractionRequest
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
    # Yolo's tools never reach can_use_tool: the hook sees every one of them,
    # so it can deny those of a native turn that runs in no turn.
    assert [matcher.matcher for matcher in yolo_hooks["PreToolUse"]] == [None]
    hook = yolo_hooks["PreToolUse"][0].hooks[0]
    write = {"tool_name": "Write", "tool_input": {"file_path": "/tmp/a", "content": "x"}}
    outside = await hook(write, "tool-1", None)
    assert outside["hookSpecificOutput"]["permissionDecision"] == "deny"
    adapter._normalizer.begin_turn(uuid4())  # pyright: ignore[reportPrivateUsage]
    inside = await hook(write, "tool-2", None)
    assert inside == {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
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
    from tth_types.adapter import HarnessInteractionRequest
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
    from tth_types.adapter import HarnessInteractionRequest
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
