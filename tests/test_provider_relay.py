"""Unit tests for ``tth-harness`` host provider configs and HTTP relay."""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.providers import HarnessProviderConfigUpdate

from talktoharnesses.remote.provider_configs import (
    configured_provider_descriptors,
    delete_provider_config,
    list_provider_statuses,
    resolve_provider_upstream,
    save_provider_config,
)
from talktoharnesses.remote.provider_relay import LoopbackProviderRelay, ProviderRelayApp
from talktoharnesses.remote.sandbox import SandboxConfig


def _sandbox_config(tmp_path: Path) -> SandboxConfig:
    return SandboxConfig.from_env({"TTH_LOGIN_DIR": str(tmp_path / "logins")})


def test_provider_configs_managed_and_env_precedence(tmp_path: Path) -> None:
    config = _sandbox_config(tmp_path)
    env = {
        "TTH_LLAMA_CPP_BASE_URL": "http://127.0.0.1:8090",
        "OPENAI_API_KEY": "sk-env-key",
    }

    initial = {item.id: item for item in list_provider_statuses(config, env)}
    assert initial["llama_cpp"].configured is True
    assert initial["llama_cpp"].source == "env"
    assert initial["llama_cpp"].base_url == "http://127.0.0.1:8090"
    assert initial["llama_cpp"].api_key_configured is False
    assert initial["llama_cpp"].managed_api_key_configured is False
    assert initial["openai"].configured is True
    assert initial["openai"].source == "env"
    assert initial["openai"].api_key_configured is True
    assert initial["openai"].managed_api_key_configured is False
    assert initial["anthropic"].configured is False
    assert initial["anthropic"].source == "none"

    saved_llama = save_provider_config(
        config,
        "llama_cpp",
        HarnessProviderConfigUpdate(
            base_url="http://host.docker.internal:8091/",
            api_key="local-secret",
        ),
        env,
    )
    assert saved_llama.configured is True
    assert saved_llama.source == "managed"
    assert saved_llama.base_url == "http://host.docker.internal:8091"
    assert saved_llama.api_key_configured is True
    assert saved_llama.managed_api_key_configured is True
    assert saved_llama.has_managed_config is True

    # Verify stored file permissions are 0600.
    stored_file = tmp_path / "logins" / "harness" / "providers.json"
    assert stored_file.is_file()
    if sys.platform != "win32":
        assert (stored_file.stat().st_mode & 0o777) == 0o600

    upstream = resolve_provider_upstream(config, "llama_cpp", env)
    assert upstream is not None
    assert upstream.base_url == "http://host.docker.internal:8091"
    assert upstream.api_key == "local-secret"

    # Managed cloud key works with zero env vars.
    saved_anthropic = save_provider_config(
        config,
        "anthropic",
        HarnessProviderConfigUpdate(api_key="sk-ant-managed"),
        {},
    )
    assert saved_anthropic.configured is True
    assert saved_anthropic.source == "managed"
    assert saved_anthropic.base_url is None

    # Safe descriptors never leak base_url or api_key.
    descriptors = configured_provider_descriptors(config, {})
    assert {item["id"] for item in descriptors} == {"llama_cpp", "anthropic"}
    for item in descriptors:
        assert set(item.keys()) == {"id", "label", "kind"}

    # Deleting managed config reverts to env fallback.
    reverted = delete_provider_config(config, "llama_cpp", env)
    assert reverted.configured is True
    assert reverted.source == "env"
    assert reverted.base_url == "http://127.0.0.1:8090"
    assert reverted.has_managed_config is False


