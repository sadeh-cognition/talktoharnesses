"""Streamable-HTTP MCP bridge initialization and approval-gating tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from tth_types.enums import ApprovalDecision, InteractionKind, ToolOutcome
from tth_types.events import ToolCompletedPayload
from tth_types.harness import HarnessMcpServer, InteractionAnswer
from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS

from tth_harness.agent.loop import run_turn
from tth_harness.agent.mcp_bridge import McpBridge
from tth_harness.agent.tools import ToolExecutor
from tth_harness.providers.openai_compat import OpenAICompatProvider


def _sse(*chunks: dict[str, object]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


@pytest.mark.asyncio
async def test_mcp_bridge_sends_initialized_notification_and_gates_approvals(
    tmp_path: Path,
) -> None:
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
async def test_mcp_sse_matches_request_id_and_caps_large_output() -> None:
    huge_text = "A" * 50_000

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {"name": "noisy", "description": "Noisy", "inputSchema": {}},
                        ]
                    },
                },
            )
        if method == "tools/call":
            # Server sends the matching JSON-RPC response followed by a trailing notification.
            frames = (
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {"progress": 1},
                },
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": huge_text}]},
                },
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/message",
                    "params": {"data": "done"},
                },
            )
            sse_body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=sse_body,
            )
        return httpx.Response(404)

    bridge = McpBridge((HarnessMcpServer(name="srv", url="http://mcp.example/srv"),))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await bridge.initialize(client)
        ok, output = await bridge.call_tool(client, "mcp__srv__noisy", {})

    assert ok is True
    assert output.startswith("AAAA")
    assert output.endswith("... (MCP output truncated)")
    assert len(output) <= 32_100
