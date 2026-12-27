"""Shared Unix-socket ASGI HTTP relay primitives for host-side sandbox relays.

Both the MCP relay (:mod:`talktoharnesses.remote.mcp_relay`) and the
``tth-harness`` provider relay (:mod:`talktoharnesses.remote.provider_relay`)
accept HTTP over a private Unix socket in the sandbox state directory, strip
sandbox-supplied connection/credential headers, rewrite loopback upstreams when
the proxy itself runs in a container, inject host-side headers, and stream
upstream responses back.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import tempfile
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping, MutableMapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlsplit

import httpx

from talktoharnesses.remote._posix import ensure_posix_host
from talktoharnesses.remote.docker_ops import rewrite_loopback_url

if TYPE_CHECKING:
    import uvicorn

__all__ = [
    "BaseHttpRelayApp",
    "DROPPED_REQUEST_HEADERS",
    "DROPPED_RESPONSE_HEADERS",
    "Message",
    "Receive",
    "RelayServer",
    "Scope",
    "Send",
    "UnixRelayRegistry",
    "bind_unix_socket",
    "forward_http_request",
    "json_response",
    "serve_in_thread",
]

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

# Names this process's open descriptors on Linux; macOS has no such paths.
_FD_DIRECTORY = Path("/proc/self/fd")

# Connection-scoped and sandbox-supplied credential headers never cross a relay.
DROPPED_REQUEST_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "authorization",
        "cookie",
        "x-api-key",
        "api-key",
        "x-goog-api-key",
    }
)
DROPPED_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "set-cookie",
        "authorization",
        "x-api-key",
    }
)


async def json_response(send: Send, status: int, body: Mapping[str, Any] | dict[str, Any]) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": json.dumps(body).encode("utf-8")})


def _host_header(url: str) -> str:
    """RFC 9110 ``Host`` header derived from ``url`` without any embedded userinfo."""
    parts = urlsplit(url)
    hostname = parts.hostname or ""
    if ":" in hostname:
        hostname = f"[{hostname}]"
    return f"{hostname}:{parts.port}" if parts.port is not None else hostname


async def forward_http_request(
    client: httpx.AsyncClient,
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    method: str,
    base_url: str,
    path_suffix: str,
    loopback_alias: str | None,
    injected_headers: Iterable[tuple[str, str]] = (),
    default_headers: Iterable[tuple[str, str]] = (),
    unavailable_error: str,
    mask_error_bodies: bool = False,
) -> None:
    """Forward one ASGI HTTP request to ``base_url + path_suffix`` and stream the reply."""
    upstream_base = base_url
    headers: list[tuple[str, str]] = []
    if loopback_alias is not None:
        rewritten = rewrite_loopback_url(base_url, loopback_alias)
        if rewritten != base_url:
            headers.append(("Host", _host_header(base_url)))
            upstream_base = rewritten

    target_url = upstream_base + path_suffix
    query: bytes = scope.get("query_string", b"")
    if query:
        target_url += "?" + query.decode("latin-1")

    injected = tuple(injected_headers)
    injected_names = {name.lower() for name, _ in injected}
    blocked_request_headers = DROPPED_REQUEST_HEADERS | injected_names

    headers.extend(
        (name.decode("latin-1"), value.decode("latin-1"))
        for name, value in scope["headers"]
        if name.decode("latin-1").lower() not in blocked_request_headers
    )
    existing_names = {name.lower() for name, _ in headers} | injected_names
    for name, value in default_headers:
        if name.lower() not in existing_names:
            headers.append((name, value))
            existing_names.add(name.lower())
    headers.extend(injected)

    body = bytearray()
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        body.extend(message.get("body", b""))
        if not message.get("more_body"):
            break

    request = client.build_request(method, target_url, headers=headers, content=bytes(body))
    try:
        response = await client.send(request, stream=True)
    except httpx.HTTPError:
        await json_response(send, 502, {"error": unavailable_error})
        return
    try:
        if mask_error_bodies and response.status_code >= 400:
            await json_response(
                send,
                response.status_code,
                {"error": "provider_request_failed", "status": response.status_code},
            )
            return
        await send(
            {
                "type": "http.response.start",
                "status": response.status_code,
                "headers": [
                    (name.encode("latin-1"), value.encode("latin-1"))
                    for name, value in response.headers.multi_items()
                    if name.lower() not in DROPPED_RESPONSE_HEADERS
                ],
            }
        )
        async for chunk in response.aiter_raw():
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b""})
    finally:
        await response.aclose()


def bind_unix_socket(path: Path) -> socket.socket:
    """A listening Unix socket at ``path``, readable by its owner only."""
    ensure_posix_host()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    path.unlink(missing_ok=True)
    # Sandbox state paths can exceed the Unix socket path limit; binding
    # through the directory descriptor keeps the address short.
    if len(str(path)) < 100:
        sock.bind(str(path))
    elif _FD_DIRECTORY.is_dir():
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            sock.bind(f"{_FD_DIRECTORY}/{directory}/{path.name}")
        finally:
            os.close(directory)
    else:
        # macOS has no /proc: bind through a short link to the directory.
        with tempfile.TemporaryDirectory(prefix="tth-") as short:
            link = Path(short) / "d"
            link.symlink_to(path.parent.absolute(), target_is_directory=True)
            sock.bind(f"{link}/{path.name}")
    path.chmod(0o600)
    sock.listen(128)
    return sock


class BaseHttpRelayApp:
    """Shared lazy ``httpx.AsyncClient`` ownership and teardown for host relay ASGI apps."""

    def __init__(
        self,
        *,
        timeout: httpx.Timeout,
        transport: httpx.AsyncBaseTransport | None = None,
        loopback_alias: str | None = None,
    ) -> None:
        self.loopback_alias = loopback_alias
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=self._timeout,
                follow_redirects=False,
            )
        return self._client

    async def aclose(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()


class RelayServer(NamedTuple):
    """One relay app served from a daemon thread of this process."""

    thread: threading.Thread
    server: uvicorn.Server

    @property
    def running(self) -> bool:
        return self.thread.is_alive()

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


def serve_in_thread(sock: socket.socket, app: Any, *, name: str) -> RelayServer:
    """Serve ``app`` on the listening ``sock``, closing the app's client at the end."""
    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            lifespan="off",
            access_log=False,
            log_level="warning",
            timeout_keep_alive=30,
        )
    )

    async def _serve() -> None:
        try:
            await server.serve(sockets=[sock])
        finally:
            aclose = getattr(app, "aclose", None)
            if callable(aclose):
                await aclose()

    thread = threading.Thread(target=lambda: asyncio.run(_serve()), name=name, daemon=True)
    thread.start()
    return RelayServer(thread, server)


class UnixRelayRegistry:
    """Process-local registry of daemon uvicorn servers bound to per-scope Unix sockets."""

    def __init__(self, *, socket_filename: str, thread_prefix: str) -> None:
        self._socket_filename = socket_filename
        self._thread_prefix = thread_prefix
        self._relays: dict[Path, RelayServer] = {}
        self._lock = threading.Lock()

    def ensure(self, state: Path, app_factory: Callable[[], Any]) -> None:
        resolved = state.resolve()
        with self._lock:
            running = self._relays.get(resolved)
            if running is not None and running.running:
                return
            sock = bind_unix_socket(resolved / self._socket_filename)
            self._relays[resolved] = serve_in_thread(
                sock, app_factory(), name=f"{self._thread_prefix}-{resolved.name}"
            )

    def stop(self, state: Path) -> None:
        resolved = state.resolve()
        with self._lock:
            relay = self._relays.pop(resolved, None)
        if relay is not None:
            relay.stop()
        (resolved / self._socket_filename).unlink(missing_ok=True)