def test_managed_local_provider_does_not_inherit_env_api_key(tmp_path: Path) -> None:
    config = _sandbox_config(tmp_path)
    env = {
        "TTH_LLAMA_CPP_BASE_URL": "http://env-server:8090",
        "TTH_LLAMA_CPP_API_KEY": "env-secret-for-server-a",
    }

    # Saving a keyless managed server must not leak TTH_LLAMA_CPP_API_KEY to it.
    managed_keyless = save_provider_config(
        config,
        "llama_cpp",
        HarnessProviderConfigUpdate(base_url="http://managed-server-b:8090"),
        env,
    )
    assert managed_keyless.configured is True
    assert managed_keyless.source == "managed"
    assert managed_keyless.base_url == "http://managed-server-b:8090"
    assert managed_keyless.api_key_configured is False
    assert managed_keyless.managed_api_key_configured is False
    upstream = resolve_provider_upstream(config, "llama_cpp", env)
    assert upstream is not None
    assert upstream.base_url == "http://managed-server-b:8090"
    assert upstream.api_key is None

    # Saving a managed key and clearing it also stays keyless instead of falling back to env.
    save_provider_config(
        config,
        "llama_cpp",
        HarnessProviderConfigUpdate(api_key="managed-secret"),
        env,
    )
    cleared = save_provider_config(
        config,
        "llama_cpp",
        HarnessProviderConfigUpdate(clear_api_key=True),
        env,
    )
    assert cleared.api_key_configured is False
    assert cleared.managed_api_key_configured is False
    upstream_cleared = resolve_provider_upstream(config, "llama_cpp", env)
    assert upstream_cleared is not None
    assert upstream_cleared.api_key is None

    # Removing the managed config explicitly reverts to both env URL and env key.
    reverted = delete_provider_config(config, "llama_cpp", env)
    assert reverted.source == "env"
    assert reverted.base_url == "http://env-server:8090"
    assert reverted.api_key_configured is True
    assert reverted.managed_api_key_configured is False
    upstream_env = resolve_provider_upstream(config, "llama_cpp", env)
    assert upstream_env is not None
    assert upstream_env.api_key == "env-secret-for-server-a"


def test_provider_configs_do_not_collide_with_sandbox_auth_or_managed_logins(
    tmp_path: Path,
) -> None:
    from tth_types.enums import HarnessKind

    from talktoharnesses.remote.credential_status import credential_statuses

    config = _sandbox_config(tmp_path)
    save_provider_config(
        config,
        "llama_cpp",
        HarnessProviderConfigUpdate(base_url="http://127.0.0.1:8090", api_key="secret"),
        {},
    )
    save_provider_config(
        config,
        "openai",
        HarnessProviderConfigUpdate(api_key="sk-test"),
        {},
    )

    # Host credentials must NOT pick up providers.json as a native sandbox login file,
    # and explicitly clearing TTH_SANDBOX_CREDENTIAL_OPTIONAL must not block tth-harness.
    credentials = config.host_credentials(HarnessKind.HARNESS, {})
    assert credentials.auth_file is None
    assert credentials.api_keys == {}
    assert credentials.problem() is None
    strict_config = SandboxConfig.from_env(
        {"TTH_LOGIN_DIR": str(tmp_path / "logins"), "TTH_SANDBOX_CREDENTIAL_OPTIONAL": ""}
    )
    assert strict_config.credential_optional == frozenset()
    assert strict_config.host_credentials(HarnessKind.HARNESS, {}).problem() is None

    # ManagedLogins.take must not wipe providers.json.
    managed = config.managed_logins()
    assert managed is not None
    assert managed.exists(HarnessKind.HARNESS) is False
    assert managed.take(HarnessKind.HARNESS) is None
    assert (tmp_path / "logins" / "harness" / "providers.json").is_file()

    # CredentialStatus reports authenticated without advertising a single-account sign-out.
    by_kind = {item.kind: item for item in credential_statuses(config, {})}
    harness_status = by_kind[HarnessKind.HARNESS]
    assert harness_status.state == "authenticated"
    assert harness_status.has_managed_login is False
    assert harness_status.can_sign_in is False


