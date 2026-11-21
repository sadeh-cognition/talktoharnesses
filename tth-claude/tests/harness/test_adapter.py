from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from claude_agent_sdk import PermissionResultAllow
from tth_types.adapter import (
    HarnessSession,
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
    WorkspaceGrant,
)

from tests.claude_transport import FakeClaudeClient, fake_client_adapter, option_get
from tests.harness.helpers import begin_turn, harness_config
from tests.releases import compatible_probe, launch_snapshot
from tth_claude.harness.adapter import ClaudeAdapter


@pytest.mark.asyncio
async def test_turn_model_override_switches_and_restores_the_configured_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", compatible_probe)
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    config = harness_config().model_copy(update={"model": "sonnet"})
    adapter = fake_client_adapter(factory)
    await adapter.probe(config)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=launch_snapshot(),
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
    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", compatible_probe)

    def factory(options: object) -> FakeClaudeClient:
        return FakeClaudeClient(options=options, responses=responses)

    adapter = fake_client_adapter(factory)
    await adapter.probe(harness_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=harness_config(),
            launch=launch_snapshot(),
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


def _turn_adapter() -> tuple[ClaudeAdapter, HarnessSession]:
    adapter = ClaudeAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="claude-1",
    )
    adapter._session = session
    adapter._normalizer.set_session("claude-1")
    begin_turn(adapter)
    return adapter, session


@pytest.mark.asyncio
async def test_answer_to_an_unknown_interaction_is_invalid_state() -> None:
    from tth_types.enums import ApprovalDecision, ErrorCode
    from tth_types.errors import DomainError
    from tth_types.harness import InteractionAnswer

    adapter, session = _turn_adapter()
    unknown = uuid4()
    with pytest.raises(DomainError) as exc:
        await adapter.answer_interaction(
            session,
            InteractionAnswer(interaction_id=unknown, decision=ApprovalDecision.DENY),
        )
    assert exc.value.code is ErrorCode.INVALID_STATE
    assert exc.value.details == {"interaction_id": str(unknown)}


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
    exited: list[object] = []

    async def aexit(*_a: object) -> None:
        exited.append(True)

    adapter2._client = SimpleNamespace(__aexit__=aexit)  # type: ignore[assignment]
    await adapter2.close(session)
    assert exited


@pytest.mark.asyncio
async def test_yolo_keeps_structured_question_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        compatible_probe,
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
            launch=launch_snapshot(),
        )
    )
    assert option_get(clients[0].options, "permission_mode") == "bypassPermissions"
    assert option_get(clients[0].options, "can_use_tool") is not None
    yolo_hooks = option_get(clients[0].options, "hooks")
    assert isinstance(yolo_hooks, dict)
    # Yolo's tools never reach can_use_tool: the hook sees every one of them,
    # so it can deny those of a native turn that runs in no turn.
    assert [matcher.matcher for matcher in yolo_hooks["PreToolUse"]] == [None]
    hook = yolo_hooks["PreToolUse"][0].hooks[0]
    write = {"tool_name": "Write", "tool_input": {"file_path": "/tmp/a", "content": "x"}}
    outside = await hook(write, "tool-1", None)
    assert outside["hookSpecificOutput"]["permissionDecision"] == "deny"
    begin_turn(adapter)
    inside = await hook(write, "tool-2", None)
    assert inside == {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
    await adapter.close(session)


@pytest.mark.asyncio
async def test_yolo_auto_allows_tools_other_than_ask_user_question() -> None:
    adapter, _ = _turn_adapter()

    allowed = await adapter._can_use_tool_yolo(
        "Bash",
        {"command": "ls"},
        SimpleNamespace(tool_use_id="tool-1"),
    )
    assert isinstance(allowed, PermissionResultAllow)
    assert allowed.updated_input == {"command": "ls"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("callback", "label"),
    [("_can_use_tool", "Red"), ("_can_use_tool_yolo", "Blue")],
    ids=["default", "yolo"],
)
async def test_ask_user_question_is_published_as_a_structured_question(
    callback: str, label: str
) -> None:
    """With or without yolo, AskUserQuestion carries its answers, not an approval."""
    from tth_types.adapter import HarnessInteractionRequest
    from tth_types.enums import InteractionKind
    from tth_types.harness import InteractionAnswer

    adapter, session = _turn_adapter()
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
        getattr(adapter, callback)(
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
            answers={"question-1": [label]},
        ),
    )
    result = await asyncio.wait_for(task, timeout=1.0)
    assert isinstance(result, PermissionResultAllow)
    assert result.updated_input == {**tool_input, "answers": {"Pick a color": label}}


