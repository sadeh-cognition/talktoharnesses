"""Host-side HTTP relay for ``tth-harness`` local and cloud model providers.

Sandboxed ``tth-harness`` containers reach configured providers exclusively
through ``http://tth-gateway.invalid:8080/__tth/provider/<provider>/...``. The
gateway bridges that route over a Unix socket in its private state directory to
this relay, which runs in the proxy process, resolves the host-side provider
configuration (both managed settings and env fallbacks), enforces strict
per-provider path/method allowlists, injects credentials on the host side, and
streams responses back to the sandbox.

No API keys, host URLs, or private network routes ever enter the sandbox.

A host without sandboxes has no gateway: there :class:`LoopbackProviderRelay`
serves the same routes on loopback, to whoever knows its secret.
"""

from __future__ import annotations

import base64
import os
import secrets
import socket
import threading
from collections.abc import Mapping
from pathlib import Path

import httpx

from talktoharnesses.gateway.routes import PROVIDER_ROUTE_PREFIX, normalized_path
from talktoharnesses.remote.docker_ops import HOST_GATEWAY_ALIAS
from talktoharnesses.remote.host_paths import in_container
from talktoharnesses.remote.provider_configs import (
    configured_provider_descriptors,
    resolve_provider_upstream,
)
from talktoharnesses.remote.sandbox import SandboxConfig
from talktoharnesses.remote.unix_http_relay import (
    BaseHttpRelayApp,
    Receive,
    RelayServer,
    Scope,
    Send,
    UnixRelayRegistry,
    forward_http_request,
    json_response,
    serve_in_thread,
)

__all__ = [
    "PROVIDER_SOCKET_FILE",
    "LoopbackProviderRelay",
    "ProviderRelayApp",
    "ProviderRelayClosedError",
    "ensure_provider_relay",
    "stop_provider_relay",
]


class ProviderRelayClosedError(RuntimeError):
    """Raised when :meth:`LoopbackProviderRelay.ensure` is called after ``stop()``."""


PROVIDER_SOCKET_FILE = "provider.sock"

_registry = UnixRelayRegistry(
    socket_filename=PROVIDER_SOCKET_FILE, thread_prefix="tth-provider-relay"
)


class ProviderRelayApp(BaseHttpRelayApp):
    """ASGI application forwarding ``tth-harness`` provider requests from a scope."""

    def __init__(
        self,
        config: SandboxConfig,
        *,
        environ: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        loopback_alias: str | None = None,
    ) -> None:
        super().__init__(
            # Local model cold-loads (llama-server router mode) and OpenAI flex
            # tier requests can take minutes before the first SSE chunk arrives.
            timeout=httpx.Timeout(connect=10.0, read=900.0, write=60.0, pool=10.0),
            transport=transport,
            loopback_alias=loopback_alias,
        )
        self.config = config
        self._environ = environ

    def _active_environ(self) -> Mapping[str, str]:
        return os.environ if self._environ is None else self._environ

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        raw_path: str = scope["path"]
        method: str = scope["method"].upper()
        if not raw_path.startswith(PROVIDER_ROUTE_PREFIX):
            await json_response(send, 404, {"error": "provider_route_unknown"})
            return

        tail = raw_path.removeprefix(PROVIDER_ROUTE_PREFIX)
        environ = self._active_environ()
        if tail == "_providers":
            if method != "GET":
                await json_response(send, 405, {"error": "method_not_allowed"})
                return
            providers = configured_provider_descriptors(self.config, environ)
            await json_response(send, 200, {"providers": providers})
            return

        provider_id, sep, rest = tail.partition("/")
        if not provider_id or not sep:
            await json_response(send, 404, {"error": "provider_route_unknown"})
            return

        upstream_path = normalized_path("/" + rest)
        if upstream_path is None:
            await json_response(send, 403, {"error": "provider_path_denied"})
            return

        upstream = resolve_provider_upstream(self.config, provider_id, environ)
        if upstream is None:
            await json_response(send, 404, {"error": "provider_not_configured"})
            return

        if not upstream.spec.route_allowed(method, upstream_path):
            await json_response(send, 403, {"error": "provider_route_denied"})
            return

        injected: list[tuple[str, str]] = []
        if upstream.api_key:
            if upstream.spec.auth_header == "x-api-key":
                injected.append(("x-api-key", upstream.api_key))
            else:
                injected.append(("Authorization", f"Bearer {upstream.api_key}"))

        await forward_http_request(
            self._http(),
            scope,
            receive,
            send,
            method=method,
            base_url=upstream.base_url.rstrip("/"),
            path_suffix=upstream_path,
            loopback_alias=self.loopback_alias,
            default_headers=upstream.spec.extra_headers,
            injected_headers=injected,
            unavailable_error="provider_upstream_unavailable",
            mask_error_bodies=True,
        )


def ensure_provider_relay(state: Path, config: SandboxConfig) -> None:
    """Serve ``state``'s ``tth-harness`` provider routes from this process, idempotently."""
    _registry.ensure(
        state,
        lambda: ProviderRelayApp(
            config, loopback_alias=HOST_GATEWAY_ALIAS if in_container() else None
        ),
    )


def stop_provider_relay(state: Path) -> None:
    """Stop ``state``'s provider relay, if this process runs one, and remove its socket."""
    _registry.stop(state)


_RELAY_USER = "tth"


class _SecretRequired:
    """Lets only requests through that carry the relay's own credentials: any
    process of this machine, or a page in its browser, can reach loopback."""

    def __init__(self, app: ProviderRelayApp, secret: str) -> None:
        self._app = app
        credentials = base64.b64encode(f"{_RELAY_USER}:{secret}".encode())
        self._expected = b"Basic " + credentials

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        # The relay app never forwards this header.
        given = dict(scope["headers"]).get(b"authorization", b"")
        if not secrets.compare_digest(given, self._expected):
            await json_response(send, 401, {"error": "relay_credentials_required"})
            return
        await self._app(scope, receive, send)

    async def aclose(self) -> None:
        await self._app.aclose()


class LoopbackProviderRelay:
    """The provider routes of a host without sandboxes, for its one ``tth-harness`` split."""

    def __init__(self, config: SandboxConfig, *, environ: Mapping[str, str] | None = None) -> None:
        self._config = config
        self._environ = environ
        self._secret = secrets.token_urlsafe(32)
        self._lock = threading.Lock()
        self._closed = False
        self._server: RelayServer | None = None
        self._port = 0

    def ensure(self) -> str:
        """Blocking; the relay's address with its credentials, starting it when needed."""
        with self._lock:
            if self._closed:
                raise ProviderRelayClosedError("Loopback provider relay is stopped")
            if self._server is None or not self._server.running:
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    listener.bind(("127.0.0.1", 0))
                    listener.listen(128)
                except OSError:
                    listener.close()
                    raise
                self._port = listener.getsockname()[1]
                self._server = serve_in_thread(
                    listener,
                    _SecretRequired(
                        ProviderRelayApp(self._config, environ=self._environ), self._secret
                    ),
                    name="tth-provider-relay-loopback",
                )
            origin = f"http://{_RELAY_USER}:{self._secret}@127.0.0.1:{self._port}"
            return origin + PROVIDER_ROUTE_PREFIX.rstrip("/")

    def stop(self) -> None:
        with self._lock:
            self._closed = True
            server, self._server = self._server, None
        if server is not None:
            server.stop()
