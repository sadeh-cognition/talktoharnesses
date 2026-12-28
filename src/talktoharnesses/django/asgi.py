"""ASGI lifespan composition for talktoharnesses.

Host projects wire this into their own ``asgi.py``::

    from django.core.asgi import get_asgi_application
    from talktoharnesses.django.asgi import talktoharnesses_lifespan

    application = talktoharnesses_lifespan(get_asgi_application())

Run with Uvicorn (host-owned process)::

    uvicorn host.asgi:application --host 127.0.0.1

Authentication authorizes the client-facing API; it does not configure the
proxy-to-split security boundary. Harness programs run in proxy-managed Docker
sandboxes spawned on demand and tracked in the database, or, where the operator
sets ``TTH_SANDBOX_BACKEND=none``, as unsandboxed local processes.

The host owns Django settings, migrations, URL inclusion, and Uvicorn
invocation. This package does not auto-run migrations, provide a CLI, or
modify host middleware/settings.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, NamedTuple

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.django.auth import validate_jwt_settings
from talktoharnesses.django.broker import DjangoCommittedEventBroker
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore
from talktoharnesses.django.sandbox_store import DjangoSandboxStore
from talktoharnesses.django.token_renewal import start_token_renewal
from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.remote._posix import ensure_posix_host
from talktoharnesses.remote.local_splits import LocalSplits, sandbox_backend
from talktoharnesses.remote.login_containers import DockerLoginContainers
from talktoharnesses.remote.login_flows import LoginFlows
from talktoharnesses.remote.provider_configs import HostProviderConfigs
from talktoharnesses.remote.registry import build_remote_adapter_registry, running_adapter
from talktoharnesses.remote.sandbox import (
    SandboxConfig,
    ensure_docker_cli_available,
)
from talktoharnesses.remote.scope_reaper import ScopeReaper, ScopeReaperPolicy
from talktoharnesses.remote.scoped_sandboxes import ScopedSandboxManager
from talktoharnesses.runtime.manager import RuntimeManager
from talktoharnesses.runtime.policy import RuntimePolicy

logger = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

# When this process started, before any harness was probed in it. A client that
# keeps what a probe advertised reads it again when it is older than this: the
# harnesses of an upgraded proxy may offer other models.
STARTED_AT = datetime.now(UTC)

# How often a starting proxy asks again for a lease a killed one left behind.
_LEASE_POLL_SECONDS = 1.0


@dataclass(slots=True)
class _ActiveRuntime:
    """Process-local components owned by the active ASGI lifespan."""

    service: TalkToHarnessesService
    reaper: ScopeReaper | None = None
    logins: LoginFlows | None = None
    local: LocalSplits | None = None
    token_renewal: asyncio.Task[None] | None = None


# One runtime instance per process/event loop (set on lifespan startup).
_runtime: _ActiveRuntime | None = None


def get_service() -> TalkToHarnessesService:
    """Return the process-local service started by :func:`talktoharnesses_lifespan`.

    Fails closed when the ASGI wrapper was not installed or startup has not
    completed. API routers must use this accessor rather than constructing a
    second service.
    """
    if _runtime is None:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            "talktoharnesses service is not started; "
            "wrap the ASGI app with talktoharnesses_lifespan",
        )
    return _runtime.service


def set_service_for_tests(service: TalkToHarnessesService) -> None:
    """Install a started service as the process-local runtime handle (tests only)."""
    global _runtime
    _runtime = _ActiveRuntime(service=service)


def reset_service_for_tests() -> None:
    """Clear the process-local service handle (tests only)."""
    global _runtime
    _runtime = None


def _utc_clock() -> datetime:
    return datetime.now(UTC)


class _Backend(NamedTuple):
    sandboxes: ScopedSandboxManager | LocalSplits
    provider_config: SandboxConfig
    sandbox_policies: DjangoSandboxPolicyStore | None = None
    reaper: ScopeReaper | None = None
    logins: LoginFlows | None = None
    local: LocalSplits | None = None
    wait_for_lease: bool = False


class _Components(NamedTuple):
    service: TalkToHarnessesService
    # What only a host with Docker sandboxes has.
    reaper: ScopeReaper | None = None
    logins: LoginFlows | None = None
    # What only a host without them has.
    local: LocalSplits | None = None
    lease_wait_seconds: float = 0.0


def _build_backend() -> _Backend:
    if sandbox_backend(os.environ) == "none":
        logger.warning(
            "harnesses run WITHOUT a sandbox (TTH_SANDBOX_BACKEND=none): agents can read and "
            "change everything this user can"
        )
        splits = LocalSplits(SandboxConfig.from_env())
        return _Backend(
            sandboxes=splits,
            provider_config=splits.provider_config,
            local=splits,
            wait_for_lease=True,
        )
    # TalkToHarnesses' host runtime relies on POSIX locks, Unix sockets, and
    # Linux UID/GID mapping; on Windows it runs inside Docker or WSL2.
    ensure_posix_host()
    # Every harness runs in a Docker sandbox; refuse to start without the CLI.
    ensure_docker_cli_available()
    policies = DjangoSandboxPolicyStore()
    config = SandboxConfig.from_env()
    sandboxes = ScopedSandboxManager(config, store=DjangoSandboxStore(), policies=policies)
    # Provider sign-ins run each kind's own CLI in a login container (ADR 0010).
    logins = LoginFlows(config, DockerLoginContainers(config), clock=_utc_clock)
    return _Backend(
        sandboxes=sandboxes,
        provider_config=config,
        sandbox_policies=policies,
        reaper=ScopeReaper(sandboxes, ScopeReaperPolicy.from_env()),
        logins=logins,
        wait_for_lease=False,
    )


def _build_components() -> _Components:
    """Construct the default production composition for one ASGI process."""
    # Fail closed on invalid JWT config before accepting HTTP traffic.
    validate_jwt_settings()
    backend = _build_backend()
    runtime_policy = RuntimePolicy.from_env()
    persistence = DjangoPersistence()
    registry = build_remote_adapter_registry(backend.sandboxes)
    runtime = RuntimeManager(persistence, registry, policy=runtime_policy, clock=_utc_clock)
    service = TalkToHarnessesService(
        persistence,
        registry,
        DjangoCommittedEventBroker(),
        _utc_clock,
        runtime,
        readiness_adapter_factory=partial(running_adapter, backend.sandboxes),
        sandbox_policies=backend.sandbox_policies,
        stop_sandbox=backend.sandboxes.stop,
        sandbox_status=backend.sandboxes.status,
        prepare_sandbox=backend.sandboxes.prepare,
        credentials=backend.sandboxes.credentials,
        provider_logins=backend.logins,
        provider_configs=HostProviderConfigs(backend.provider_config),
    )
    lease_wait_seconds = runtime_policy.lease_duration + 5 if backend.wait_for_lease else 0.0
    return _Components(
        service,
        reaper=backend.reaper,
        logins=backend.logins,
        local=backend.local,
        lease_wait_seconds=lease_wait_seconds,
    )


async def _start_service(service: TalkToHarnessesService, *, wait_for_lease: float) -> None:
    """Start the worker, waiting up to ``wait_for_lease`` seconds for the lease
    of a proxy that was killed: Windows has no other way to end one from
    outside, and no container runtime starts this one again."""
    deadline = asyncio.get_running_loop().time() + wait_for_lease
    while True:
        try:
            await service.start(_worker_id())
            return
        except DomainError as exc:
            if (
                exc.code is not ErrorCode.WORKER_LEASE_UNAVAILABLE
                or asyncio.get_running_loop().time() >= deadline
            ):
                raise
        logger.info("another worker still holds the lease; waiting for it to end or expire")
        await asyncio.sleep(_LEASE_POLL_SECONDS)


def _worker_id() -> str:
    host = socket.gethostname()
    return f"asgi-{host}-{os.getpid()}"


async def _stop_runtime(
    *,
    service: TalkToHarnessesService | None,
    reaper: ScopeReaper | None,
    logins: LoginFlows | None,
    local: LocalSplits | None,
    renewal: asyncio.Task[None] | None,
) -> None:
    if renewal is not None:
        renewal.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await renewal
    if logins is not None:
        # A login container holds a real secret; none outlives the proxy.
        await logins.shutdown()
    if reaper is not None:
        await reaper.stop()
    if service is None:
        if local is not None:
            await local.shutdown()
        return
    try:
        await service.stop()
    finally:
        if local is not None:
            await local.shutdown()
        logger.info("talktoharnesses service stopped")


async def _startup() -> TalkToHarnessesService:
    global _runtime
    components = _build_components()
    started_service: TalkToHarnessesService | None = None
    started_reaper: ScopeReaper | None = None
    started_logins: LoginFlows | None = None
    started_renewal: asyncio.Task[None] | None = None
    try:
        await _start_service(components.service, wait_for_lease=components.lease_wait_seconds)
        started_service = components.service
        if components.reaper is not None:
            components.reaper.start()
            started_reaper = components.reaper
        if components.logins is not None:
            await components.logins.start()
            started_logins = components.logins
        started_renewal = start_token_renewal()
        _runtime = _ActiveRuntime(
            service=started_service,
            reaper=started_reaper,
            logins=started_logins,
            local=components.local,
            token_renewal=started_renewal,
        )
    except BaseException:
        _runtime = None
        with contextlib.suppress(Exception):
            await _stop_runtime(
                service=started_service,
                reaper=started_reaper,
                logins=started_logins,
                local=components.local,
                renewal=started_renewal,
            )
        raise
    logger.info("talktoharnesses service started worker_id=%s", _worker_id())
    return started_service


async def _shutdown() -> None:
    global _runtime
    active = _runtime
    _runtime = None
    if active is None:
        return
    await _stop_runtime(
        service=active.service,
        reaper=active.reaper,
        logins=active.logins,
        local=active.local,
        renewal=active.token_renewal,
    )


def talktoharnesses_lifespan(app: ASGIApp) -> ASGIApp:
    """Wrap a Django ASGI application with talktoharnesses worker lifespan.

    HTTP/WebSocket scopes pass through unchanged. Lifespan startup constructs
    and starts one :class:`TalkToHarnessesService` per process; failure is
    reported to the ASGI server so traffic is not served without a worker.
    """

    async def asgi(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan":
            await app(scope, receive, send)
            return

        while True:
            message = await receive()
            msg_type = message.get("type")
            if msg_type == "lifespan.startup":
                try:
                    await _startup()
                except Exception:
                    logger.exception("talktoharnesses lifespan startup failed")
                    await send(
                        {
                            "type": "lifespan.startup.failed",
                            "message": "startup failed",
                        }
                    )
                    return
                await send({"type": "lifespan.startup.complete"})
            elif msg_type == "lifespan.shutdown":
                try:
                    await _shutdown()
                except Exception:
                    logger.exception("talktoharnesses lifespan shutdown failed")
                    await send(
                        {
                            "type": "lifespan.shutdown.failed",
                            "message": "shutdown failed",
                        }
                    )
                    return
                await send({"type": "lifespan.shutdown.complete"})
                return

    return asgi
