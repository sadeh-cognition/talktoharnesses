"""SandboxConfig/SandboxManager and remote-registry cutover tests (no Docker)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from asgiref.sync import async_to_sync, sync_to_async
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.sandbox import SandboxStatus
from tth_types.split_api import SplitHealth

from talktoharnesses.domain.errors import SandboxReplacementDeferred
from talktoharnesses.providers.registry import AdapterRegistry
from talktoharnesses.remote.adapter import RemoteHarnessAdapter
from talktoharnesses.remote.docker_ops import container_otlp_endpoint
from talktoharnesses.remote.registry import build_remote_adapter_registry
from talktoharnesses.remote.sandbox import (
    TOOLCHAIN_ENV,
    SandboxConfig,
    SandboxManager,
    SandboxRecordData,
    SplitEndpoint,
    WorkspaceSetupFailed,
    WorkspaceSetupOutcome,
    WorkspaceSetupStarted,
    ensure_docker_cli_available,
)
from talktoharnesses.remote.sandbox_auth import AUTH_FILE_DEFAULTS, seed_auth_file
from talktoharnesses.remote.sandbox_rtk import (
    RTK_INIT_SPECS,
    rtk_init_command,
    seed_rtk_config,
)


def _split_health(*, sessions: int) -> bytes:
    """What a split answers on ``/v1/health`` while it holds ``sessions`` sessions."""
    return (
        SplitHealth(
            kind=HarnessKind.GROK, split_version="1", tth_types_version="1", sessions=sessions
        )
        .model_dump_json()
        .encode()
    )


class FakeStore:
    """In-memory SandboxStore capturing every upsert."""

    def __init__(self) -> None:
        self.records: dict[HarnessKind, SandboxRecordData] = {}
        self.upserts: list[SandboxRecordData] = []

    async def get(self, scope: str) -> SandboxRecordData | None:
        return next((row for row in self.records.values() if row.container_name == scope), None)

    async def upsert(self, record: SandboxRecordData) -> None:
        self.records[record.kind] = record
        self.upserts.append(record)

    async def reserve(self, record: SandboxRecordData) -> SandboxRecordData:
        existing = self.records.get(record.kind)
        if existing is not None:
            return existing
        self.records[record.kind] = record
        return record

    async def delete(self, scope: str) -> None:
        self.records = {
            kind: row for kind, row in self.records.items() if row.container_name != scope
        }


def _spawnable_manager(
    monkeypatch: pytest.MonkeyPatch,
    *,
    store: FakeStore | None = None,
    config: SandboxConfig | None = None,
) -> tuple[SandboxManager, list[tuple[str, Any]]]:
    """Manager whose Docker interactions are recorded instead of executed."""
    manager = SandboxManager(config or SandboxConfig.from_env({}), store=store)
    calls: list[tuple[str, Any]] = []

    def ensure_image(kind: HarnessKind) -> None:
        calls.append(("ensure_image", kind))

    def ensure_container(kind: HarnessKind, token: str) -> None:
        calls.append(("ensure_container", (kind, token)))

    async def wait_healthy(kind: HarnessKind, base_url: str) -> None:
        calls.append(("wait_healthy", (kind, base_url)))

    async def endpoint_healthy(kind: HarnessKind, endpoint: Any) -> bool:
        return True

    def container_running(name: str) -> bool:
        return True

    monkeypatch.setattr(manager, "_ensure_image", ensure_image)
    monkeypatch.setattr(manager, "_ensure_container", ensure_container)
    monkeypatch.setattr(manager, "_wait_healthy", wait_healthy)
    monkeypatch.setattr(manager, "_endpoint_healthy", endpoint_healthy)
    monkeypatch.setattr(manager, "_container_running", container_running)
    return manager, calls


async def test_endpoint_spawns_on_demand_and_persists_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    manager, calls = _spawnable_manager(monkeypatch, store=store)

    endpoint = await manager.endpoint(HarnessKind.GROK)

    assert endpoint.base_url == "http://127.0.0.1:8111"
    assert endpoint.token
    assert [name for name, _ in calls] == ["ensure_image", "ensure_container", "wait_healthy"]
    record = store.records[HarnessKind.GROK]
    assert record.status == "ready"
    assert record.container_name == "tth-grok"
    assert record.host_port == 8111
    assert record.split_token == endpoint.token
    assert record.last_ready_at is not None
    # Statuses were written in order: preparing, then ready.
    assert [r.status for r in store.upserts] == ["preparing", "ready"]

    # Second resolution is served from the cache without touching Docker.
    calls.clear()
    assert await manager.endpoint(HarnessKind.GROK) is endpoint
    assert calls == []


async def test_endpoint_reuses_persisted_token_on_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    now = datetime.now(UTC)
    store.records[HarnessKind.GROK] = SandboxRecordData(
        kind=HarnessKind.GROK,
        container_name="tth-grok",
        image="tth-grok:latest",
        host_port=8111,
        base_url="http://127.0.0.1:8111",
        split_token="persisted-token",
        status="ready",
        created_at=now,
        updated_at=now,
        last_ready_at=now,
    )
    manager, calls = _spawnable_manager(monkeypatch, store=store)

    endpoint = await manager.endpoint(HarnessKind.GROK)

    assert endpoint.token == "persisted-token"
    ensure_calls = [args for name, args in calls if name == "ensure_container"]
    assert ensure_calls == [(HarnessKind.GROK, "persisted-token")]
    assert store.records[HarnessKind.GROK].created_at == now


async def test_cached_endpoint_is_reprepared_when_health_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, calls = _spawnable_manager(monkeypatch, store=FakeStore())
    first = await manager.endpoint(HarnessKind.GROK)
    calls.clear()

    async def unhealthy(kind: HarnessKind, endpoint: Any) -> bool:
        return False

    monkeypatch.setattr(manager, "_endpoint_healthy", unhealthy)
    second = await manager.endpoint(HarnessKind.GROK)

    assert second is not first
    assert [name for name, _ in calls] == ["ensure_image", "ensure_container", "wait_healthy"]


async def test_cached_endpoint_does_not_copy_rotated_host_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text("first", encoding="utf-8")
    config = SandboxConfig(auth_files={HarnessKind.GROK: str(auth_file)})
    manager, calls = _spawnable_manager(monkeypatch, store=FakeStore(), config=config)
    first = await manager.endpoint(HarnessKind.GROK)
    calls.clear()

    auth_file.write_text("rotated-credentials", encoding="utf-8")
    second = await manager.endpoint(HarnessKind.GROK)

    assert second is first
    assert calls == []


async def test_prepare_failure_marks_record_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    manager, _ = _spawnable_manager(monkeypatch, store=store)

    def boom(kind: HarnessKind) -> None:
        raise DomainError(
            ErrorCode.SANDBOX_UNAVAILABLE,
            "build failed",
            details={"kind": kind.value, "reason": "image_build_failed"},
        )

    monkeypatch.setattr(manager, "_ensure_image", boom)

    with pytest.raises(DomainError) as excinfo:
        await manager.endpoint(HarnessKind.GROK)

    assert excinfo.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert excinfo.value.details["reason"] == "image_build_failed"
    assert store.records[HarnessKind.GROK].status == "failed"

    # A later call retries the preparation instead of caching the failure.
    calls_after: list[HarnessKind] = []
    monkeypatch.setattr(manager, "_ensure_image", calls_after.append)
    endpoint = await manager.endpoint(HarnessKind.GROK)
    assert calls_after == [HarnessKind.GROK]
    assert endpoint.base_url == "http://127.0.0.1:8111"
    assert store.records[HarnessKind.GROK].status == "ready"


async def test_slow_prepare_raises_sandbox_preparing_then_attaches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    config = SandboxConfig.from_env({}).model_copy(update={"prepare_grace": 0.05})
    manager, _ = _spawnable_manager(monkeypatch, store=store, config=config)
    release = asyncio.Event()
    prepares = 0

    async def slow_wait(kind: HarnessKind, base_url: str) -> None:
        nonlocal prepares
        prepares += 1
        await release.wait()

    monkeypatch.setattr(manager, "_wait_healthy", slow_wait)

    with pytest.raises(DomainError) as excinfo:
        await manager.endpoint(HarnessKind.GROK)
    assert excinfo.value.code is ErrorCode.SANDBOX_PREPARING

    release.set()
    endpoint = await manager.endpoint(HarnessKind.GROK)
    assert endpoint.base_url == "http://127.0.0.1:8111"
    # The retry joined the in-flight preparation instead of starting another.
    assert prepares == 1


async def test_start_preparing_returns_at_once_and_status_follows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    manager, _ = _spawnable_manager(monkeypatch, store=store)
    assert await manager.status(HarnessKind.GROK) == SandboxStatus(state="stopped")
    release = asyncio.Event()
    prepares = 0

    async def slow_wait(kind: HarnessKind, base_url: str) -> None:
        nonlocal prepares
        prepares += 1
        await release.wait()

    monkeypatch.setattr(manager, "_wait_healthy", slow_wait)

    await manager.start_preparing(HarnessKind.GROK)
    await manager.start_preparing(HarnessKind.GROK)
    assert await manager.status(HarnessKind.GROK) == SandboxStatus(state="preparing")

    release.set()
    endpoint = await manager.endpoint(HarnessKind.GROK)
    assert endpoint.base_url == "http://127.0.0.1:8111"
    # Both starts and the endpoint shared one preparation.
    assert prepares == 1
    assert await manager.status(HarnessKind.GROK) == SandboxStatus(state="ready")


async def test_a_preparation_outlives_the_request_that_started_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Behind a synchronous middleware (OpenTelemetry's), a request's database
    calls run on a thread that is gone once it is answered; the preparation it
    started still records the sandbox."""

    class DatabaseStore(FakeStore):
        async def upsert(self, record: SandboxRecordData) -> None:
            await sync_to_async(lambda: None, thread_sensitive=True)()
            await super().upsert(record)

    store = DatabaseStore()
    manager, _ = _spawnable_manager(monkeypatch, store=store)
    release = asyncio.Event()

    async def slow_wait(kind: HarnessKind, base_url: str) -> None:
        await release.wait()

    monkeypatch.setattr(manager, "_wait_healthy", slow_wait)

    def request() -> None:
        async_to_sync(manager.start_preparing)(HarnessKind.GROK)

    await sync_to_async(request, thread_sensitive=True)()
    release.set()
    await asyncio.wait({manager._prepare_tasks[HarnessKind.GROK]})

    assert await manager.status(HarnessKind.GROK) == SandboxStatus(state="ready")
    assert store.records[HarnessKind.GROK].status == "ready"


