"""MCP tool-name normalization across agy tool calls, permissions, and adapter sessions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
from tth_types.adapter import (
    HarnessInteractionRequest,
    ResumeSessionRequest,
    StartSessionRequest,
    TurnRequest,
)
from tth_types.enums import ApprovalDecision, HarnessKind
from tth_types.events import (
    HarnessEvent,
    InteractionRequestedPayload,
    ToolCompletedPayload,
    ToolRequestedPayload,
    ToolStartedPayload,
    TurnCompletedPayload,
)
from tth_types.harness import (
    ApprovalRequestPayload,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessMcpServer,
    InteractionAnswer,
    LaunchSnapshot,
)

from tests.fakes import AGY_VERSION, FakeAgyProcess, Finish, Notify, patch_probe, permission
from tth_antigravity.acp.normalizer import AcpSessionNormalizer
from tth_antigravity.acp.tool_calls import McpToolNameNormalizer
from tth_antigravity.harness.adapter import AntigravityAdapter

_Item = HarnessEvent | HarnessInteractionRequest


def _normalizer(servers: tuple[str, ...] = ()) -> AcpSessionNormalizer:
    normalizer = AcpSessionNormalizer()
    normalizer.set_session("sess-1")
    normalizer.set_mcp_servers(servers)
    normalizer.begin_turn(uuid4())
    return normalizer


def _launch() -> LaunchSnapshot:
    return LaunchSnapshot(
        resolved_executable="/usr/local/bin/agy",
        harness_version=AGY_VERSION,
        working_directory="/tmp",
        adapter_version="test",
        capabilities=HarnessCapabilities(kind=HarnessKind.ANTIGRAVITY, version=AGY_VERSION),
    )


async def _until(stream: AsyncIterator[_Item], kind: type[Any]) -> list[_Item]:
    seen: list[_Item] = []
    while True:
        item = await asyncio.wait_for(anext(stream), timeout=2.0)
        seen.append(item)
        if isinstance(item, kind):
            return seen


@pytest.mark.parametrize(
    ("servers", "raw_name", "expected"),
    [
        (("agentbahn",), "mcp__agentbahn__create_task", "mcp__agentbahn__create_task"),
        (("agentbahn",), "mcp_other_create_task", "mcp_other_create_task"),
        (("agentbahn",), "mcp_agentbahn_", "mcp_agentbahn_"),
        (("agentbahn",), "run_command", "run_command"),
        ((), "mcp_agentbahn_create_task", "mcp_agentbahn_create_task"),
        (("foo", "foo_bar"), "mcp_foo_bar_baz", "mcp__foo_bar__baz"),
        (("foo", "foo_bar"), "mcp_foo_baz", "mcp__foo__baz"),
        (("my-srv",), "mcp_my-srv_ping", "mcp__my-srv__ping"),
        (("my-srv",), "mcp_my_srv_ping", "mcp__my-srv__ping"),
        (("my", "my-srv"), "mcp_my_srv_ping", "mcp__my-srv__ping"),
        (("my_srv", "my-srv"), "mcp_my_srv_ping", "mcp__my_srv__ping"),
        (("my-srv", "my_srv"), "mcp_my_srv_ping", "mcp__my_srv__ping"),
        (("a-b_c", "a_b-c"), "mcp_a_b_c_ping", "mcp__a-b_c__ping"),
        (("a_b-c", "a-b_c"), "mcp_a_b_c_ping", "mcp__a-b_c__ping"),
        (("foo", "_foo"), "mcp__foo__ping", "mcp__foo__ping"),
        (("foo", "-foo"), "mcp__foo__ping", "mcp__foo__ping"),
    ],
)
def test_mcp_tool_name_normalization_edge_cases(
    servers: tuple[str, ...], raw_name: str, expected: str
) -> None:
    assert McpToolNameNormalizer.from_servers(servers).normalize(raw_name) == expected


def test_mcp_tool_names_normalize_across_normalizer_events() -> None:
    normalizer = _normalizer(("agentbahn",))

    requested = normalizer.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "mcp-1",
                "name": "mcp_agentbahn_create_task",
                "status": "pending",
                "rawInput": {"title": "Ship fix"},
            },
        }
    )
    assert [
        (type(e), e.tool_name)
        for e in requested
        if isinstance(e, (ToolRequestedPayload, ToolStartedPayload))
    ] == [
        (ToolRequestedPayload, "mcp__agentbahn__create_task"),
        (ToolStartedPayload, "mcp__agentbahn__create_task"),
    ]

    permission_events = normalizer.on_permission_request(
        {
            "toolCall": {
                "toolCallId": "mcp-1",
                "name": "mcp_agentbahn_create_task",
                "title": "Run mcp_agentbahn_create_task",
            },
            "options": [{"optionId": "allow", "kind": "allow_once"}],
        },
        interaction_id=uuid4(),
    )
    assert len(permission_events) == 1
    assert isinstance(permission_events[0], InteractionRequestedPayload)
    assert isinstance(permission_events[0].request, ApprovalRequestPayload)
    assert permission_events[0].request.tool_name == "mcp__agentbahn__create_task"

    completed = normalizer.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "mcp-1",
                "status": "completed",
            },
        }
    )
    assert [e.tool_name for e in completed if isinstance(e, ToolCompletedPayload)] == [
        "mcp__agentbahn__create_task"
    ]

    # Orphan tool_call_update without a preceding tool_call normalizes too.
    orphan = normalizer.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "mcp-orphan",
                "name": "mcp_agentbahn_update_task",
                "status": "completed",
            },
        }
    )
    assert [e.tool_name for e in orphan if isinstance(e, ToolCompletedPayload)] == [
        "mcp__agentbahn__update_task"
    ]

    # Updating servers to empty clears previously registered prefixes.
    normalizer.set_mcp_servers(())
    cleared = normalizer.on_session_update(
        {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "mcp-cleared",
                "name": "mcp_agentbahn_create_task",
            },
        }
    )
    assert [e.tool_name for e in cleared if isinstance(e, ToolRequestedPayload)] == [
        "mcp_agentbahn_create_task"
    ]


@pytest.mark.parametrize("resumed", [False, True])
async def test_mcp_tool_calls_and_approvals_normalize_on_start_and_resume(
    monkeypatch: pytest.MonkeyPatch, resumed: bool
) -> None:
    proc = FakeAgyProcess()
    mcp_call = {
        "sessionUpdate": "tool_call",
        "toolCallId": "mcp_call_1",
        "name": "mcp_agentbahn_create_task",
        "status": "pending",
        "kind": "other",
        "title": "Run mcp_agentbahn_create_task",
        "rawInput": {"title": "Fix bottlenecks"},
    }
    proc.script["create"] = [
        Notify(mcp_call),
        permission(proc.session_id, mcp_call),
        Notify(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "mcp_call_1",
                "status": "completed",
            }
        ),
        Finish(),
    ]
    patch_probe(monkeypatch)
    adapter = AntigravityAdapter()
    config = HarnessConfiguration(
        kind=HarnessKind.ANTIGRAVITY,
        working_directory="/tmp",
        model="gemini-3.8-flash",
        mcp_servers=(HarnessMcpServer(name="agentbahn", url="http://127.0.0.1:8100/mcp"),),
    )
    await adapter.probe(config)
    adapter.bind_process(proc)  # type: ignore[arg-type]
    if resumed:
        session = await adapter.resume(
            ResumeSessionRequest(
                conversation_id=uuid4(),
                binding_id=uuid4(),
                configuration=config,
                native_session_id=proc.session_id,
                launch=_launch(),
                session_model="gemini-3.8-flash",
            )
        )
    else:
        session = await adapter.start(
            StartSessionRequest(
                conversation_id=uuid4(),
                binding_id=uuid4(),
                configuration=config,
                launch=_launch(),
            )
        )
    stream = adapter.events(session)

    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="create"))
    before_approval = await _until(stream, HarnessInteractionRequest)
    assert [
        event.tool_name for event in before_approval if isinstance(event, ToolRequestedPayload)
    ] == ["mcp__agentbahn__create_task"]
    req = before_approval[-1]
    assert isinstance(req, HarnessInteractionRequest)
    assert isinstance(req.payload.request, ApprovalRequestPayload)
    assert req.payload.request.tool_name == "mcp__agentbahn__create_task"

    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=req.payload.interaction_id,
            decision=ApprovalDecision.ALLOW_ONCE,
        ),
    )
    after_approval = await _until(stream, TurnCompletedPayload)
    assert [
        event.tool_name for event in after_approval if isinstance(event, ToolCompletedPayload)
    ] == ["mcp__agentbahn__create_task"]
    await adapter.close(session)
