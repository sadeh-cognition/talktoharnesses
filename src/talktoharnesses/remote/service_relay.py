"""Host-side relay that forwards a policy's local services into its sandboxes.

A sandbox policy can name TCP services the proxy host reaches, such as a
read-only database login on the host's loopback. The split container stays on
its internal scope network: its gateway listens on that network at each
service's port, under the service's name as a network alias, and pipes every
connection over a Unix socket in its private state directory to this relay,
which runs in the proxy process and opens the TCP connection to the service.
Nothing the policy does not name is reachable. A proxy that runs in a
container connects to a loopback service through the host it runs on
(``host.docker.internal``), since its own loopback is the container's.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import socket
import sys
import threading
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from uuid import UUID

from tth_types.sandbox import LocalService, SandboxPolicyRevision

from talktoharnesses.gateway.routes import SERVICE_SOCKET_DIR, service_socket
from talktoharnesses.gateway.streams import splice
from talktoharnesses.remote import host_paths
from talktoharnesses.remote.docker_ops import HOST_GATEWAY_ALIAS, rewrite_loopback_host
from talktoharnesses.remote.mcp_relay import bind_unix_socket

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 10.0
_START_TIMEOUT = 5.0
_STOP_TIMEOUT = 5.0


def service_socket_path(state: Path, name: str) -> Path:
    """Where the relay serves the service ``name`` for the scope at ``state``."""
    return Path(service_socket(str(state), name))


class _ServiceRelay:
    """One scope's services, served on a private event loop in a daemon thread."""

    def __init__(
        self,
        state: Path,
        policy: UUID,
        services: tuple[LocalService, ...],
        *,
        loopback_alias: str | None,
    ) -> None:
        self.state = state
        self.policy = policy
        self.services = services
        self.loopback_alias = loopback_alias
        self._sockets: list[tuple[LocalService, socket.socket]] = []
        # Each socket file's identity, (st_dev, st_ino), as this relay bound it.
        self._bound: dict[Path, tuple[int, int]] = {}
        self._ready = threading.Event()
        self._failure: BaseException | None = None
        # The loop exists before its thread runs, so stop() can always reach it.
        self._runner = asyncio.Runner(loop_factory=asyncio.new_event_loop)
        self._stopping = asyncio.Event()
        self._connections: set[asyncio.StreamWriter] = set()
        self.thread = threading.Thread(
            target=self._serve, name=f"tth-service-relay-{state.name}", daemon=True
        )

    def start(self) -> None:
        """Blocking; bind the sockets and serve them. A failure leaves nothing to stop."""
        try:
            for service in self.services:
                path = service_socket_path(self.state, service.name)
                self._sockets.append((service, bind_unix_socket(path)))
                status = path.stat()
                self._bound[path] = (status.st_dev, status.st_ino)
            self.thread.start()
            if not self._ready.wait(_START_TIMEOUT):
                raise RuntimeError("The local service relay did not start.")
            if self._failure is not None:
                raise self._failure
        except BaseException:
            self.stop()
            raise

    def serving(self) -> bool:
        """Its thread runs and every socket file is still the one it bound.

        Another proxy process sharing the state root replaces the files when it
        starts its own relay for the scope, and leaves them dead when it exits.
        """
        if not self.thread.is_alive():
            return False
        for path, bound in self._bound.items():
            try:
                status = path.stat()
            except OSError:
                return False
            if (status.st_dev, status.st_ino) != bound:
                return False
        return True

    def stop(self) -> None:
        with contextlib.suppress(RuntimeError):
            # Queued before the loop runs, it ends the relay as soon as it starts;
            # once the runner has closed, the relay has already ended.
            self._runner.get_loop().call_soon_threadsafe(self._stopping.set)
        if self.thread.ident is not None:
            self.thread.join(timeout=_STOP_TIMEOUT)
        else:
            self._runner.close()
        for _service, sock in self._sockets:
            sock.close()
        for path, bound in self._bound.items():
            # Only its own files: another process may have bound the path since.
            with contextlib.suppress(OSError):
                status = path.stat()
                if (status.st_dev, status.st_ino) == bound:
                    path.unlink()

    def _serve(self) -> None:
        with self._runner:
            self._runner.run(self._run())

    async def _run(self) -> None:
        servers: list[asyncio.Server] = []
        try:
            for service, sock in self._sockets:
                servers.append(await _serve_unix(partial(self._handle, service), sock))
        except BaseException as exc:
            self._failure = exc
            raise
        finally:
            self._ready.set()
        try:
            await self._stopping.wait()
        finally:
            for server in servers:
                server.close()
            # Server.wait_closed waits for open connections; end them first.
            for writer in list(self._connections):
                writer.close()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_STOP_TIMEOUT):
                    for server in servers:
                        await server.wait_closed()

    def _upstream_host(self, service: LocalService) -> str:
        if self.loopback_alias is None:
            return service.host
        return rewrite_loopback_host(service.host, self.loopback_alias)

    async def _handle(
        self,
        service: LocalService,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        host = self._upstream_host(service)
        self._connections.add(writer)
        try:
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    upstream = await asyncio.open_connection(host, service.port)
            except (OSError, TimeoutError):
                # Only the policy's own coordinates: no traffic is ever logged.
                logger.warning(
                    "local_service_unavailable policy=%s service=%s upstream=%s:%s",
                    self.policy,
                    service.name,
                    host,
                    service.port,
                )
                writer.close()
                return
            self._connections.add(upstream[1])
            try:
                await splice((reader, writer), upstream)
            finally:
                self._connections.discard(upstream[1])
        finally:
            self._connections.discard(writer)


async def _serve_unix(
    handler: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
    sock: socket.socket,
) -> asyncio.Server:
    """Serve ``sock`` without asyncio's cleanup of its file, which stop() does.

    A long path's socket is bound through a directory descriptor closed since
    (``bind_unix_socket``), so its address names whatever now has that number;
    from 3.13 asyncio stats it to clean up, which fails when it is no directory.
    """
    if sys.version_info >= (3, 13):
        return await asyncio.start_unix_server(handler, sock=sock, cleanup_socket=False)
    return await asyncio.start_unix_server(handler, sock=sock)


_relays: dict[Path, _ServiceRelay] = {}
# Guards _relays only; a relay starts and stops under its state's own lock, so
# a slow stop holds up no other scope.
_relays_lock = threading.Lock()
_state_locks: dict[Path, threading.Lock] = {}


def _state_lock(state: Path) -> threading.Lock:
    with _relays_lock:
        return _state_locks.setdefault(state, threading.Lock())


def _clear_sockets(state: Path) -> None:
    shutil.rmtree(state / SERVICE_SOCKET_DIR, ignore_errors=True)


def ensure_service_relay(state: Path, revision: SandboxPolicyRevision) -> None:
    """Blocking; serve ``revision``'s local services for ``state``, idempotently.

    A relay still serving the same services keeps running; otherwise it is
    replaced, taking the socket files over from any other process. A policy
    without local services gets none, and no socket. Callers hold the scope
    lock, so the state directory cannot be removed meanwhile.
    """
    state = state.resolve()
    services = revision.policy.local_services
    with _state_lock(state):
        with _relays_lock:
            running = _relays.get(state)
            if running is not None and running.serving() and running.services == services:
                return
            _relays.pop(state, None)
        if running is not None:
            running.stop()
        _clear_sockets(state)
        if not services:
            return
        (state / SERVICE_SOCKET_DIR).mkdir(mode=0o700)
        relay = _ServiceRelay(
            state,
            revision.ref.id,
            services,
            loopback_alias=HOST_GATEWAY_ALIAS if host_paths.in_container() else None,
        )
        try:
            relay.start()
        except BaseException:
            _clear_sockets(state)
            raise
        with _relays_lock:
            _relays[state] = relay


def stop_service_relay(state: Path) -> None:
    """Blocking; stop ``state``'s relay, if this process runs one, and remove its sockets.

    Preparing the sandbox again restarts it.
    """
    state = state.resolve()
    with _state_lock(state):
        with _relays_lock:
            relay = _relays.pop(state, None)
        if relay is not None:
            relay.stop()
        _clear_sockets(state)
