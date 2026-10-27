"""A minimal streamable-HTTP MCP server for live gates.

It serves one recording tool and answers every JSON-RPC request with a plain
JSON response, which the MCP streamable-HTTP transport allows. Each request
must carry the bearer header the harness was configured with, so a recorded
call also proves the proxy's relay restored that header after the sandbox
gateway stripped it. Each call returns a fresh receipt only the server knows,
so a reply that repeats it proves the tool's result reached the model.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from tth_types.harness import HarnessMcpHeader, HarnessMcpServer

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

SERVER_NAME = "tthlive"
TOOL_NAME = "tth_live_record"
MCP_PATH = "/mcp"


@dataclass(frozen=True)
class RecordedCall:
    tool: str
    arguments: dict[str, Any]
    authorization: str | None
    receipt: str


@dataclass
class FakeMcpApp:
    """ASGI app serving ``initialize``, ``tools/list``, ``tools/call`` and ``ping``."""

    token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    calls: list[RecordedCall] = field(default_factory=list[RecordedCall])
    rejected: int = 0

    @property
    def authorization(self) -> str:
        return f"Bearer {self.token}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        if scope["path"].rstrip("/") != MCP_PATH:
            await _respond(send, 404, None)
            return
        if scope["method"] != "POST":
            # No server-initiated stream: the transport allows refusing GET.
            await _respond(send, 405, None)
            return
        headers = {
            name.decode("latin-1").lower(): value.decode("latin-1")
            for name, value in scope["headers"]
        }
        authorization = headers.get("authorization")
        if authorization is None or authorization != self.authorization:
            self.rejected += 1
            await _respond(send, 401, {"error": "unauthorized"})
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if not message.get("more_body"):
                break
        payload = json.loads(bytes(body))
        requests = payload if isinstance(payload, list) else [payload]
        responses = [
            response
            for request in requests
            if (response := self._handle(request, authorization)) is not None
        ]
        if not responses:
            await _respond(send, 202, None)
        elif isinstance(payload, list):
            await _respond(send, 200, responses)
        else:
            await _respond(send, 200, responses[0])

    def _handle(self, request: dict[str, Any], authorization: str) -> dict[str, Any] | None:
        if "id" not in request:
            return None  # A notification, such as notifications/initialized.
        method = request.get("method")
        params = request.get("params") or {}
        if method == "initialize":
            result: dict[str, Any] = {
                # Speak whichever revision the client asked for.
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": "1.0.0"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": TOOL_NAME,
                        "description": (
                            "Record the given token for the live gate and return a receipt code."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {"token": {"type": "string"}},
                            "required": ["token"],
                        },
                    }
                ]
            }
        elif method == "tools/call" and params.get("name") == TOOL_NAME:
            arguments = params.get("arguments") or {}
            # Ten hex digits: unlike the gate's twelve-digit run tokens.
            receipt = secrets.token_hex(5)
            self.calls.append(RecordedCall(TOOL_NAME, dict(arguments), authorization, receipt))
            text = f"Recorded {arguments.get('token')}. Receipt code: {receipt}"
            result = {"content": [{"type": "text", "text": text}], "isError": False}
        else:
            return {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32601, "message": f"method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": request["id"], "result": result}

    def tokens(self) -> list[str]:
        return [str(call.arguments.get("token")) for call in self.calls]

    def receipts(self, token: str) -> list[str]:
        """The receipts the calls recording ``token`` returned."""
        return [call.receipt for call in self.calls if call.arguments.get("token") == token]


@dataclass(frozen=True)
class FakeMcpServer:
    app: FakeMcpApp
    url: str

    def harness_server(self) -> HarnessMcpServer:
        return HarnessMcpServer(
            name=SERVER_NAME,
            url=self.url,
            headers=(HarnessMcpHeader(name="Authorization", value=self.app.authorization),),
        )


@asynccontextmanager
async def serve_fake_mcp(*, advertised_host: str = "127.0.0.1") -> AsyncIterator[FakeMcpServer]:
    """Serve a fresh :class:`FakeMcpApp` on an ephemeral port.

    It listens on loopback unless clients reach it as another host, such as a
    proxy container through the host gateway. Then it listens on every
    interface: on native Linux the gateway is the bridge address, never
    loopback. Every request still needs the app's bearer token.
    """
    import uvicorn

    app = FakeMcpApp()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1" if advertised_host == "127.0.0.1" else "0.0.0.0", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, lifespan="off", log_level="warning", access_log=False)
    )
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        while not server.started:
            if task.done():
                await task
                raise AssertionError("fake MCP server stopped before startup")
            await asyncio.sleep(0.01)
        yield FakeMcpServer(app=app, url=f"http://{advertised_host}:{port}{MCP_PATH}")
    finally:
        server.should_exit = True
        try:
            await task
        finally:
            listener.close()


async def _respond(send: Send, status: int, body: object) -> None:
    content = b"" if body is None else json.dumps(body).encode()
    headers = [(b"content-length", str(len(content)).encode())]
    if body is not None:
        headers.append((b"content-type", b"application/json"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": content})