def test_provider_configs_validation(tmp_path: Path) -> None:
    config = _sandbox_config(tmp_path)
    with pytest.raises(DomainError):
        save_provider_config(
            config, "unknown_provider", HarnessProviderConfigUpdate(api_key="x"), {}
        )
    with pytest.raises(DomainError):
        save_provider_config(config, "llama_cpp", HarnessProviderConfigUpdate(), {})
    with pytest.raises(DomainError):
        save_provider_config(config, "openai", HarnessProviderConfigUpdate(), {})


async def _call_asgi(
    app: ProviderRelayApp,
    method: str,
    path: str,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    sent: list[MutableMapping[str, Any]] = []
    received = False

    async def receive() -> MutableMapping[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    scope: MutableMapping[str, Any] = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": headers or [],
    }
    await app(scope, receive, send)
    start = next(msg for msg in sent if msg["type"] == "http.response.start")
    status = int(start["status"])
    raw_headers: list[tuple[bytes, bytes]] = list(start.get("headers") or ())
    resp_headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_headers}
    chunks = [bytes(msg.get("body") or b"") for msg in sent if msg["type"] == "http.response.body"]
    return status, resp_headers, b"".join(chunks)


@pytest.mark.asyncio
async def test_provider_relay_allowlist_and_auth_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _sandbox_config(tmp_path)
    save_provider_config(
        config,
        "llama_cpp",
        HarnessProviderConfigUpdate(
            base_url="http://127.0.0.1:8090",
            api_key="host-secret",
        ),
        {},
    )
    save_provider_config(
        config,
        "anthropic",
        HarnessProviderConfigUpdate(api_key="ant-secret"),
        {},
    )
    for var in (
        "TTH_LLAMA_CPP_BASE_URL",
        "TTH_LLAMA_CPP_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    captured: list[httpx.Request] = []

    class _AsyncBytes(httpx.AsyncByteStream):
        def __init__(self, data: bytes) -> None:
            self._data = data

        async def __aiter__(self):
            yield self._data

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=_AsyncBytes(json.dumps({"data": [{"id": "qwen3-32b"}]}).encode("utf-8")),
        )

    app = ProviderRelayApp(
        config,
        transport=httpx.MockTransport(handler),
        loopback_alias="host.docker.internal",
    )

    # 1. Safe catalog listing.
    status, _headers, body = await _call_asgi(app, "GET", "/__tth/provider/_providers")
    assert status == 200
    payload = json.loads(body)
    assert {item["id"] for item in payload["providers"]} == {"llama_cpp", "anthropic"}

    # 2. Disallowed admin endpoint on llama.cpp is denied (403).
    status, _headers, _body = await _call_asgi(
        app, "POST", "/__tth/provider/llama_cpp/models/unload"
    )
    assert status == 403
    status, _headers, _body = await _call_asgi(app, "GET", "/__tth/provider/llama_cpp/slots")
    assert status == 403
    status, _headers, _body = await _call_asgi(
        app, "GET", "/__tth/provider/llama_cpp/v1/models/../../etc/passwd"
    )
    assert status == 403

    # 3. Allowed llama.cpp route rewrites loopback -> host.docker.internal,
    # strips sandbox Authorization, and injects host Bearer key.
    status, _headers, _body = await _call_asgi(
        app,
        "GET",
        "/__tth/provider/llama_cpp/models",
        headers=[(b"authorization", b"Bearer sandbox-spoof")],
    )
    assert status == 200
    assert len(captured) == 1
    assert str(captured[0].url) == "http://host.docker.internal:8090/models"
    assert captured[0].headers["authorization"] == "Bearer host-secret"

    # 4. Anthropic route injects x-api-key and anthropic-version.
    status, _headers, _body = await _call_asgi(
        app,
        "GET",
        "/__tth/provider/anthropic/v1/models",
        headers=[(b"x-api-key", b"spoofed")],
    )
    assert status == 200
    assert str(captured[1].url) == "https://api.anthropic.com/v1/models"
    assert captured[1].headers["x-api-key"] == "ant-secret"
    assert captured[1].headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in captured[1].headers
    assert os.environ.get("ANTHROPIC_API_KEY") is None
    await app.aclose()
    assert app._client is None


