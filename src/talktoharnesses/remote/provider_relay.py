"""Host-side HTTP relay for ``tth-harness`` local and cloud model providers.

Sandboxed ``tth-harness`` containers reach configured providers exclusively
through ``http://tth-gateway.invalid:8080/__tth/provider/<provider>/...``. The
gateway bridges that route over a Unix socket in its private state directory to
this relay, which runs in the proxy process, resolves the host-side provider
configuration (both managed settings and env fallbacks), enforces strict
per-provider path/method allowlists, injects credentials on the host side, and
streams responses back to the sandbox.

No API keys, host URLs, or private network routes ever enter the sandbox.
"""

from __future__ import annotations

import os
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
    Receive,
    Scope,
    Send,
    UnixRelayRegistry,
    forward_http_request,
    json_response,
)

__all__ = [
    "PROVIDER_SOCKET_FILE",
    "ProviderRelayApp",
    "ensure_provider_relay",
    "stop_provider_relay",
]

PROVIDER_SOCKET_FILE = "provider.sock"

_registry = UnixRelayRegistry(
    socket_filename=PROVIDER_SOCKET_FILE, thread_prefix="tth-provider-relay"
)


class ProviderRelayApp:
    """ASGI application forwarding ``tth-harness`` provider requests from a scope."""

    def __init__(
        self,
        config: SandboxConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        loopback_alias: str | None = None,
    ) -> None:
        self.config = config
        self.loopback_alias = loopback_alias
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                # Local model cold-loads (llama-server router mode) and OpenAI flex
                # tier requests can take minutes before the first SSE chunk arrives.
                timeout=httpx.Timeout(connect=10.0, read=900.0, write=60.0, pool=10.0),
                follow_redirects=False,
            )
        return self._client

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        raw_path: str = scope["path"]
        method: str = scope["method"].upper()
        if not raw_path.startswith(PROVIDER_ROUTE_PREFIX):
            await json_response(send, 404, {"error": "provider_route_unknown"})
            return

        tail = raw_path.removeprefix(PROVIDER_ROUTE_PREFIX)
        if tail == "_providers":
            if method != "GET":
                await json_response(send, 405, {"error": "method_not_allowed"})
                return
            providers = configured_provider_descriptors(self.config, os.environ)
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

        upstream = resolve_provider_upstream(self.config, provider_id, os.environ)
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