async def test_status_reports_the_latest_preparations_failure_until_one_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    manager, _ = _spawnable_manager(monkeypatch, store=store)

    def boom(kind: HarnessKind) -> None:
        raise DomainError(ErrorCode.SANDBOX_UNAVAILABLE, "build failed")

    monkeypatch.setattr(manager, "_ensure_image", boom)
    await manager.start_preparing(HarnessKind.GROK)
    await asyncio.wait([manager._prepare_tasks[HarnessKind.GROK]])
    assert await manager.status(HarnessKind.GROK) == SandboxStatus(
        state="failed", error="build failed"
    )

    built: list[HarnessKind] = []
    monkeypatch.setattr(manager, "_ensure_image", built.append)
    await manager.endpoint(HarnessKind.GROK)
    assert built == [HarnessKind.GROK]
    assert await manager.status(HarnessKind.GROK) == SandboxStatus(state="ready")


async def test_endpoint_rejects_paths_outside_mount_roots(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = SandboxConfig(mount_roots=(str(tmp_path),))
    manager, calls = _spawnable_manager(monkeypatch, config=config)

    with pytest.raises(DomainError) as excinfo:
        await manager.endpoint(HarnessKind.GROK, ("/srv/elsewhere",))

    assert excinfo.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED
    assert excinfo.value.details["reason"] == "path_not_mounted"
    assert excinfo.value.details["path"] == "/srv/elsewhere"
    assert excinfo.value.details["mount_roots"] == [str(tmp_path)]
    # Rejected before any Docker work.
    assert calls == []

    endpoint = await manager.endpoint(HarnessKind.GROK, (str(tmp_path / "project"),))
    assert endpoint.base_url == "http://127.0.0.1:8111"


@pytest.mark.parametrize(
    ("kind", "security_opt", "pids"),
    [
        # Every kind gets the same pid headroom for its multi-threaded CLI.
        (HarnessKind.GROK, ["no-new-privileges:true"], 2048),
        # Codex runs its own nested sandbox.
        (HarnessKind.CODEX, ["no-new-privileges:true", "seccomp=unconfined"], 2048),
        (HarnessKind.CLAUDE, ["no-new-privileges:true"], 2048),
    ],
    ids=["grok", "codex-nested-sandbox", "claude"],
)
def test_create_unscoped_container(
    tmp_path: Path, kind: HarnessKind, security_opt: list[str], pids: int
) -> None:
    runs: list[dict[str, Any]] = []

    class Containers:
        def run(self, image: str, **kwargs: Any) -> None:
            runs.append({"image": image, **kwargs})

    def mount_type(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    manager = SandboxManager(SandboxConfig(mount_roots=(str(tmp_path),)))
    client: Any = SimpleNamespace(containers=Containers())
    manager._create_container(
        client,
        mount_type,
        kind=kind,
        name=f"tth-{kind.value}",
        image=f"tth-{kind.value}:latest",
        environment={"TTH_SPLIT_TOKEN": "tok"},
    )

    assert len(runs) == 1
    # Roots are always bind-mounted.
    assert {
        "target": str(tmp_path),
        "source": str(tmp_path),
        "type": "bind",
        "read_only": False,
    } in runs[0]["mounts"]
    assert runs[0]["security_opt"] == security_opt
    assert runs[0]["pids_limit"] == pids
    # An unscoped container has no network.
    assert runs[0]["network_disabled"] is True
    assert "extra_hosts" not in runs[0]


async def test_two_managers_sharing_one_store_reuse_one_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent workers must adopt one split token, not recreate each other's container."""
    store = FakeStore()
    manager_a, calls_a = _spawnable_manager(monkeypatch, store=store)
    manager_b, calls_b = _spawnable_manager(monkeypatch, store=store)

    first, second = await asyncio.gather(
        manager_a.endpoint(HarnessKind.GROK), manager_b.endpoint(HarnessKind.GROK)
    )

    assert first.token == second.token
    container_tokens = {
        args[1]
        for calls in (calls_a, calls_b)
        for name, args in calls
        if name == "ensure_container"
    }
    assert container_tokens == {first.token}
    assert store.records[HarnessKind.GROK].split_token == first.token


async def test_wait_healthy_requires_matching_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 200 from the wrong split (or a leftover process) must not mark ready."""
    reported_kind = "cursor"

    class FakeResponse:
        status_code = 200

        @property
        def content(self) -> bytes:
            return json.dumps({"kind": reported_kind}).encode()

    class FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def get(self, path: str) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    config = SandboxConfig(health_timeout=0.05, health_poll_interval=0.01)
    manager = SandboxManager(config)

    with pytest.raises(DomainError) as excinfo:
        await manager._wait_healthy(HarnessKind.GROK, "http://127.0.0.1:1")
    assert excinfo.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert "kind mismatch" in excinfo.value.details["last_error"]

    reported_kind = "grok"
    await manager._wait_healthy(HarnessKind.GROK, "http://127.0.0.1:1")


def test_environment_passthrough_cannot_override_managed_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TTH_SPLIT_TOKEN", "operator-token")
    monkeypatch.setenv("XAI_API_KEY", "provider")
    config = SandboxConfig.from_env(
        {"TTH_SANDBOX_ENV_GROK": "TTH_SPLIT_TOKEN,OTEL_EXPORTER_OTLP_HEADERS,XAI_API_KEY"}
    )
    manager = SandboxManager(config)

    environment = manager._environment(HarnessKind.GROK, "minted-token")

    assert environment["TTH_SPLIT_TOKEN"] == "minted-token"
    assert "XAI_API_KEY" not in environment


async def test_concurrent_endpoint_calls_share_one_prepare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _ = _spawnable_manager(monkeypatch, store=FakeStore())
    prepares = 0

    async def counting_wait(kind: HarnessKind, base_url: str) -> None:
        nonlocal prepares
        prepares += 1
        await asyncio.sleep(0)

    monkeypatch.setattr(manager, "_wait_healthy", counting_wait)

    first, second = await asyncio.gather(
        manager.endpoint(HarnessKind.GROK), manager.endpoint(HarnessKind.GROK)
    )
    assert first == second
    assert prepares == 1


def test_ensure_docker_cli_available_returns_the_docker_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", {"docker": "/usr/local/bin/docker"}.get)

    assert ensure_docker_cli_available(None) == "/usr/local/bin/docker"


@pytest.mark.parametrize(
    ("kind", "details"),
    [
        (None, {"reason": "docker_unavailable"}),
        (HarnessKind.GROK, {"reason": "docker_unavailable", "kind": "grok"}),
    ],
    ids=["fails-closed", "fails-closed-with-kind"],
)
def test_ensure_docker_cli_available_fails_closed_without_docker(
    monkeypatch: pytest.MonkeyPatch, kind: HarnessKind | None, details: dict[str, str]
) -> None:
    monkeypatch.setattr(shutil, "which", {}.get)

    with pytest.raises(DomainError) as excinfo:
        ensure_docker_cli_available(kind)

    assert excinfo.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert excinfo.value.details == details


def test_missing_build_context_raises_actionable_error(tmp_path: Path) -> None:
    manager = SandboxManager(SandboxConfig.from_env({}))

    # The editable-install repo root actually has the build contexts, so fake
    # the package location to prove the wheel-install failure mode.
    import talktoharnesses as pkg

    original = pkg.__file__
    try:
        pkg.__file__ = str(tmp_path / "lib" / "talktoharnesses" / "__init__.py")
        with pytest.raises(DomainError) as excinfo:
            manager._resolve_build_root(HarnessKind.GROK)
    finally:
        pkg.__file__ = original

    assert excinfo.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert excinfo.value.details["reason"] == "build_context_missing"


async def test_running_endpoint_never_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    manager, calls = _spawnable_manager(monkeypatch, store=store)

    # No record: not running, and nothing was spawned.
    assert await manager.running_endpoint(HarnessKind.GROK) is None
    assert calls == []

    # A cached endpoint still checks Docker but never spawns.
    endpoint = await manager.endpoint(HarnessKind.GROK)
    calls.clear()
    assert await manager.running_endpoint(HarnessKind.GROK) == endpoint
    assert calls == []


def test_config_from_env_uses_default_ports() -> None:
    config = SandboxConfig.from_env({})
    assert config.ports[HarnessKind.CLAUDE] == 8114
    assert config.ports[HarnessKind.GROK] == 8111


def test_config_from_env_reads_ports_tag_and_passthrough() -> None:
    config = SandboxConfig.from_env(
        {
            "TTH_SPLIT_PORT_GROK": "9111",
            "TTH_SANDBOX_IMAGE_TAG": "v2",
            "HOME": "/home/agent-host",
            "TTH_SANDBOX_ENV_GROK": "XAI_API_KEY, EXTRA_KEY",
        }
    )
    assert config.ports[HarnessKind.GROK] == 9111
    assert config.image_tag == "v2"
    assert config.mount_roots == ("/home/agent-host/dev",)
    assert config.env_passthrough[HarnessKind.GROK] == ("XAI_API_KEY", "EXTRA_KEY")
    assert config.forward_otel_headers is False


@pytest.mark.parametrize(
    ("environ", "mount_roots"),
    [
        ({}, ()),
        (
            {
                "HOME": "/home/agent-host",
                "TTH_SANDBOX_MOUNT_ROOTS": "/srv/projects: /home/agent-host/work :",
            },
            ("/srv/projects", "/home/agent-host/work"),
        ),
        ({"HOME": "/home/agent-host", "TTH_SANDBOX_MOUNT_ROOTS": ""}, ()),
    ],
    ids=["without-home-mounts-nothing", "explicit-roots", "empty-roots-mount-nothing"],
)
def test_config_from_env_reads_mount_roots(
    environ: dict[str, str], mount_roots: tuple[str, ...]
) -> None:
    assert SandboxConfig.from_env(environ).mount_roots == mount_roots


def test_config_from_env_discovers_provider_auth_files(tmp_path: Path) -> None:
    expected: dict[HarnessKind, str] = {}
    for kind, spec in AUTH_FILE_DEFAULTS.items():
        auth_file = tmp_path / spec.default_relative_path
        auth_file.parent.mkdir(parents=True, exist_ok=True)
        auth_file.write_text(f"test-{kind.value}-auth", encoding="utf-8")
        expected[kind] = str(auth_file)

    environ = {"HOME": str(tmp_path)}
    config = SandboxConfig.from_env(environ)

    # Default logins are looked up on use, not frozen at startup.
    assert config.auth_files == {}
    assert {kind: config.auth_file(kind, environ) for kind in AUTH_FILE_DEFAULTS} == expected
    assert config.auth_file(HarnessKind.HARNESS, environ) is None


def test_config_from_env_warns_about_an_explicit_auth_file_that_is_missing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = tmp_path / "missing.json"

    config = SandboxConfig.from_env(
        {"HOME": str(tmp_path), "TTH_SANDBOX_CLAUDE_AUTH_FILE": str(missing)}
    )

    # Kept, so the kind fails with auth_file_missing instead of using an API key.
    assert config.auth_files[HarnessKind.CLAUDE] == str(missing)
    assert f"TTH_SANDBOX_CLAUDE_AUTH_FILE points at {missing}" in caplog.text


def test_config_from_env_auth_file_overrides(tmp_path: Path) -> None:
    default_cursor_auth = tmp_path / ".config" / "cursor" / "auth.json"
    default_cursor_auth.parent.mkdir(parents=True)
    default_cursor_auth.write_text("default-auth", encoding="utf-8")
    custom_grok_auth = tmp_path / "custom-grok-auth.json"

    config = SandboxConfig.from_env(
        {
            "HOME": str(tmp_path),
            "TTH_SANDBOX_GROK_AUTH_FILE": str(custom_grok_auth),
            "TTH_SANDBOX_CURSOR_AUTH_FILE": "",
        }
    )

    assert config.auth_files.get(HarnessKind.GROK) == str(custom_grok_auth)
    assert HarnessKind.CURSOR not in config.auth_files


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "http://host.docker.internal:4318"),
        ("", "http://host.docker.internal:4318"),
        ("   ", "http://host.docker.internal:4318"),
        ("false", "false"),
        ("0", "0"),
        ("http://localhost:4318", "http://host.docker.internal:4318"),
        ("http://127.0.0.1:4319/v1/traces", "http://host.docker.internal:4319/v1/traces"),
        ("http://localhost/v1", "http://host.docker.internal/v1"),
        ("https://collector.example.com:443", "https://collector.example.com:443"),
        ("  http://localhost:4318  ", "http://host.docker.internal:4318"),
    ],
)
def test_container_otlp_endpoint_rewrite(raw: str | None, expected: str) -> None:
    assert container_otlp_endpoint(raw) == expected


def test_environment_always_manages_otel_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = SandboxManager(SandboxConfig.from_env({}))
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_HEADERS", raising=False)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "proxy-name")

    environment = manager._environment(HarnessKind.CLAUDE, "tok")
    assert environment["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://host.docker.internal:4318"
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in environment
    # Each split bakes its own service name; the proxy's must not leak in.
    assert "OTEL_SERVICE_NAME" not in environment

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4319")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "authorization=Bearer x")
    environment = manager._environment(HarnessKind.CLAUDE, "tok")
    assert environment["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://host.docker.internal:4319"
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in environment

    opted_in = SandboxManager(SandboxConfig.from_env({"TTH_SANDBOX_FORWARD_OTEL_HEADERS": "1"}))
    environment = opted_in._environment(HarnessKind.CLAUDE, "tok")
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in environment

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "0")
    environment = manager._environment(HarnessKind.CLAUDE, "tok")
    assert environment["OTEL_EXPORTER_OTLP_ENDPOINT"] == "0"


def test_container_match_checks_managed_runtime_configuration(tmp_path: Path) -> None:
    config = SandboxConfig(
        ports={HarnessKind.GROK: 9111},
        image_tag="latest",
        mount_roots=(str(tmp_path),),
        env_passthrough={HarnessKind.GROK: ("XAI_API_KEY",)},
    )
    manager = SandboxManager(config)
    container: Any = SimpleNamespace(
        image=SimpleNamespace(tags=["tth-grok:latest"]),
        attrs={
            "Config": {
                "Env": [
                    "TTH_SPLIT_TOKEN=split",
                    "XAI_API_KEY=provider",
                    "OTEL_EXPORTER_OTLP_ENDPOINT=http://host.docker.internal:4318",
                    *(f"{name}={value}" for name, value in TOOLCHAIN_ENV.items()),
                ]
            },
            "HostConfig": {
                "CapDrop": ["ALL"],
                "PortBindings": {"8010/tcp": [{"HostIp": "127.0.0.1", "HostPort": "9111"}]},
                "SecurityOpt": ["no-new-privileges:true"],
                "PidsLimit": 2048,
                "Memory": 4 * 1024**3,
                "ExtraHosts": [],
                "NetworkMode": "none",
            },
            "Mounts": [
                {
                    "Destination": "/home/agent",
                    "Name": "tth-grok-home",
                    "Type": "volume",
                    "Source": "/var/lib/docker/volumes/tth-grok-home/_data",
                },
                {
                    "Destination": "/data",
                    "Name": "tth-grok-data",
                    "Type": "volume",
                    "Source": "/var/lib/docker/volumes/tth-grok-data/_data",
                },
                {
                    "Destination": str(tmp_path),
                    "Type": "bind",
                    "Source": "/run/desktop/mnt/host/rewritten-projects-path",
                },
            ],
        },
    )

    def matches(
        *,
        image: str = "tth-grok:latest",
        token: str = "split",
        otlp_endpoint: str = "http://host.docker.internal:4318",
    ) -> bool:
        return manager._container_matches(
            container,
            HarnessKind.GROK,
            image=image,
            name="tth-grok",
            environment={
                "TTH_SPLIT_TOKEN": token,
                "XAI_API_KEY": "provider",
                "OTEL_EXPORTER_OTLP_ENDPOINT": otlp_endpoint,
                **TOOLCHAIN_ENV,
            },
        )

    assert matches()
    assert not matches(image="tth-grok:v2")

    container.attrs["HostConfig"]["PortBindings"]["8010/tcp"][0]["HostPort"] = "9222"
    assert not matches()
    container.attrs["HostConfig"]["PortBindings"]["8010/tcp"][0]["HostPort"] = "9111"

    container.attrs["Mounts"][0]["Name"] = "other-home"
    assert not matches()
    container.attrs["Mounts"][0]["Name"] = "tth-grok-home"

    container.attrs["Mounts"][2]["Destination"] = "/other-projects"
    assert not matches()
    container.attrs["Mounts"][2]["Destination"] = str(tmp_path)

    container.attrs["HostConfig"]["SecurityOpt"] = []
    assert not matches()
    container.attrs["HostConfig"]["SecurityOpt"] = ["no-new-privileges:true"]

    # A container created with the old 512-pid budget is recreated.
    container.attrs["HostConfig"]["PidsLimit"] = 512
    assert not matches()
    container.attrs["HostConfig"]["PidsLimit"] = 2048

    # A container created with a different memory budget is recreated.
    container.attrs["HostConfig"]["Memory"] = 8 * 1024**3
    assert not matches()
    container.attrs["HostConfig"]["Memory"] = 4 * 1024**3

    assert not matches(token="changed")

    # OTel endpoint drift or a missing host-gateway mapping forces recreation.
    assert not matches(otlp_endpoint="http://host.docker.internal:9999")
    container.attrs["HostConfig"]["ExtraHosts"] = ["host.docker.internal:host-gateway"]
    assert not matches()
    container.attrs["HostConfig"]["ExtraHosts"] = []

    # A container from before the toolchain rollout carries none of the cache vars.
    env_lines = container.attrs["Config"]["Env"]
    assert "UV_PYTHON_INSTALL_DIR" in TOOLCHAIN_ENV
    container.attrs["Config"]["Env"] = [
        line for line in env_lines if not line.startswith("UV_PYTHON_INSTALL_DIR=")
    ]
    assert not matches()
    container.attrs["Config"]["Env"] = env_lines
    assert matches()


@pytest.mark.parametrize(
    ("kind", "target_directory", "target_filename"),
    [
        (HarnessKind.GROK, "/home/agent/.grok", "auth.json"),
        (HarnessKind.CURSOR, "/home/agent/.config/cursor", "auth.json"),
        (HarnessKind.CODEX, "/home/agent/.codex", "auth.json"),
        (HarnessKind.CLAUDE, "/home/agent/.claude", ".credentials.json"),
        (HarnessKind.OPENCODE, "/home/agent/.local/share/opencode", "auth.json"),
        (HarnessKind.PRIME_AGENT, "/home/agent/.prime/agent", "auth.json"),
        (HarnessKind.MUSE, "/home/agent/.config/muse", "auth.json"),
        (
            HarnessKind.ANTIGRAVITY,
            "/home/agent/.gemini/antigravity-cli",
            "antigravity-oauth-token",
        ),
    ],
)
def test_seed_provider_auth_copies_only_auth_file(
    tmp_path: Path,
    kind: HarnessKind,
    target_directory: str,
    target_filename: str,
) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text("test-auth", encoding="utf-8")
    calls: list[dict[str, Any]] = []

    class Containers:
        def run(self, image: str, **kwargs: Any) -> None:
            calls.append({"image": image, **kwargs})

    def mount_type(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    client: Any = SimpleNamespace(containers=Containers())
    seed_auth_file(
        client,
        mount_type,
        kind=kind,
        image=f"tth-{kind.value}:latest",
        auth_file=str(auth_file),
        home_volume=f"tth-{kind.value}-home",
        daemon_source="/daemon/view/auth.json",
    )

    assert len(calls) == 1
    assert calls[0]["image"] == f"tth-{kind.value}:latest"
    assert target_directory in calls[0]["command"][2]
    assert target_filename in calls[0]["command"][2]
    assert "chmod(0o600)" in calls[0]["command"][2]
    assert calls[0]["mounts"] == [
        {
            "target": f"/seed/{target_filename}",
            # The daemon binds its own view of the proxy's file.
            "source": "/daemon/view/auth.json",
            "type": "bind",
            "read_only": True,
        },
        {
            "target": "/home/agent",
            "source": f"tth-{kind.value}-home",
            "type": "volume",
        },
    ]
    assert calls[0]["network_disabled"] is True
    assert calls[0]["remove"] is True


def test_seed_provider_auth_rejects_missing_configured_file(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing.json")

    with pytest.raises(DomainError) as excinfo:
        seed_auth_file(
            SimpleNamespace(),
            SimpleNamespace(),
            kind=HarnessKind.GROK,
            image="tth-grok:latest",
            auth_file=missing,
            home_volume="tth-grok-home",
            daemon_source=missing,
        )

    assert excinfo.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert excinfo.value.details == {"kind": "grok", "reason": "auth_file_missing", "path": missing}


@pytest.mark.parametrize(
    ("kind", "directories", "init_args", "rules_file"),
    [
        (HarnessKind.CODEX, [".codex"], ["--codex"], ".codex/AGENTS.md"),
        (HarnessKind.GROK, [".codex", ".grok"], ["--codex"], ".grok/AGENTS.md"),
        (HarnessKind.MUSE, [".codex", ".config/muse"], ["--codex"], ".config/muse/AGENTS.md"),
        (HarnessKind.ANTIGRAVITY, [".codex", ".gemini"], ["--codex"], ".gemini/GEMINI.md"),
        (HarnessKind.CURSOR, [".claude", ".cursor"], ["--agent", "cursor", "--auto-patch"], None),
        (
            HarnessKind.OPENCODE,
            [".config/opencode/plugins"],
            ["--opencode", "--auto-patch"],
            None,
        ),
    ],
)
def test_seed_rtk_config_runs_rtk_init_against_home_volume(
    kind: HarnessKind, directories: list[str], init_args: list[str], rules_file: str | None
) -> None:
    calls: list[dict[str, Any]] = []

    class Containers:
        def run(self, image: str, **kwargs: Any) -> None:
            calls.append({"image": image, **kwargs})

    def mount_type(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    client: Any = SimpleNamespace(containers=Containers())
    seeded = seed_rtk_config(
        client,
        mount_type,
        kind=kind,
        image=f"tth-{kind.value}:latest",
        home_volume=f"tth-{kind.value}-home",
    )

    assert seeded is True
    assert len(calls) == 1
    assert calls[0]["image"] == f"tth-{kind.value}:latest"
    assert calls[0]["command"][:2] == ["python", "-c"]
    script = calls[0]["command"][2]
    for directory in directories:
        assert f"(Path.home() / {directory!r}).mkdir(parents=True, exist_ok=True)" in script
    assert f"subprocess.run({['rtk', 'init', '--global', *init_args]!r}, check=True)" in script
    # Rules-file kinds get the Codex rules text inlined into their own file.
    if rules_file is None:
        assert "AGENTS.md" not in script
    else:
        assert f"target = Path.home() / {rules_file!r}" in script
    assert calls[0]["environment"] == {"HOME": "/home/agent"}
    assert calls[0]["mounts"] == [
        {"target": "/home/agent", "source": f"tth-{kind.value}-home", "type": "volume"}
    ]
    assert calls[0]["network_disabled"] is True
    assert calls[0]["cap_drop"] == ["ALL"]
    assert calls[0]["remove"] is True


@pytest.fixture
def rtk_home(tmp_path: Path) -> tuple[Path, Callable[[HarnessKind], None]]:
    """A home with ``~/.codex`` and a runner of a kind's seeding script in it.

    The script runs against a fake ``rtk`` that, like ``rtk init --codex``,
    writes ``~/.codex/RTK.md`` and appends its ``@RTK.md`` reference to
    ``~/.codex/AGENTS.md``.
    """
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_rtk = fake_bin / "rtk"
    fake_rtk.write_text(
        "#!/bin/sh\nset -e\n"
        "printf '# RTK\\n\\nAlways prefix shell commands with `rtk`.\\n'"
        ' > "$HOME/.codex/RTK.md"\n'
        'printf \'@%s/.codex/RTK.md\\n\' "$HOME" >> "$HOME/.codex/AGENTS.md"\n'
    )
    fake_rtk.chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{fake_bin}:{os.environ['PATH']}"}

    def run(kind: HarnessKind) -> None:
        command = rtk_init_command(kind)
        assert command is not None
        subprocess.run([sys.executable, *command[1:]], check=True, env=env)

    return home, run


@pytest.mark.parametrize(
    ("kind", "rules_file"),
    [
        (HarnessKind.CODEX, ".codex/AGENTS.md"),
        (HarnessKind.GROK, ".grok/AGENTS.md"),
        (HarnessKind.MUSE, ".config/muse/AGENTS.md"),
        (HarnessKind.ANTIGRAVITY, ".gemini/GEMINI.md"),
    ],
)
def test_rtk_init_script_inlines_codex_rules_once(
    kind: HarnessKind, rules_file: str, rtk_home: tuple[Path, Callable[[HarnessKind], None]]
) -> None:
    """Seeding runs on every preparation; the rules must not accumulate.

    ``rtk init --codex`` re-appends its ``@RTK.md`` reference whenever the
    reference is missing, so a naive inline would add a copy each time.
    """
    home, run = rtk_home
    (home / rules_file).parent.mkdir(parents=True, exist_ok=True)
    (home / rules_file).write_text("# Mine\n\nKeep it.\n")
    for _ in range(2):
        run(kind)

    assert (home / rules_file).read_text() == (
        "# Mine\n\nKeep it.\n\n# RTK\n\nAlways prefix shell commands with `rtk`.\n"
    )
    # Only Codex keeps rtk's reference in its own rules file.
    assert (home / ".codex" / "AGENTS.md").exists() is (kind is HarnessKind.CODEX)


def test_rtk_init_script_takes_earlier_muse_rules_out_of_codex_rules(
    rtk_home: tuple[Path, Callable[[HarnessKind], None]],
) -> None:
    """Homes seeded before Muse read its own rules file carry them inlined in
    ``~/.codex/AGENTS.md``, which Muse 1.3 reads too; only other content stays."""
    home, run = rtk_home
    rules = "# RTK\n\nAlways prefix shell commands with `rtk`.\n"
    (home / ".codex" / "AGENTS.md").write_text(f"# Mine\n\nKeep it.\n\n{rules}")
    run(HarnessKind.MUSE)

    assert (home / ".codex" / "AGENTS.md").read_text() == "# Mine\n\nKeep it.\n"
    assert (home / ".config" / "muse" / "AGENTS.md").read_text() == rules


@pytest.mark.parametrize("kind", [kind for kind in HarnessKind if kind not in RTK_INIT_SPECS])
def test_seed_rtk_config_skips_kinds_without_seeded_files(kind: HarnessKind) -> None:
    class Containers:
        def run(self, image: str, **kwargs: Any) -> None:
            raise AssertionError("no seeding container expected")

    client: Any = SimpleNamespace(containers=Containers())
    assert (
        seed_rtk_config(
            client,
            SimpleNamespace(),
            kind=kind,
            image=f"tth-{kind.value}:latest",
            home_volume=f"tth-{kind.value}-home",
        )
        is False
    )


def test_seed_rtk_config_fails_open_on_docker_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from docker.errors import DockerException

    class Containers:
        def run(self, image: str, **kwargs: Any) -> None:
            raise DockerException(f"{kwargs['command']} exited 2 in {image}: rtk exploded")

    def mount_type(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    client: Any = SimpleNamespace(containers=Containers())
    with caplog.at_level("WARNING"):
        seeded = seed_rtk_config(
            client,
            mount_type,
            kind=HarnessKind.CODEX,
            image="tth-codex:latest",
            home_volume="tth-codex-home",
        )

    assert seeded is False
    assert "rtk seeding for codex failed" in caplog.text


def test_unscoped_container_seeds_rtk_but_never_host_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text("rotated", encoding="utf-8")
    from docker.errors import NotFound

    def no_container(name: str) -> Any:
        raise NotFound(name)

    manager = SandboxManager(SandboxConfig(auth_files={HarnessKind.GROK: str(auth_file)}))
    client = SimpleNamespace(containers=SimpleNamespace(get=no_container))
    order: list[str] = []

    def docker_client(kind: HarnessKind) -> Any:
        return client

    def seed_auth_file(client: Any, mount: Any, **kwargs: Any) -> None:
        order.append("auth")

    def seed_rtk(
        client: Any, mount: Any, *, kind: HarnessKind, image: str, home_volume: str
    ) -> bool:
        order.append(f"rtk:{kind.value}:{image}:{home_volume}")
        return True

    def retire_drifted_container(*args: Any, **kwargs: Any) -> None:
        order.append("retire")

    def run_container(*args: Any, **kwargs: Any) -> None:
        order.append("run")

    monkeypatch.setattr(manager, "_docker_client", docker_client)
    monkeypatch.setattr("talktoharnesses.remote.sandbox_auth.seed_auth_file", seed_auth_file)
    monkeypatch.setattr("talktoharnesses.remote.sandbox_rtk.seed_rtk_config", seed_rtk)
    monkeypatch.setattr(manager, "_retire_drifted_container", retire_drifted_container)
    monkeypatch.setattr(manager, "_run_container", run_container)

    manager._ensure_container(HarnessKind.GROK, "token")

    # The configured login is never copied into an unscoped container. The
    # home volume is seeded once an outdated container is out of the way.
    assert order == ["retire", "rtk:grok:tth-grok:latest:tth-grok-home", "run"]


def test_registry_is_remote_for_every_kind() -> None:
    registry = build_remote_adapter_registry(SandboxManager(SandboxConfig.from_env({})))
    assert isinstance(registry, AdapterRegistry)
    for kind in HarnessKind:
        adapter = registry.create(kind)
        assert isinstance(adapter, RemoteHarnessAdapter)
        assert adapter.kind is kind
    # Fresh adapter per create call.
    first = registry.create(HarnessKind.CLAUDE)
    assert registry.create(HarnessKind.CLAUDE) is not first


def _reconcile(
    manager: SandboxManager,
    client: Any,
    mount_type: Any,
    not_found: type[Exception],
    **sandbox: Any,
) -> None:
    """Retire a drifted container, then create or start one, as a preparation
    does around its seeding."""
    container = manager._retire_drifted_container(client, not_found, **sandbox)
    manager._run_container(client, mount_type, container, **sandbox)


def test_reconcile_recreates_container_when_start_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A matching but unstartable container is removed and created afresh.

    Docker Desktop restarts on WSL invalidate recorded bind-mount sources, so
    docker start fails forever; the manager must self-heal by recreating.
    """
    from docker.errors import DockerException

    events: list[str] = []

    class FakeContainer:
        status = "exited"

        def reload(self) -> None:
            events.append("reload")

        def start(self) -> None:
            events.append("start")
            raise DockerException("invalid mount config for type bind")

        def remove(self, force: bool = False) -> None:
            events.append(f"remove(force={force})")

    class Containers:
        def get(self, name: str) -> FakeContainer:
            return fake

        def run(self, image: str, **kwargs: Any) -> None:
            events.append(f"run:{image}")

    def always_matches(*args: Any, **kwargs: Any) -> bool:
        return True

    def mount_type(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    fake = FakeContainer()
    manager = SandboxManager(SandboxConfig.from_env({}))
    monkeypatch.setattr(manager, "_container_matches", always_matches)
    client: Any = SimpleNamespace(containers=Containers())
    _reconcile(
        manager,
        client,
        mount_type,
        KeyError,
        kind=HarnessKind.GROK,
        name="tth-grok",
        image="tth-grok:latest",
        environment={"TTH_SPLIT_TOKEN": "tok"},
    )

    assert events == [
        "reload",
        "reload",
        "start",
        "remove(force=True)",
        "run:tth-grok:latest",
    ]


def test_reconcile_recreates_container_whose_image_was_pruned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running container whose image tag moved and whose old image is gone.

    Rebuilding ``tth-<kind>:latest`` untags the previous image and a prune (or
    buildx's own cleanup) can delete it; docker-py then raises NotFound while
    resolving ``container.image``. Seen after a sidecar rebuild: the proxy kept
    failing readiness with "No such image" instead of recreating the sandbox.
    """
    events: list[str] = []

    class Missing(Exception):
        pass

    class FakeContainer:
        status = "running"
        attrs: dict[str, Any] = {}

        def reload(self) -> None:
            events.append("reload")

        def exec_run(self, command: list[str], **kwargs: Any) -> Any:
            events.append("sessions?")
            return SimpleNamespace(exit_code=0, output=_split_health(sessions=0))

        def stop(self, timeout: int = 10) -> None:
            events.append("stop")

        def remove(self, force: bool = False) -> None:
            events.append(f"remove(force={force})")

    class Containers:
        def get(self, name: str) -> FakeContainer:
            return fake

        def run(self, image: str, **kwargs: Any) -> None:
            events.append(f"run:{image}")

    def image_lookup_fails(*args: Any, **kwargs: Any) -> bool:
        raise Missing("No such image")

    def mount_type(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    fake = FakeContainer()
    manager = SandboxManager(SandboxConfig.from_env({}))
    monkeypatch.setattr(manager, "_container_matches", image_lookup_fails)
    client: Any = SimpleNamespace(containers=Containers())
    _reconcile(
        manager,
        client,
        mount_type,
        Missing,
        kind=HarnessKind.MUSE,
        name="tth-muse",
        image="tth-muse:latest",
        environment={"TTH_SPLIT_TOKEN": "tok"},
    )

    # The split is asked first: it holds no session, so nothing is lost.
    assert events == ["reload", "sessions?", "stop", "remove(force=True)", "run:tth-muse:latest"]


class _OutdatedContainer:
    """A container that lost its managed configuration, with a split inside."""

    def __init__(
        self,
        events: list[str],
        *,
        status: str = "running",
        health: str | None = "healthy",
        sessions: int | None = 0,
    ) -> None:
        self.events = events
        self.status = status
        self.attrs: dict[str, Any] = {"State": {"Health": {"Status": health}} if health else {}}
        # None: the split does not answer.
        self.sessions = sessions

    def reload(self) -> None:
        pass

    def exec_run(self, command: list[str], **kwargs: Any) -> Any:
        self.events.append("sessions?")
        assert command[0] == "curl" and command[-1] == "http://127.0.0.1:8010/v1/health"
        if self.sessions is None:
            return SimpleNamespace(exit_code=7, output=b"")
        return SimpleNamespace(exit_code=0, output=_split_health(sessions=self.sessions))

    def stop(self, timeout: int = 10) -> None:
        self.events.append("stop")

    def remove(self, force: bool = False) -> None:
        self.events.append("remove")


def _reconcile_outdated(
    monkeypatch: pytest.MonkeyPatch, container: _OutdatedContainer
) -> SandboxManager:
    """Reconcile ``container``, which never matches, into ``container.events``."""

    def never_matches(*args: Any, **kwargs: Any) -> bool:
        return False

    def run(image: str, **kwargs: Any) -> None:
        container.events.append(f"run:{image}")

    def mount_type(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    def get(name: str) -> _OutdatedContainer:
        return container

    manager = SandboxManager(SandboxConfig.from_env({}))
    monkeypatch.setattr(manager, "_container_matches", never_matches)
    client: Any = SimpleNamespace(containers=SimpleNamespace(get=get, run=run))
    _reconcile(
        manager,
        client,
        mount_type,
        KeyError,
        kind=HarnessKind.GROK,
        name="tth-grok",
        image="tth-grok:latest",
        environment={"TTH_SPLIT_TOKEN": "tok"},
    )
    return manager


def test_reconcile_keeps_an_outdated_container_whose_split_holds_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replacing the container would end the turns running in it.

    On 2026-11-12 a rebuilt image made every sandbox outdated, and the first
    preparation after the proxy restart removed the containers with the
    harness turns still running in them.
    """
    events: list[str] = []
    container = _OutdatedContainer(events, sessions=2)

    with pytest.raises(SandboxReplacementDeferred) as excinfo:
        _reconcile_outdated(monkeypatch, container)

    # Retryable: a later preparation replaces the container once it is idle.
    assert excinfo.value.code is ErrorCode.SANDBOX_PREPARING
    assert excinfo.value.details == {
        "kind": "grok",
        "reason": "replacement_deferred",
        "sessions": 2,
    }
    assert events == ["sessions?"]


@pytest.mark.parametrize(
    ("container", "asked"),
    [
        ({"sessions": 0}, True),
        # The split does not answer: nothing there can be reattached.
        ({"sessions": None}, True),
        ({"health": "unhealthy", "sessions": 2}, False),
        ({"status": "restarting", "sessions": 2}, False),
    ],
    ids=["no-sessions", "split-silent", "unhealthy", "not-running"],
)
def test_reconcile_replaces_an_outdated_container_without_reachable_sessions(
    monkeypatch: pytest.MonkeyPatch, container: dict[str, Any], asked: bool
) -> None:
    events: list[str] = []

    _reconcile_outdated(monkeypatch, _OutdatedContainer(events, **container))

    assert events == [*(["sessions?"] if asked else []), "stop", "remove", "run:tth-grok:latest"]


def test_an_exited_or_dead_outdated_container_is_replaced_unasked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for status in ("exited", "dead"):
        events: list[str] = []

        _reconcile_outdated(monkeypatch, _OutdatedContainer(events, status=status, sessions=2))

        assert events == ["remove", "run:tth-grok:latest"]


def test_a_sandbox_with_sessions_is_not_seeded_from_the_new_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The home volume belongs to the sessions still running on the old image."""
    events: list[str] = []
    container = _OutdatedContainer(events, sessions=1)

    def never_matches(*args: Any, **kwargs: Any) -> bool:
        return False

    def seed_rtk(*args: Any, **kwargs: Any) -> bool:
        events.append("seed")
        return True

    def get(name: str) -> _OutdatedContainer:
        return container

    def docker_client(kind: HarnessKind) -> Any:
        return SimpleNamespace(containers=SimpleNamespace(get=get))

    manager = SandboxManager(SandboxConfig.from_env({}))
    monkeypatch.setattr(manager, "_docker_client", docker_client)
    monkeypatch.setattr(manager, "_container_matches", never_matches)
    monkeypatch.setattr("talktoharnesses.remote.sandbox_rtk.seed_rtk_config", seed_rtk)

    with pytest.raises(SandboxReplacementDeferred):
        manager._ensure_container(HarnessKind.GROK, "token")

    assert events == ["sessions?"]


def _ready_record(now: datetime) -> SandboxRecordData:
    return SandboxRecordData(
        kind=HarnessKind.GROK,
        container_name="tth-grok",
        image="tth-grok:old",
        host_port=9111,
        base_url="http://127.0.0.1:9111",
        split_token="persisted-token",
        status="ready",
        created_at=now,
        updated_at=now,
        last_ready_at=now,
    )


async def test_a_deferred_replacement_leaves_the_sandbox_as_it_was_and_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    store.records[HarnessKind.GROK] = _ready_record(datetime.now(UTC))
    manager, calls = _spawnable_manager(monkeypatch, store=store)
    sessions = 1

    def ensure_container(kind: HarnessKind, token: str) -> None:
        if sessions:
            raise SandboxReplacementDeferred(kind, "tth-grok", part="container", sessions=sessions)
        calls.append(("ensure_container", (kind, token)))

    monkeypatch.setattr(manager, "_ensure_container", ensure_container)

    with pytest.raises(DomainError) as excinfo:
        await manager.endpoint(HarnessKind.GROK)

    # No session starts in the outdated sandbox, and callers retry.
    assert excinfo.value.code is ErrorCode.SANDBOX_PREPARING
    # The sessions still running there stay reachable, where they were.
    record = store.records[HarnessKind.GROK]
    assert (record.status, record.base_url) == ("ready", "http://127.0.0.1:9111")
    assert await manager.running_endpoint(HarnessKind.GROK) is not None
    # Nothing failed: new sessions wait for the replacement.
    assert await manager.status(HarnessKind.GROK) == SandboxStatus(state="preparing")

    sessions = 0
    endpoint = await manager.endpoint(HarnessKind.GROK)

    assert endpoint.base_url == "http://127.0.0.1:8111"
    assert store.records[HarnessKind.GROK].base_url == "http://127.0.0.1:8111"
    assert await manager.status(HarnessKind.GROK) == SandboxStatus(state="ready")


async def test_reading_a_deferred_replacement_tries_it_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that asked for the preparation once and follows its status
    sees the sandbox replaced once its sessions end."""
    store = FakeStore()
    store.records[HarnessKind.GROK] = _ready_record(datetime.now(UTC))
    manager, calls = _spawnable_manager(monkeypatch, store=store)
    sessions = 1
    tries = 0

    def ensure_container(kind: HarnessKind, token: str) -> None:
        nonlocal tries
        tries += 1
        if sessions:
            raise SandboxReplacementDeferred(kind, "tth-grok", part="container", sessions=sessions)
        calls.append(("ensure_container", (kind, token)))

    monkeypatch.setattr(manager, "_ensure_container", ensure_container)

    async def settled_status() -> SandboxStatus:
        status = await manager.status(HarnessKind.GROK)
        task = manager._prepare_tasks[HarnessKind.GROK]
        await asyncio.wait({task})
        return status

    await manager.start_preparing(HarnessKind.GROK)
    await asyncio.wait({manager._prepare_tasks[HarnessKind.GROK]})
    assert tries == 1

    # While the sessions run, each read tries again and still waits.
    assert await settled_status() == SandboxStatus(state="preparing")
    assert tries == 2
    assert store.records[HarnessKind.GROK].base_url == "http://127.0.0.1:9111"

    sessions = 0
    assert await settled_status() == SandboxStatus(state="preparing")
    assert tries == 3
    assert store.records[HarnessKind.GROK].base_url == "http://127.0.0.1:8111"
    assert await manager.status(HarnessKind.GROK) == SandboxStatus(state="ready")
    assert tries == 3


async def test_a_sandbox_being_prepared_again_is_still_reached_for_a_reattach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restarted proxy reattaches while another conversation's start builds
    the sandbox's image: the container still runs where the record says."""
    store = FakeStore()
    store.records[HarnessKind.GROK] = _ready_record(datetime.now(UTC))
    manager, _ = _spawnable_manager(monkeypatch, store=store)
    building = threading.Event()
    release = threading.Event()

    def slow_build(kind: HarnessKind) -> None:
        building.set()
        release.wait(timeout=5)

    monkeypatch.setattr(manager, "_ensure_image", slow_build)
    await manager.start_preparing(HarnessKind.GROK)
    await asyncio.to_thread(building.wait, 5)

    try:
        assert store.records[HarnessKind.GROK].status == "preparing"
        # Not ready for a new session, but its split still answers at the old
        # address: the split's own answer decides a reattach.
        assert await manager.running_endpoint(HarnessKind.GROK) is None
        assert await manager.running_endpoint(HarnessKind.GROK, require_ready=False) == (
            SplitEndpoint(base_url="http://127.0.0.1:9111", token="persisted-token")
        )
    finally:
        release.set()
    await manager.endpoint(HarnessKind.GROK)


# ---------------------------------------------------------------------------
# Workspace setup and toolchain environment
# ---------------------------------------------------------------------------


def test_environment_injects_toolchain_caches_and_passthrough_cannot_override_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UV_CACHE_DIR", "/operator/uv")
    config = SandboxConfig.from_env({"TTH_SANDBOX_ENV_GROK": "UV_CACHE_DIR,XAI_API_KEY"})
    manager = SandboxManager(config)

    environment = manager._environment(HarnessKind.GROK, "tok")

    for name, value in TOOLCHAIN_ENV.items():
        assert environment[name] == value
    assert environment["UV_CACHE_DIR"] == "/data/uv/cache"
    # The image exports no uv settings of its own; only the caches are managed.
    assert "UV_PROJECT_ENVIRONMENT" not in environment
    assert "UV_PYTHON_DOWNLOADS" not in environment


def test_codex_grants_every_toolchain_directory() -> None:
    """Codex's workspace-write profile makes the directories these variables
    name writable (tth_codex.harness.permissions); a path-valued variable
    missing there would leave its tool failing on a read-only ``/data``."""
    import ast

    source = (
        Path(__file__).parents[3] / "tth-codex/src/tth_codex/harness/permissions.py"
    ).read_text(encoding="utf-8")
    granted = next(
        ast.literal_eval(node.value)
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "TOOLCHAIN_CACHE_VARIABLES"
            for target in node.targets
        )
    )
    assert set(granted) == {name for name, value in TOOLCHAIN_ENV.items() if value.startswith("/")}


def test_from_env_reads_workspace_setup_settings() -> None:
    default = SandboxConfig.from_env({})
    assert default.workspace_setup_enabled is True
    assert default.workspace_setup_timeout == 900.0

    tuned = SandboxConfig.from_env(
        {"TTH_WORKSPACE_SETUP": "0", "TTH_WORKSPACE_SETUP_TIMEOUT": "120"}
    )
    assert tuned.workspace_setup_enabled is False
    assert tuned.workspace_setup_timeout == 120.0


def test_from_env_reads_the_sandbox_pids_limit() -> None:
    assert SandboxConfig.from_env({}).pids_limit == 2048
    assert SandboxConfig.from_env({"TTH_SANDBOX_PIDS_LIMIT": " "}).pids_limit == 2048
    assert SandboxConfig.from_env({"TTH_SANDBOX_PIDS_LIMIT": "4096"}).pids_limit == 4096


@pytest.mark.parametrize("raw", ["0", "-1", "many", "1.5"])
def test_from_env_refuses_a_pids_limit_that_is_no_positive_integer(raw: str) -> None:
    with pytest.raises(ValueError, match="TTH_SANDBOX_PIDS_LIMIT must be a positive integer"):
        SandboxConfig.from_env({"TTH_SANDBOX_PIDS_LIMIT": raw})


def test_containers_get_the_configured_pids_limit(tmp_path: Path) -> None:
    runs: list[dict[str, Any]] = []

    class Containers:
        def run(self, image: str, **kwargs: Any) -> None:
            runs.append({"image": image, **kwargs})

    def mount_type(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    config = SandboxConfig(mount_roots=(str(tmp_path),), pids_limit=4096)
    SandboxManager(config)._create_container(
        SimpleNamespace(containers=Containers()),
        mount_type,
        kind=HarnessKind.CLAUDE,
        name="tth-claude",
        image="tth-claude:latest",
        environment={"TTH_SPLIT_TOKEN": "tok"},
    )

    assert runs[0]["pids_limit"] == 4096


def test_from_env_reads_the_sandbox_memory_limit() -> None:
    gib = 1024**3
    mib = 1024**2
    assert SandboxConfig.from_env({}).memory_limit == 4 * gib
    assert SandboxConfig.from_env({"TTH_SANDBOX_MEMORY_LIMIT": " "}).memory_limit == 4 * gib
    assert SandboxConfig.from_env({"TTH_SANDBOX_MEMORY_LIMIT": "8g"}).memory_limit == 8 * gib
    assert SandboxConfig.from_env({"TTH_SANDBOX_MEMORY_LIMIT": "8GiB"}).memory_limit == 8 * gib
    assert SandboxConfig.from_env({"TTH_SANDBOX_MEMORY_LIMIT": "6144m"}).memory_limit == 6144 * mib
    assert SandboxConfig.from_env({"TTH_SANDBOX_MEMORY_LIMIT": str(6 * gib)}).memory_limit == (
        6 * gib
    )


@pytest.mark.parametrize("raw", ["0", "-4g", "8", "32m", "many", "1.5g"])
def test_from_env_refuses_an_invalid_memory_limit(raw: str) -> None:
    with pytest.raises(ValueError, match="TTH_SANDBOX_MEMORY_LIMIT must be a memory size"):
        SandboxConfig.from_env({"TTH_SANDBOX_MEMORY_LIMIT": raw})


def test_containers_get_the_configured_memory_limit(tmp_path: Path) -> None:
    runs: list[dict[str, Any]] = []

    class Containers:
        def run(self, image: str, **kwargs: Any) -> None:
            runs.append({"image": image, **kwargs})

    def mount_type(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    config = SandboxConfig(mount_roots=(str(tmp_path),), memory_limit=8 * 1024**3)
    SandboxManager(config)._create_container(
        SimpleNamespace(containers=Containers()),
        mount_type,
        kind=HarnessKind.CLAUDE,
        name="tth-claude",
        image="tth-claude:latest",
        environment={"TTH_SPLIT_TOKEN": "tok"},
    )

    assert runs[0]["mem_limit"] == 8 * 1024**3


def _with_setup_script(directory: Path) -> Path:
    """``directory``, created with an empty ``.tth/setup.sh`` for the runner to find."""
    (directory / ".tth").mkdir(parents=True)
    (directory / ".tth" / "setup.sh").write_text("")
    return directory


def _unexpected_setup_run(*args: Any, **kwargs: Any) -> WorkspaceSetupOutcome:
    raise AssertionError("the sandbox must not be asked to run setup")


async def test_prepare_workspace_serializes_per_kind_and_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager = SandboxManager(SandboxConfig(mount_roots=(str(tmp_path),)))
    active = 0
    peak = 0
    started_events: list[WorkspaceSetupStarted] = []

    def run(
        kind: HarnessKind,
        working_directory: str,
        *,
        timeout: float,
        redaction_patterns: tuple[str, ...],
        on_started: Any,
    ) -> WorkspaceSetupOutcome:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        on_started(
            WorkspaceSetupStarted(
                working_directory=working_directory, setup_file=".tth/setup.sh", stamp="s"
            )
        )
        import time

        time.sleep(0.05)
        active -= 1
        assert timeout == 900.0
        assert redaction_patterns == ("hush",)
        return WorkspaceSetupOutcome(status="succeeded", working_directory=working_directory)

    monkeypatch.setattr(manager, "_run_workspace_setup", run)
    directory = str(_with_setup_script(tmp_path / "p"))

    outcomes = await asyncio.gather(
        manager.prepare_workspace(
            HarnessKind.CODEX,
            directory,
            redaction_patterns=("hush",),
            on_started=started_events.append,
        ),
        manager.prepare_workspace(
            HarnessKind.CODEX,
            directory,
            redaction_patterns=("hush",),
            on_started=started_events.append,
        ),
    )

    assert peak == 1
    assert [outcome.status for outcome in outcomes if outcome is not None] == [
        "succeeded",
        "succeeded",
    ]
    # on_started is delivered on the event loop, not the worker thread.
    assert [event.working_directory for event in started_events] == [directory, directory]


async def test_prepare_workspace_maps_proxy_side_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager = SandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),), workspace_setup_timeout=0.01)
    )
    monkeypatch.setattr(
        "talktoharnesses.remote.workspace_preparation._WORKSPACE_SETUP_GRACE", 0.01, raising=True
    )

    release = threading.Event()

    def hang(*args: Any, **kwargs: Any) -> WorkspaceSetupOutcome:
        release.wait(5)
        return WorkspaceSetupOutcome(status="absent", working_directory="x")

    monkeypatch.setattr(manager, "_run_workspace_setup", hang)
    _with_setup_script(tmp_path / "p")

    try:
        with pytest.raises(DomainError) as excinfo:
            await manager.prepare_workspace(HarnessKind.CODEX, str(tmp_path / "p"))
    finally:
        # Closing the loop waits for the executor thread still running hang().
        release.set()

    assert excinfo.value.code is ErrorCode.WORKSPACE_SETUP_FAILED
    assert excinfo.value.details["reason"] == "timeout"


async def test_prepare_workspace_drops_progress_reported_after_it_returned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The docker exec thread outlives a timed-out await; its callback must not."""
    manager = SandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path),), workspace_setup_timeout=0.01)
    )
    monkeypatch.setattr(
        "talktoharnesses.remote.workspace_preparation._WORKSPACE_SETUP_GRACE", 0.01, raising=True
    )
    started_events: list[WorkspaceSetupStarted] = []
    finished = threading.Event()

    def late_start(*args: Any, on_started: Any, **kwargs: Any) -> WorkspaceSetupOutcome:
        time.sleep(0.1)
        on_started(WorkspaceSetupStarted(working_directory="x", setup_file="s", stamp="late"))
        finished.set()
        return WorkspaceSetupOutcome(status="succeeded", working_directory="x")

    monkeypatch.setattr(manager, "_run_workspace_setup", late_start)
    _with_setup_script(tmp_path / "p")

    with pytest.raises(DomainError) as excinfo:
        await manager.prepare_workspace(
            HarnessKind.CODEX, str(tmp_path / "p"), on_started=started_events.append
        )
    assert excinfo.value.details["reason"] == "timeout"

    await asyncio.to_thread(finished.wait, 2)
    await asyncio.sleep(0.05)
    assert started_events == []


async def test_prepare_workspace_keys_every_spelling_of_a_directory_alike(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A trailing slash or a symbolic link names the same tree: one lock, one stamp."""
    manager = SandboxManager(SandboxConfig(mount_roots=(str(tmp_path),)))
    project = _with_setup_script(tmp_path / "p")
    link = tmp_path / "link"
    link.symlink_to(project)
    active = 0
    peak = 0
    ran_in: list[str] = []

    def run(kind: HarnessKind, working_directory: str, **kwargs: Any) -> WorkspaceSetupOutcome:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        ran_in.append(working_directory)
        time.sleep(0.05)
        active -= 1
        return WorkspaceSetupOutcome(status="succeeded", working_directory=working_directory)

    monkeypatch.setattr(manager, "_run_workspace_setup", run)

    await asyncio.gather(
        *(
            manager.prepare_workspace(HarnessKind.CODEX, spelling)
            for spelling in (str(project), f"{project}/", str(link))
        )
    )

    assert peak == 1
    assert ran_in == [str(project.resolve())] * 3


async def test_prepare_workspace_rejects_a_link_out_of_the_mount_roots(tmp_path: Path) -> None:
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (mounted / "escape").symlink_to(outside)
    manager = SandboxManager(SandboxConfig(mount_roots=(str(mounted),)))

    with pytest.raises(DomainError) as excinfo:
        await manager.prepare_workspace(HarnessKind.CODEX, str(mounted / "escape"))

    assert excinfo.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED


async def test_prepare_workspace_keeps_a_linked_mount_root_spelled_as_bound(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A mount root that is a link (``~/dev`` on another drive) is bound at the
    link's path, so setup runs there, whichever spelling the caller used."""
    real = tmp_path / "real"
    _with_setup_script(real / "p")
    dev = tmp_path / "dev"
    dev.symlink_to(real)
    manager = SandboxManager(SandboxConfig(mount_roots=(str(dev),)))
    ran_in: list[str] = []

    def run(kind: HarnessKind, working_directory: str, **kwargs: Any) -> WorkspaceSetupOutcome:
        ran_in.append(working_directory)
        return WorkspaceSetupOutcome(status="succeeded", working_directory=working_directory)

    monkeypatch.setattr(manager, "_run_workspace_setup", run)

    for spelling in (str(dev / "p"), str(real / "p")):
        outcome = await manager.prepare_workspace(HarnessKind.CODEX, spelling)
        assert outcome is not None and outcome.working_directory == str(dev / "p")

    assert ran_in == [str(dev / "p")] * 2


@pytest.mark.parametrize("name", ["missing", "loop", "dangling"])
async def test_prepare_workspace_skips_a_mounted_directory_it_cannot_resolve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    """A configured root that does not exist (yet) has nothing to set up, so
    the session still starts, as it did before roots were provisioned."""
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    (tmp_path / "dangling").symlink_to(tmp_path / "removed-worktree")
    manager = SandboxManager(SandboxConfig(mount_roots=(str(tmp_path),)))
    monkeypatch.setattr(manager, "_run_workspace_setup", _unexpected_setup_run)

    outcome = await manager.prepare_workspace(HarnessKind.CODEX, str(tmp_path / name))

    assert outcome is not None and outcome.status == "absent"
    assert outcome.working_directory == str(tmp_path / name)


async def test_prepare_workspace_asks_no_sandbox_without_a_setup_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Most roots declare no setup, so they cost no docker exec per session."""
    project = tmp_path / "p"
    project.mkdir()
    manager = SandboxManager(SandboxConfig(mount_roots=(str(tmp_path),)))
    monkeypatch.setattr(manager, "_run_workspace_setup", _unexpected_setup_run)

    outcome = await manager.prepare_workspace(HarnessKind.CODEX, str(project))

    assert outcome is not None and outcome.status == "absent"


async def test_prepare_workspace_refuses_a_missing_directory_outside_the_mount_roots(
    tmp_path: Path,
) -> None:
    manager = SandboxManager(SandboxConfig(mount_roots=(str(tmp_path / "mounted"),)))

    with pytest.raises(DomainError) as excinfo:
        await manager.prepare_workspace(HarnessKind.CODEX, str(tmp_path / "missing"))

    assert excinfo.value.code is ErrorCode.SANDBOX_PATH_NOT_MOUNTED
    assert excinfo.value.details["path"] == str(tmp_path / "missing")


async def test_disabled_workspace_setup_checks_nothing(tmp_path: Path) -> None:
    """``TTH_WORKSPACE_SETUP=0`` stays a way out of every setup failure."""
    manager = SandboxManager(
        SandboxConfig(mount_roots=(str(tmp_path / "mounted"),), workspace_setup_enabled=False)
    )

    assert await manager.prepare_workspace(HarnessKind.CODEX, str(tmp_path / "elsewhere")) is None


@pytest.mark.parametrize("target", ["directory", "mount_root"])
@pytest.mark.parametrize("failure", [PermissionError("denied"), OSError(5, "I/O failure")])
async def test_workspace_inspection_failure_is_not_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, failure: OSError
) -> None:
    directory = _with_setup_script(tmp_path / "project")
    manager = SandboxManager(SandboxConfig(mount_roots=(str(tmp_path),)))
    original = Path.resolve
    failing_path = directory if target == "directory" else tmp_path

    def inspect(path: Path, *args: Any, **kwargs: Any) -> Path:
        if path == failing_path:
            raise failure
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", inspect)
    with pytest.raises(WorkspaceSetupFailed) as excinfo:
        await manager.prepare_workspace(HarnessKind.CODEX, str(directory))
    assert excinfo.value.code is ErrorCode.WORKSPACE_SETUP_FAILED
    assert excinfo.value.details["reason"] == "runner_error"
    assert excinfo.value.working_directory == str(directory)
    assert excinfo.value.__cause__ is failure


async def test_disabled_setup_does_not_inspect_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = SandboxManager(SandboxConfig(workspace_setup_enabled=False))

    def inspect(*args: Any, **kwargs: Any) -> Path:
        raise AssertionError("disabled setup inspected a path")

    monkeypatch.setattr(Path, "resolve", inspect)
    assert await manager.prepare_workspace(HarnessKind.CODEX, str(tmp_path)) is None