@pytest.mark.asyncio
@pytest.mark.parametrize("yolo", [False, True])
async def test_start_passes_configured_mcp_servers_to_sdk_options(
    monkeypatch: pytest.MonkeyPatch, yolo: bool
) -> None:
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        compatible_probe,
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
            launch=launch_snapshot(),
        )
    )
    assert option_get(clients[0].options, "mcp_servers") == {
        "memory": {
            "type": "http",
            "url": "http://host.docker.internal:8001/mcp/projects/7/memory",
            "headers": {"Authorization": "Bearer tok"},
        }
    }
    await adapter.close(session)


@pytest.mark.asyncio
async def test_start_turns_the_cli_s_provider_held_threads_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The provider answers a continued thread 404 after an idle wait inside
    a turn, which the CLI fails the turn with, so no session's CLI uses one."""
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        compatible_probe,
    )
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    config = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory=str(tmp_path))
    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(config)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=launch_snapshot().model_copy(update={"working_directory": str(tmp_path)}),
        )
    )
    assert option_get(clients[0].options, "env") == {
        "CLAUDE_CODE_TETHER_LIVE": "0",
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "CLAUDE_CODE_DISABLE_CRON": "1",
    }
    await adapter.close(session)


@pytest.mark.asyncio
async def test_start_runs_no_background_work_a_turn_would_not_see(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Nothing resumes a session after its turn, so a model must not end a
    turn waiting on work that would report back later (Agentbahn run 269)."""
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        compatible_probe,
    )
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    config = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory=str(tmp_path))
    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(config)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=launch_snapshot().model_copy(update={"working_directory": str(tmp_path)}),
        )
    )
    env = option_get(clients[0].options, "env")
    assert isinstance(env, dict)
    assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert env["CLAUDE_CODE_DISABLE_CRON"] == "1"
    assert option_get(clients[0].options, "disallowed_tools") == [
        "ScheduleWakeup",
        "Monitor",
        "Workflow",
    ]
    await adapter.close(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [False, True])
async def test_start_passes_the_granted_roots_as_additional_directories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, policy: bool
) -> None:
    """Under acceptEdits Claude Code accepts edits in additional directories
    unasked, so only the roots a policy lets the session write are ones:
    neither a read-only dependency nor, without a policy, any root."""
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        compatible_probe,
    )
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    sdk = tmp_path / "sdk"
    deps = tmp_path / "deps"
    sdk.mkdir()
    deps.mkdir()
    config = HarnessConfiguration(
        kind=HarnessKind.CLAUDE,
        working_directory=str(tmp_path),
        workspace_roots=(str(sdk), str(deps)),
        mode="acceptEdits",
    )
    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(config)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=launch_snapshot().model_copy(
                update={
                    "working_directory": str(tmp_path),
                    "workspace_roots": (str(sdk), str(deps)),
                }
            ),
            # What the scope binds writable; the working directory is not
            # an additional one.
            workspace_grant=WorkspaceGrant(writable=(str(tmp_path), str(sdk))) if policy else None,
        )
    )
    assert option_get(clients[0].options, "add_dirs") == ([str(sdk)] if policy else [])
    await adapter.close(session)
