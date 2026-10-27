"""The live gates' fake MCP server speaks enough streamable HTTP for a client."""

from __future__ import annotations

import re

import httpx
import pytest
from tests.live.fake_mcp import TOOL_NAME, FakeMcpApp, serve_fake_mcp

_ACCEPT = {"accept": "application/json, text/event-stream"}


def _client(app: FakeMcpApp, *, authorized: bool = True) -> httpx.AsyncClient:
    headers = {**_ACCEPT, **({"authorization": app.authorization} if authorized else {})}
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fake", headers=headers
    )


@pytest.mark.asyncio
async def test_handshake_list_and_call_are_recorded_with_the_bearer_header() -> None:
    app = FakeMcpApp()
    async with _client(app) as client:
        initialized = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
            },
        )
        notified = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        listed = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        called = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": TOOL_NAME, "arguments": {"token": "abc"}},
            },
        )

    assert initialized.json()["result"]["protocolVersion"] == "2025-03-26"
    assert notified.status_code == 202
    assert [tool["name"] for tool in listed.json()["result"]["tools"]] == [TOOL_NAME]
    receipt = app.calls[0].receipt
    assert called.json()["result"]["content"][0]["text"] == f"Recorded abc. Receipt code: {receipt}"
    assert re.fullmatch(r"[0-9a-f]{10}", receipt)
    assert app.tokens() == ["abc"]
    assert app.receipts("abc") == [receipt]
    assert app.receipts("other") == []
    assert app.calls[0].authorization == app.authorization


@pytest.mark.asyncio
async def test_requests_without_the_configured_header_are_refused() -> None:
    app = FakeMcpApp()
    async with _client(app, authorized=False) as client:
        refused = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        stream = await client.get("/mcp")

    assert refused.status_code == 401
    assert app.rejected == 1
    # There is no server-initiated stream to open.
    assert stream.status_code == 405


@pytest.mark.asyncio
async def test_served_on_loopback_with_a_harness_server_config() -> None:
    async with serve_fake_mcp() as server:
        config = server.harness_server()
        async with httpx.AsyncClient(headers=_ACCEPT) as client:
            response = await client.post(
                server.url,
                headers={config.headers[0].name: config.headers[0].value},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )

    assert response.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert config.url.startswith("http://127.0.0.1:")