@pytest.mark.skipif(sys.platform == "win32", reason="needs Unix sockets")
@pytest.mark.parametrize("has_proc", [True, False])
def test_a_unix_socket_binds_below_a_path_over_the_address_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_proc: bool
) -> None:
    from talktoharnesses.remote import unix_http_relay
    from talktoharnesses.remote.unix_http_relay import bind_unix_socket

    if not has_proc:  # as on macOS
        monkeypatch.setattr(unix_http_relay, "_FD_DIRECTORY", tmp_path / "absent")
    directory = tmp_path / ("state-" + "x" * 120)
    directory.mkdir()
    path = directory / "relay.sock"
    with bind_unix_socket(path):
        assert path.is_socket()
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="needs Unix sockets")
def test_unix_relay_registry_closes_app_client_on_stop(tmp_path: Path) -> None:
    import time

    from talktoharnesses.remote.unix_http_relay import (
        BaseHttpRelayApp,
        Receive,
        Scope,
        Send,
        UnixRelayRegistry,
        json_response,
    )

    closed = False

    class _DummyRelayApp(BaseHttpRelayApp):
        def __init__(self) -> None:
            super().__init__(timeout=httpx.Timeout(5.0))

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            del receive
            if scope["type"] != "http":
                return
            self._http()
            await json_response(send, 200, {"ok": True})

        async def aclose(self) -> None:
            nonlocal closed
            await super().aclose()
            closed = True

    registry = UnixRelayRegistry(socket_filename="dummy.sock", thread_prefix="test-relay")
    registry.ensure(tmp_path, _DummyRelayApp)
    sock_path = tmp_path / "dummy.sock"
    deadline = time.monotonic() + 5.0
    while not sock_path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    registry.stop(tmp_path)
    assert closed
    assert not sock_path.exists()


@pytest.mark.asyncio
async def test_provider_relay_masks_upstream_error_bodies(tmp_path: Path) -> None:
    config = _sandbox_config(tmp_path)
    save_provider_config(
        config,
        "openai",
        HarnessProviderConfigUpdate(api_key="sk-host-secret-123456"),
        {},
    )

    def error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            headers={
                "content-type": "application/json",
                "x-api-key": "sk-host-secret-123456",
            },
            content=json.dumps(
                {
                    "error": {
                        "message": "Incorrect API key provided: sk-host-secret-123456",
                    }
                }
            ).encode("utf-8"),
        )

    app = ProviderRelayApp(config, transport=httpx.MockTransport(error_handler))
    try:
        status, headers, body = await _call_asgi(
            app,
            "POST",
            "/__tth/provider/openai/v1/chat/completions",
            body=b'{"model":"gpt-4.1-mini","messages":[]}',
        )
    finally:
        await app.aclose()

    assert status == 401
    assert json.loads(body) == {"error": "provider_request_failed", "status": 401}
    assert b"sk-host-secret" not in body
    assert "x-api-key" not in headers


@pytest.mark.asyncio
async def test_harness_kind_is_rejected_by_managed_logins_and_login_flows(
    tmp_path: Path,
) -> None:
    from tth_types.enums import HarnessKind
    from tth_types.logins import StartLogin

    from talktoharnesses.remote.login_containers import DockerLoginContainers
    from talktoharnesses.remote.login_flows import LoginFlows

    config = _sandbox_config(tmp_path)
    assert config.managed_logins_for(HarnessKind.HARNESS, {}) is None

    containers = DockerLoginContainers(
        config,
        client_factory=lambda _kind: (_ for _ in ()).throw(
            AssertionError("docker should not be called")
        ),
    )
    flows = LoginFlows(config, containers, environ={})
    with pytest.raises(DomainError) as exc_info:
        await flows.begin(HarnessKind.HARNESS, StartLogin())
    assert exc_info.value.code is ErrorCode.INVALID_STATE

    with pytest.raises(DomainError) as open_exc:
        containers.open(HarnessKind.HARNESS, columns=80, rows=24)
    assert open_exc.value.code is ErrorCode.INVALID_STATE
    assert containers.logout(HarnessKind.HARNESS, b"{}") is False


