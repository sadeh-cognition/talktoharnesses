"""ASGI lifespan wrapper and process-local service accessor."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from tth_types.harness import HarnessConfiguration
from tth_types.sandbox import SandboxPolicyRef

from talktoharnesses.django import asgi as asgi_mod
from talktoharnesses.django import token_renewal
from talktoharnesses.django.asgi import (
    Message,
    Receive,
    Scope,
    Send,
    get_service,
    reset_service_for_tests,
    talktoharnesses_lifespan,
)
from talktoharnesses.domain import DomainError, ErrorCode, HarnessKind
from talktoharnesses.remote.scope_reaper import ScopeReaper, ScopeReaperPolicy


@pytest.fixture(autouse=True)
def clear_service() -> Iterator[None]:
    reset_service_for_tests()
    yield
    reset_service_for_tests()


@pytest.fixture(autouse=True)
def docker_cli_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests must pass on Docker-less machines; stub the startup guard."""
    monkeypatch.setattr(asgi_mod, "ensure_docker_cli_available", lambda: "/usr/bin/docker")


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_lifespan_startup_and_shutdown() -> None:
    calls: list[str] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        calls.append("inner")

    app = talktoharnesses_lifespan(inner)
    queue: asyncio.Queue[Message] = asyncio.Queue()
    await queue.put({"type": "lifespan.startup"})
    await queue.put({"type": "lifespan.shutdown"})

    sent: list[Message] = []

    async def receive() -> Message:
        return await queue.get()

    async def send(message: Message) -> None:
        sent.append(message)

    await app({"type": "lifespan"}, receive, send)
    assert [m["type"] for m in sent] == [
        "lifespan.startup.complete",
        "lifespan.shutdown.complete",
    ]
    # After shutdown the accessor fails closed.
    with pytest.raises(DomainError):
        get_service()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_get_service_available_after_startup() -> None:
    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        return None

    app = talktoharnesses_lifespan(inner)
    queue: asyncio.Queue[Message] = asyncio.Queue()
    await queue.put({"type": "lifespan.startup"})
    # Hold shutdown until we assert the accessor.
    shutdown_gate = asyncio.Event()

    async def receive() -> Message:
        msg = await queue.get()
        if msg["type"] == "lifespan.shutdown":
            await shutdown_gate.wait()
        return msg

    sent: list[str] = []

    async def send(message: Message) -> None:
        sent.append(message["type"])
        if message["type"] == "lifespan.startup.complete":
            service = get_service()
            assert service is not None
            await queue.put({"type": "lifespan.shutdown"})
            shutdown_gate.set()

    await app({"type": "lifespan"}, receive, send)
    assert "lifespan.startup.complete" in sent
    assert "lifespan.shutdown.complete" in sent


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_lifespan_startup_failure_reports_failed() -> None:
    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        return None

    app = talktoharnesses_lifespan(inner)
    queue: asyncio.Queue[Message] = asyncio.Queue()
    await queue.put({"type": "lifespan.startup"})
    sent: list[Message] = []

    async def receive() -> Message:
        return await queue.get()

    async def send(message: Message) -> None:
        sent.append(message)

    with patch.object(
        asgi_mod,
        "_startup",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        await app({"type": "lifespan"}, receive, send)
    assert sent[0]["type"] == "lifespan.startup.failed"
    assert sent[0]["message"] == "startup failed"
    assert "boom" not in sent[0]["message"]
    with pytest.raises(DomainError):
        get_service()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_http_scope_passes_through() -> None:
    seen: list[str] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    app = talktoharnesses_lifespan(inner)

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        return None

    await app({"type": "http", "method": "GET", "path": "/"}, receive, send)
    assert seen == ["http"]


def test_get_service_fails_closed_without_lifespan() -> None:
    with pytest.raises(DomainError) as exc:
        get_service()
    assert "not started" in exc.value.message


def test_default_registry_contains_all_phase7_adapters() -> None:
    service = asgi_mod._build_components().service
    kinds = service._registry.kinds()
    assert kinds == frozenset(
        {
            HarnessKind.GROK,
            HarnessKind.CURSOR,
            HarnessKind.CODEX,
            HarnessKind.CLAUDE,
            HarnessKind.OPENCODE,
            HarnessKind.PRIME_AGENT,
            HarnessKind.MUSE,
            HarnessKind.ANTIGRAVITY,
            HarnessKind.HARNESS,
        }
    )


def test_build_service_fails_closed_without_docker_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from talktoharnesses.remote.sandbox import ensure_docker_cli_available

    def no_which(cmd: str) -> None:
        return None

    # Undo the autouse stub so the real guard runs against a missing CLI.
    monkeypatch.setattr(asgi_mod, "ensure_docker_cli_available", ensure_docker_cli_available)
    monkeypatch.setattr(shutil, "which", no_which)
    with pytest.raises(DomainError) as excinfo:
        asgi_mod._build_components()
    assert excinfo.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert excinfo.value.details["reason"] == "docker_unavailable"


def test_an_unsandboxed_host_needs_neither_docker_nor_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse() -> str:
        raise AssertionError("checked for a sandbox the host does not use")

    monkeypatch.setenv("TTH_SANDBOX_BACKEND", "none")
    monkeypatch.setattr(asgi_mod, "ensure_docker_cli_available", refuse)
    monkeypatch.setattr(asgi_mod, "ensure_posix_host", refuse)

    components = asgi_mod._build_components()

    assert components.local is not None
    assert components.reaper is None and components.logins is None
    assert components.service._registry.kinds() == frozenset(HarnessKind)


@pytest.mark.asyncio
async def test_an_unsandboxed_host_refuses_a_sandbox_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that names a protection must not run without it unawares."""
    monkeypatch.setenv("TTH_SANDBOX_BACKEND", "none")
    service = asgi_mod._build_components().service
    configuration = HarnessConfiguration(
        kind=HarnessKind.CLAUDE,
        working_directory="/work",
        sandbox_policy=SandboxPolicyRef(id=uuid4(), revision=1),
    )

    with pytest.raises(DomainError, match="without a sandbox"):
        await service.create_harness("owner", name="h", configuration=configuration)


@pytest.mark.asyncio
async def test_startup_outwaits_the_lease_of_a_killed_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(asgi_mod, "_LEASE_POLL_SECONDS", 0.01)
    held = DomainError(ErrorCode.WORKER_LEASE_UNAVAILABLE, "worker lease unavailable")
    service = AsyncMock()
    service.start.side_effect = [held, held, None]
    await asgi_mod._start_service(service, wait_for_lease=5)
    assert service.start.await_count == 3

    service.start.side_effect = held
    with pytest.raises(DomainError):
        await asgi_mod._start_service(service, wait_for_lease=0)


def test_appconfig_ready_starts_nothing() -> None:
    from django.apps import apps

    config = apps.get_app_config("talktoharnesses")
    # ready() is a no-op for workers; calling again must not start a service.
    config.ready()
    with pytest.raises(DomainError):
        get_service()


def test_build_service_applies_runtime_policy_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TTH_RUNTIME_IDLE_REAP_SECONDS", "42")
    monkeypatch.setenv("TTH_RUNTIME_MAX_RUNTIMES", "3")

    service = asgi_mod._build_components().service

    policy = service._runtime._policy
    assert policy.idle_reap == 42.0
    assert policy.max_runtimes == 3


def test_build_service_fails_closed_on_invalid_runtime_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TTH_RUNTIME_MAX_RUNTIMES", "0")
    with pytest.raises(ValueError, match="TTH_RUNTIME_MAX_RUNTIMES"):
        asgi_mod._build_components()


def test_scope_reaper_policy_comes_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TTH_SANDBOX_REAPER", "0")
    reaper = asgi_mod._build_components().reaper
    assert reaper is not None and not reaper.policy.enabled

    monkeypatch.setenv("TTH_SANDBOX_REAPER", "1")
    monkeypatch.setenv("TTH_SANDBOX_CONTAINER_IDLE_SECONDS", "900")
    reaper = asgi_mod._build_components().reaper
    assert reaper is not None
    assert reaper.policy.enabled and reaper.policy.container_idle == 900


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_scope_reaper_runs_with_the_lifespan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TTH_SANDBOX_REAPER", "1")
    passes: list[None] = []

    async def tick(self: object) -> None:
        passes.append(None)

    def from_env(environ: dict[str, str] | None = None) -> ScopeReaperPolicy:
        del environ
        return ScopeReaperPolicy(startup_delay=0, interval=60)

    monkeypatch.setattr(ScopeReaper, "tick", tick)
    monkeypatch.setattr(ScopeReaperPolicy, "from_env", from_env)

    await asgi_mod._startup()
    assert asgi_mod._runtime is not None
    reaper = asgi_mod._runtime.reaper
    assert reaper is not None
    for _ in range(50):
        if passes:
            break
        await asyncio.sleep(0.01)
    await asgi_mod._shutdown()

    assert passes == [None]
    assert asgi_mod._runtime is None
    assert reaper._task is None


@pytest.mark.asyncio
async def test_partial_startup_failure_rolls_back_started_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class FakeService:
        async def start(self, _worker_id: str) -> None:
            events.append("service.start")

        async def stop(self) -> None:
            events.append("service.stop")

    class FakeReaper:
        def start(self) -> None:
            events.append("reaper.start")

        async def stop(self) -> None:
            events.append("reaper.stop")

    class FakeLogins:
        async def start(self) -> None:
            events.append("logins.start")
            raise RuntimeError("logins boom")

        async def shutdown(self) -> None:
            events.append("logins.shutdown")

    class FakeLocal:
        async def shutdown(self) -> None:
            events.append("local.shutdown")

    monkeypatch.setattr(
        asgi_mod,
        "_build_components",
        lambda: asgi_mod._Components(
            service=FakeService(),  # type: ignore[arg-type]
            reaper=FakeReaper(),  # type: ignore[arg-type]
            logins=FakeLogins(),  # type: ignore[arg-type]
            local=FakeLocal(),  # type: ignore[arg-type]
            lease_wait_seconds=0.0,
        ),
    )

    with pytest.raises(RuntimeError, match="logins boom"):
        await asgi_mod._startup()

    assert asgi_mod._runtime is None
    assert events == [
        "service.start",
        "reaper.start",
        "logins.start",
        "reaper.stop",
        "service.stop",
        "local.shutdown",
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_running_service_renews_its_clients_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from talktoharnesses.django.models import ApiToken

    # Even with an unrelated env token set, file renewal inspects only the file.
    monkeypatch.setenv("TALKTOHARNESSES_API_TOKEN", "unrelated-env-token")
    monkeypatch.setattr(token_renewal, "CHECK_SECONDS", 0.05)
    caplog.set_level("INFO", logger=token_renewal.logger.name)
    path = tmp_path / "token"
    renewal = token_renewal.start_token_renewal(
        {**os.environ, "TTH_TOKEN_OUTPUT_FILE": str(path), "TTH_TOKEN_USERNAME": "client"}
    )
    assert renewal is not None
    try:
        async with asyncio.timeout(10):
            # Also a service that was restarted without whatever wrote the file.
            while not path.exists() or not path.read_text():
                await asyncio.sleep(0.05)
        first = path.read_text()
        await asyncio.sleep(0.3)
        assert path.read_text() == first, "a token that stays valid is kept"
        # The stored expiry decides, so an old one makes the token end soon.
        soon = datetime.now(UTC) + timedelta(days=1)
        await ApiToken.objects.filter(user__username="client").aupdate(expires_at=soon)
        async with asyncio.timeout(10):
            while path.read_text() == first:
                await asyncio.sleep(0.05)
    finally:
        renewal.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await renewal
    assert any("renewed token file" in record.message for record in caplog.records)


def test_without_a_token_file_nothing_is_renewed() -> None:
    assert token_renewal.start_token_renewal({"TTH_TOKEN_OUTPUT_FILE": " "}) is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_persisted_policy_bound_conversation_fails_closed_without_sandboxes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from talktoharnesses.domain.models import ConversationHarnessBinding, HarnessInstance

    monkeypatch.setenv("TTH_SANDBOX_BACKEND", "none")
    components = asgi_mod._build_components()
    service = components.service
    assert components.local is not None
    policy = SandboxPolicyRef(id=uuid4(), revision=1)
    configuration = HarnessConfiguration(
        kind=HarnessKind.CLAUDE,
        working_directory=str(tmp_path),
        sandbox_policy=policy,
    )
    now = datetime.now(UTC)
    harness = await service._persistence.create_harness(
        HarnessInstance(
            owner_id="owner",
            name="persisted-policy-harness",
            kind=HarnessKind.CLAUDE,
            configuration=configuration,
            created_at=now,
        )
    )
    adapter = service._registry.create(HarnessKind.CLAUDE)
    with pytest.raises(DomainError) as exc:
        await adapter.probe(harness.configuration)
    assert exc.value.code is ErrorCode.INVALID_STATE
    assert components.local._splits == {}

    # Also verify ReadinessProbeMonitor skips/refuses persisted policy-bound harnesses.
    assert (
        await service._readiness._probe_one(
            (await service._persistence.list_configured_harnesses_for_readiness())[0]
        )
        is False
    )
    assert components.local._splits == {}

    # And RuntimeManager executing start/resume for a persisted policy-bound
    # conversation fails closed with INVALID_STATE without launching a split.
    from talktoharnesses.domain.models import Conversation
    from talktoharnesses.domain.transitions import ConversationState

    conversation = Conversation(owner_id="owner", created_at=now, updated_at=now)
    binding = ConversationHarnessBinding(
        conversation_id=conversation.id,
        harness_instance_id=harness.id,
        kind=HarnessKind.CLAUDE,
        configuration=configuration,
        created_at=now,
    )
    await service._persistence.save_snapshot(
        ConversationState(conversation=conversation, binding=binding)
    )
    persisted = await service._persistence.get_worker_snapshot(conversation.id)
    assert persisted.binding is not None
    with pytest.raises(DomainError) as start_exc:
        await service._runtime.start(
            conversation_id=conversation.id,
            owner_id="owner",
            configuration=persisted.binding.configuration,
        )
    assert start_exc.value.code is ErrorCode.INVALID_STATE
    with pytest.raises(DomainError) as resume_exc:
        await service._runtime.resume(
            conversation_id=conversation.id,
            owner_id="owner",
            configuration=persisted.binding.configuration,
            native_session_id="native-1",
        )
    assert resume_exc.value.code is ErrorCode.INVALID_STATE
    assert components.local._splits == {}
