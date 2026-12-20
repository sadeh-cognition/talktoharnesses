"""Host-side relay that lets a policy sandbox reach MCP servers without their secrets.

A managed sandbox's only exit is its gateway, which cannot reach the proxy
host's loopback interface and must never hold MCP credentials in the agent's
view. Each MCP server a split is given is replaced by an opaque gateway URL.
The gateway forwards those requests over a Unix socket in its private state
directory to this relay, which runs on the proxy host, restores the server's
real URL and headers, and streams the response back. A proxy that runs in a
container sends requests for a loopback URL to the host it runs on
(``host.docker.internal``), since its own loopback is the container's.

Routes are persisted in the sandbox state directory so a relay restarted with
the proxy serves splits that were configured by an earlier process.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict
from tth_types.harness import HarnessMcpHeader, HarnessMcpServer

from talktoharnesses.gateway.credentials import atomic_json
from talktoharnesses.gateway.routes import GATEWAY_HOST, GATEWAY_PORT, MCP_ROUTE_PREFIX
from talktoharnesses.remote.docker_ops import HOST_GATEWAY_ALIAS
from talktoharnesses.remote.host_paths import in_container
from talktoharnesses.remote.unix_http_relay import (
    Receive,
    Scope,
    Send,
    UnixRelayRegistry,
    bind_unix_socket,
    forward_http_request,
    json_response,
)

__all__ = [
    "McpRelayApp",
    "McpRoute",
    "ROUTES_FILE",
    "SOCKET_FILE",
    "bind_unix_socket",
    "ensure_mcp_relay",
    "mcp_handle",
    "register_mcp_servers",
    "stop_mcp_relay",
    "virtual_url",
]

ROUTES_FILE = "mcp-routes.json"
SOCKET_FILE = "mcp.sock"

_registry = UnixRelayRegistry(socket_filename=SOCKET_FILE, thread_prefix="tth-mcp-relay")


class McpRoute(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    headers: tuple[HarnessMcpHeader, ...] = ()


def mcp_handle(seed: str, server: HarnessMcpServer) -> str:
    """A stable, externally meaningless identifier for one upstream and its headers."""
    payload = json.dumps(
        [server.url, [[header.name, header.value] for header in server.headers]]
    ).encode()
    return hmac.new(seed.encode(), payload, hashlib.sha256).hexdigest()[:32]


def virtual_url(handle: str, upstream: str) -> str:
    suffix = "/" if urlsplit(upstream).path.endswith("/") else ""
    return f"http://{GATEWAY_HOST}:{GATEWAY_PORT}{MCP_ROUTE_PREFIX}{handle}{suffix}"


def register_mcp_servers(
    state: Path, seed: str, servers: tuple[HarnessMcpServer, ...]
) -> tuple[HarnessMcpServer, ...]:
    """Record ``servers`` for this sandbox and return their credential-free gateway form."""
    if not servers:
        return servers
    routes = {mcp_handle(seed, server): server for server in servers}
    path = state / ROUTES_FILE
    with (state / "mcp-routes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stored: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
        updated = {
            **stored,
            **{
                handle: McpRoute(url=server.url, headers=server.headers).model_dump(mode="json")
                for handle, server in routes.items()
            },
        }
        if updated != stored:
            atomic_json(path, updated)
    return tuple(
        server.model_copy(update={"url": virtual_url(handle, server.url), "headers": ()})
        for handle, server in routes.items()
    )


class McpRelayApp:
    """ASGI app serving one sandbox's registered MCP routes.

    ``loopback_alias``, when set, replaces a loopback upstream host; the
    request keeps the original ``Host``, which servers that guard against DNS
    rebinding check.
    """

    def __init__(
        self,
        state: Path,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        loopback_alias: str | None = None,
    ) -> None:
        self.state = state
        self._transport = transport
        self.loopback_alias = loopback_alias
        self._client: httpx.AsyncClient | None = None

    def _route(self, handle: str) -> McpRoute | None:
        path = self.state / ROUTES_FILE
        if not path.exists():
            return None
        raw = json.loads(path.read_text()).get(handle)
        return None if raw is None else McpRoute.model_validate(raw)

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                # MCP responses may be long-lived event streams.
                timeout=httpx.Timeout(connect=10, read=None, write=30, pool=10),
                follow_redirects=False,
            )
        return self._client

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        path: str = scope["path"]
        handle, _, rest = path.removeprefix(MCP_ROUTE_PREFIX).partition("/")
        route = self._route(handle) if path.startswith(MCP_ROUTE_PREFIX) else None
        if route is None:
            await json_response(send, 404, {"error": "mcp_route_unknown"})
            return
        if rest or path.endswith("/"):
            base_url = route.url.rstrip("/")
            path_suffix = "/" + rest
        else:
            base_url = route.url
            path_suffix = ""
        await forward_http_request(
            self._http(),
            scope,
            receive,
            send,
            method=scope["method"],
            base_url=base_url,
            path_suffix=path_suffix,
            loopback_alias=self.loopback_alias,
            injected_headers=((header.name, header.value) for header in route.headers),
            unavailable_error="mcp_upstream_unavailable",
        )


def ensure_mcp_relay(state: Path) -> None:
    """Serve ``state``'s MCP routes from this process, idempotently."""
    resolved = state.resolve()
    _registry.ensure(
        resolved,
        lambda: McpRelayApp(
            resolved, loopback_alias=HOST_GATEWAY_ALIAS if in_container() else None
        ),
    )


def stop_mcp_relay(state: Path) -> None:
    """Stop ``state``'s relay, if this process runs one, and remove its socket.

    Preparing the sandbox again restarts it from the persisted routes.
    """
    _registry.stop(state)