@pytest.mark.asyncio
async def test_client_provider_methods_validate_and_encode_provider_segment() -> None:
    from talktoharnesses.client import AsyncTalkToHarnessesClient

    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "id": "openai",
                "label": "OpenAI",
                "kind": "cloud",
                "configured": True,
                "source": "managed",
            },
        )

    async with AsyncTalkToHarnessesClient(
        "http://tth.test/v1",
        token="secret-token",
    ) as client:
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            base_url=client._base_url,
            transport=httpx.MockTransport(handler),
        )
        for bad in ("", ".", "..", "../codex", "a/b", "a\\b", "openai\n"):
            with pytest.raises(ValueError, match="Invalid tth-harness provider"):
                await client.save_harness_provider(bad, HarnessProviderConfigUpdate(api_key="k"))
            with pytest.raises(ValueError, match="Invalid tth-harness provider"):
                await client.delete_harness_provider(bad)
        assert requested_urls == []

        await client.save_harness_provider("openai?x=1#f", HarnessProviderConfigUpdate(api_key="k"))
        await client.delete_harness_provider("openai?x=1#f")

    assert requested_urls == [
        "http://tth.test/v1/credentials/harness/providers/openai%3Fx%3D1%23f",
        "http://tth.test/v1/credentials/harness/providers/openai%3Fx%3D1%23f",
    ]


