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
from talktoharnesses.remote.registry import (
    build_remote_adapter_registry,
    running_local_adapter,
    running_sandbox_adapter,
)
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

# One service instance per process/event loop (set on lifespan startup).
_service: TalkToHarnessesService | None = None
_scope_reaper: ScopeReaper | None = None
_login_flows: LoginFlows | None = None
_local_splits: LocalSplits | None = None
_token_renewal: asyncio.Task[None] | None = None

# How often a starting proxy asks again for a lease a killed one left behind.
_LEASE_POLL_SECONDS = 1.0


def get_service() -> TalkToHarnessesService:
    """Return the process-local service started by :func:`talktoharnesses_lifespan`.

    Fails closed when the ASGI wrapper was not installed or startup has not
    completed. API routers must use this accessor rather than constructing a
    second service.
    """
    if _service is None:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            "talktoharnesses service is not started; "
            "wrap the ASGI app with talktoharnesses_lifespan",
        )
    return _service


def reset_service_for_tests() -> None:
    """Clear the process-local service handle (tests only)."""
    global _service, _scope_reaper, _login_flows, _local_splits, _token_renewal
    _service = None
    _scope_reaper = None
    _login_flows = None
    _local_splits = None
    _token_renewal = None


def _utc_clock() -> datetime:
    return datetime.now(UTC)


class _Components(NamedTuple):
    service: TalkToHarnessesService
    # What only a host with Docker sandboxes has.
    reaper: ScopeReaper | None = None
    logins: LoginFlows | None = None
    # What only a host without them has.
    local: LocalSplits | None = None


def _build_components() -> _Components:
    """Construct the default production composition for one ASGI process."""
    if sandbox_backend(os.environ) == "none":
        return _build_unsandboxed_components()
    # TalkToHarnesses' host runtime relies on POSIX locks, Unix sockets, and
    # Linux UID/GID mapping; on Windows it runs inside Docker or WSL2.
    ensure_posix_host()
    # Fail closed on invalid JWT config before accepting HTTP traffic.
    validate_jwt_settings()
    # Every harness runs in a Docker sandbox; refuse to start without the CLI.
    ensure_docker_cli_available()

    persistence = DjangoPersistence()
    # Every kind is remote: its Docker sandbox is spawned on demand and
    # tracked in the sandbox store so restarts reattach to it.
    policies = DjangoSandboxPolicyStore()
    config = SandboxConfig.from_env()
    sandboxes = ScopedSandboxManager(config, store=DjangoSandboxStore(), policies=policies)
    # Provider sign-ins run each kind's own CLI in a login container (ADR 0010).
    logins = LoginFlows(config, DockerLoginContainers(config), clock=_utc_clock)
    registry = build_remote_adapter_registry(sandboxes)
    broker = DjangoCommittedEventBroker()
    runtime = RuntimeManager(
        persistence, registry, policy=RuntimePolicy.from_env(), clock=_utc_clock
    )
    service = TalkToHarnessesService(
        persistence,
        registry,
        broker,
        _utc_clock,
        runtime,
        readiness_adapter_factory=partial(running_sandbox_adapter, sandboxes),
        sandbox_policies=policies,
        stop_sandbox=sandboxes.stop,
        sandbox_status=sandboxes.status,
        prepare_sandbox=sandboxes.prepare,
        credentials=sandboxes.credentials,
        provider_logins=logins,
        provider_configs=HostProviderConfigs(config),
    )
    return _Components(service, ScopeReaper(sandboxes, ScopeReaperPolicy.from_env()), logins)


def _build_unsandboxed_components() -> _Components:
    """The composition of a host whose operator turned sandboxes off: every
    harness runs as this process's user, on any platform and without Docker.

    No policy store, so a harness that names a sandbox policy is refused, and
    no sign-ins, which need a login container.
    """
    validate_jwt_settings()
    logger.warning(
        "harnesses run WITHOUT a sandbox (TTH_SANDBOX_BACKEND=none): agents can read and "
        "change everything this user can"
    )
    persistence = DjangoPersistence()
    splits = LocalSplits(SandboxConfig.from_env())
    registry = build_remote_adapter_registry(splits)
    runtime = RuntimeManager(
        persistence, registry, policy=RuntimePolicy.from_env(), clock=_utc_clock
    )
    service = TalkToHarnessesService(
        persistence,
        registry,
        DjangoCommittedEventBroker(),
        _utc_clock,
        runtime,
        readiness_adapter_factory=partial(running_local_adapter, splits),
        stop_sandbox=splits.stop,
        sandbox_status=splits.status,
        prepare_sandbox=splits.prepare,
        credentials=splits.credentials,
        provider_configs=HostProviderConfigs(splits.provider_config),
    )
    return _Components(service, local=splits)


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


async def _startup() -> TalkToHarnessesService:
    global _service, _scope_reaper, _login_flows, _local_splits, _token_renewal
    service, reaper, logins, local = _build_components()
    lease = RuntimePolicy.from_env().lease_duration
    await _start_service(service, wait_for_lease=0 if local is None else lease + 5)
    _service = service
    _local_splits = local
    if reaper is not None:
        reaper.start()
    _scope_reaper = reaper
    if logins is not None:
        await logins.start()
    _login_flows = logins
    _token_renewal = start_token_renewal()
    logger.info("talktoharnesses service started worker_id=%s", _worker_id())
    return service


async def _shutdown() -> None:
    global _service, _scope_reaper, _login_flows, _local_splits, _token_renewal
    service = _service
    reaper = _scope_reaper
    logins = _login_flows
    local = _local_splits
    renewal = _token_renewal
    _service = None
    _scope_reaper = None
    _login_flows = None
    _local_splits = None
    _token_renewal = None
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
        return
    try:
        await service.stop()
    finally:
        if local is not None:
            await local.shutdown()
        logger.info("talktoharnesses service stopped")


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