def test_provider_base_url_rejects_embedded_credentials_and_host_header_omits_userinfo(
    tmp_path: Path,
) -> None:
    from pydantic import ValidationError

    from talktoharnesses.remote.unix_http_relay import _host_header

    with pytest.raises(ValidationError, match="embedded credentials"):
        HarnessProviderConfigUpdate(base_url="http://admin:secret@127.0.0.1:8090")

    # Malformed or credential-bearing env URL is never exposed in status or resolved.
    config = _sandbox_config(tmp_path)
    statuses = {
        item.id: item
        for item in list_provider_statuses(
            config, {"TTH_LLAMA_CPP_BASE_URL": "http://admin:secret@127.0.0.1:8090"}
        )
    }
    assert statuses["llama_cpp"].configured is False
    assert statuses["llama_cpp"].base_url is None
    assert (
        resolve_provider_upstream(
            config, "llama_cpp", {"TTH_LLAMA_CPP_BASE_URL": "http://admin:secret@127.0.0.1:8090"}
        )
        is None
    )

    assert _host_header("http://admin:secret@127.0.0.1:8090") == "127.0.0.1:8090"
    assert _host_header("http://[::1]:8090") == "[::1]:8090"
    assert _host_header("https://localhost") == "localhost"

    # Partial updates to a legacy stored config with an invalid/credential-bearing
    # base_url must not re-persist the bad URL.
    store_file = tmp_path / "logins" / "harness" / "providers.json"
    store_file.parent.mkdir(parents=True, exist_ok=True)
    store_file.write_text(
        json.dumps(
            {
                "providers": {
                    "llama_cpp": {
                        "base_url": "http://admin:secret@127.0.0.1:8090",
                        "api_key": "old-key",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(DomainError) as exc_info:
        save_provider_config(
            config,
            "llama_cpp",
            HarnessProviderConfigUpdate(api_key="new-key"),
            {},
        )
    assert exc_info.value.code is ErrorCode.INVALID_STATE


@pytest.mark.skipif(sys.platform == "win32", reason="needs Unix sockets")
@pytest.mark.asyncio
async def test_unix_http_relay_strips_sandbox_headers_colliding_with_injected_headers(
    tmp_path: Path,
) -> None:
    from tth_types.harness import HarnessMcpHeader, HarnessMcpServer

    from talktoharnesses.remote.mcp_relay import McpRelayApp, register_mcp_servers

    seen_headers: list[tuple[str, str]] = []

    class _AsyncBytes(httpx.AsyncByteStream):
        def __init__(self, data: bytes) -> None:
            self._data = data

        async def __aiter__(self):
            yield self._data

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.extend(request.headers.multi_items())
        return httpx.Response(200, stream=_AsyncBytes(b'{"ok": true}'))

    (virtual,) = register_mcp_servers(
        tmp_path,
        "seed",
        (
            HarnessMcpServer(
                name="custom",
                url="http://upstream.example/mcp",
                headers=(HarnessMcpHeader(name="X-MCP-Token", value="real-host-token"),),
            ),
        ),
    )
    app = McpRelayApp(tmp_path, transport=httpx.MockTransport(handler))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://relay"
        ) as client:
            response = await client.post(
                httpx.URL(virtual.url).path,
                headers={"X-MCP-Token": "spoofed-sandbox-token", "X-Safe": "keep"},
                content=b"{}",
            )
    finally:
        await app.aclose()

    assert response.status_code == 200
    token_values = [value for name, value in seen_headers if name.lower() == "x-mcp-token"]
    assert token_values == ["real-host-token"]
    assert any(name.lower() == "x-safe" and value == "keep" for name, value in seen_headers)


def test_the_loopback_relay_answers_only_with_its_secret(tmp_path: Path) -> None:
    config = _sandbox_config(tmp_path)
    save_provider_config(
        config,
        "llama_cpp",
        HarnessProviderConfigUpdate(base_url="http://127.0.0.1:1"),
        {},
    )
    relay = LoopbackProviderRelay(config)
    address = relay.ensure()
    try:
        assert relay.ensure() == address
        url = httpx.URL(address + "/_providers")
        with httpx.Client(trust_env=False, timeout=10.0) as client:
            allowed = client.get(url)
            anonymous = client.get(url.copy_with(userinfo=b""))
            guessed = client.get(url.copy_with(username="tth", password="wrong"))
        assert "llama_cpp" in {item["id"] for item in allowed.json()["providers"]}
        assert (anonymous.status_code, guessed.status_code) == (401, 401)
    finally:
        relay.stop()
    with pytest.raises(httpx.ConnectError), httpx.Client(trust_env=False, timeout=10.0) as client:
        client.get(url)


def test_loopback_relay_refuses_ensure_after_stop(tmp_path: Path) -> None:
    from talktoharnesses.remote.provider_relay import ProviderRelayClosedError

    config = _sandbox_config(tmp_path)
    relay = LoopbackProviderRelay(config)
    relay.stop()
    before_threads = {
        t.ident for t in threading.enumerate() if t.name == "tth-provider-relay-loopback"
    }
    with pytest.raises(ProviderRelayClosedError):
        relay.ensure()
    after_threads = {
        t.ident for t in threading.enumerate() if t.name == "tth-provider-relay-loopback"
    }
    assert relay._server is None
    assert after_threads == before_threads


def test_provider_saves_do_not_overwrite_each_other(tmp_path: Path) -> None:
    config = _sandbox_config(tmp_path)
    providers = ("openai", "anthropic", "groq", "openrouter")

    def save(provider: str) -> None:
        for number in range(5):
            save_provider_config(
                config, provider, HarnessProviderConfigUpdate(api_key=f"sk-{number}"), {}
            )

    threads = [threading.Thread(target=save, args=(provider,)) for provider in providers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert {item["id"] for item in configured_provider_descriptors(config, {})} >= set(providers)
