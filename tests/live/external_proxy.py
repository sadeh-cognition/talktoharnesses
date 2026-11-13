"""The proxy image (deploy/proxy.Dockerfile) as the live gates run it.

The proxy always runs in its container, so every gate exercises what ships:
the entrypoint and its token setup, host-path translation for the sandboxes
the proxy creates beside itself, and reaching scope gateways over
``TTH_GATEWAY_NETWORK``. :class:`ContainerProxy` runs one per test under a
temporary root, drives the host daemon through its socket, and can SIGKILL it,
restart it (same container, same worker id) or replace it (a new container, a
new worker id), reading its SQLite database from the host meanwhile.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from talktoharnesses.client import AsyncTalkToHarnessesClient
from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.remote.sandbox_auth import AUTH_FILE_DEFAULTS
from talktoharnesses.remote.scope_layout import SCOPE_NAME, ScopeLayout
from talktoharnesses.remote.scope_reaper import last_used

REPO_ROOT = Path(__file__).resolve().parents[2]
TOKEN_USERNAME = "live"
PROXY_IMAGE_ENV = "TALKTOHARNESSES_PROXY_IMAGE"
_BUILT_PROXY_IMAGE = "tth-proxy:live-test"
# How the proxy container reaches a server the test runs on the host.
HOST_GATEWAY = "host.docker.internal"


@dataclass(frozen=True)
class ProxyLayout:
    """One proxy's private directories under a temporary root.

    ``workspace`` is the project root sandboxes mount; ``data`` holds what the
    proxy image keeps under ``/var/lib/tth``.
    """

    root: Path

    @property
    def workspace(self) -> Path:
        return self.root / "workspace"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def db(self) -> Path:
        return self.data / "db" / "db.sqlite3"

    @property
    def log(self) -> Path:
        return self.data / "log" / "backend.log"

    @property
    def state(self) -> Path:
        return self.data / "sandboxes"

    @property
    def token_file(self) -> Path:
        return self.data / "token" / TOKEN_USERNAME

    @property
    def auth(self) -> Path:
        """Synthetic logins for the echo adapters."""
        return self.root / "auth"

    def create(self) -> None:
        for directory in (self.workspace, self.state, self.token_file.parent, self.auth):
            directory.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class ProxyEnvironment:
    """What the proxy container gets beyond the gate's defaults.

    ``mounts`` are host directories bound at their own paths, such as the
    login directories whose files ``variables`` name.
    """

    variables: dict[str, str] = field(default_factory=dict[str, str])
    mounts: tuple[Path, ...] = ()


def provider_environment(kind: HarnessKind) -> ProxyEnvironment:
    """The host's own login for ``kind``, mounted the way an operator mounts it.

    The container gets no API key, so the session proves the login file.
    """
    spec = AUTH_FILE_DEFAULTS[kind]
    configured = os.environ.get(spec.environment_variable)
    if configured:
        auth_file = Path(configured)
    else:
        home = os.environ.get("HOME")
        if home is None:
            pytest.fail(f"{kind.value} live gate requires HOME or {spec.environment_variable}")
        auth_file = Path(home) / spec.default_relative_path
    if not auth_file.is_file():
        pytest.fail(f"{kind.value} login was not found: {auth_file}")
    return ProxyEnvironment(
        variables={spec.environment_variable: str(auth_file)}, mounts=(auth_file.parent,)
    )


# File name, synthetic content and echo adapter factory per kind.
_ECHO = {
    HarnessKind.CLAUDE: (
        ".credentials.json",
        '{"claudeAiOauth":{"accessToken":"test-only"}}',
        "tth_claude.testing:echo_adapter_factory",
    ),
    HarnessKind.OPENCODE: (
        "auth.json",
        '{"opencode":{"type":"api","key":"test-only"}}',
        "tth_opencode.testing:spawn_echo_adapter_factory",
    ),
}


def echo_environment(layout: ProxyLayout, *kinds: HarnessKind) -> ProxyEnvironment:
    """Boot each kind's sandboxed split with its echo adapter instead of the SDK.

    The echo adapters need no credential, but sandbox creation seeds the kind's
    auth file, so each kind gets a synthetic one.
    """
    variables: dict[str, str] = {}
    for kind in kinds:
        name, content, factory = _ECHO[kind]
        upper = kind.value.upper()
        auth_file = layout.auth / kind.value / name
        auth_file.parent.mkdir(parents=True, exist_ok=True)
        auth_file.write_text(content, encoding="utf-8")
        variables |= {
            f"TTH_SANDBOX_{upper}_AUTH_FILE": str(auth_file),
            # Forward the factory override into the container instead of a credential.
            f"TTH_SANDBOX_ENV_{upper}": "TTH_SPLIT_ADAPTER_FACTORY",
            f"TTH_SPLIT_ADAPTER_FACTORY_{upper}": factory,
        }
    return ProxyEnvironment(variables=variables, mounts=(layout.auth,))


def build_proxy_image() -> str:
    """The proxy image: ``TALKTOHARNESSES_PROXY_IMAGE``, else built from this tree."""
    image = os.environ.get(PROXY_IMAGE_ENV)
    if image:
        return image
    subprocess.run(
        ["docker", "buildx", "bake", "--load", "proxy"],
        cwd=REPO_ROOT,
        env={**os.environ, "TAG": _BUILT_PROXY_IMAGE.partition(":")[2]},
        check=True,
    )
    return _BUILT_PROXY_IMAGE


def scope_names(state: Path) -> list[str]:
    """The sandbox scopes under a proxy's state directory, least recently used first.

    Listed and ordered as the proxy's reaper lists and judges them.
    """
    if not state.is_dir():
        return []
    layouts = [
        ScopeLayout(path.name, state)
        for path in sorted(state.iterdir())
        if SCOPE_NAME.fullmatch(path.name) and path.is_dir() and not path.is_symlink()
    ]
    return [layout.name for layout in sorted(layouts, key=last_used)]


def conversation_scopes(db: Path, state: Path, conversation_id: UUID) -> list[str]:
    """The scopes that can host ``conversation_id``, least recently used first.

    A scope is not recorded per conversation, so these are the scopes of its
    active binding's kind; a gate's conversation is the last to use its own.
    """
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        kinds = connection.execute(
            "SELECT kind FROM talktoharnesses_binding WHERE conversation_id = ? AND is_active",
            (conversation_id.hex,),
        ).fetchall()
        scopes = {
            str(scope)
            for (scope,) in connection.execute(
                "SELECT scope FROM talktoharnesses_sandbox WHERE kind IN "
                f"({', '.join('?' for _ in kinds)})",
                [kind for (kind,) in kinds],
            )
        }
    finally:
        connection.close()
    return [name for name in scope_names(state) if name in scopes]


def daemon_socket() -> Path:
    """The host daemon's socket, which the proxy container drives as its own."""
    host = os.environ.get("DOCKER_HOST") or "unix:///var/run/docker.sock"
    if not host.startswith("unix://"):
        pytest.fail(f"the containerized proxy needs a local Docker socket to mount, not {host}")
    socket_path = Path(host.removeprefix("unix://"))
    if not socket_path.is_socket():
        pytest.fail(f"no Docker socket at {socket_path}")
    return socket_path


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ContainerProxy:
    """The proxy image driving the host daemon, on its own network and port."""

    def __init__(self, layout: ProxyLayout, environment: ProxyEnvironment, *, image: str) -> None:
        self.layout = layout
        self.environment = environment
        self.image = image
        self.port = _free_port()
        suffix = secrets.token_hex(4)
        self.name = f"tth-live-proxy-{suffix}"
        self.network = f"tth-live-{suffix}"
        self._container: Any | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/v1/"

    @property
    def token(self) -> str:
        return self.layout.token_file.read_text(encoding="utf-8").strip()

    def client(self) -> AsyncTalkToHarnessesClient:
        return AsyncTalkToHarnessesClient(self.base_url, token=self.token, timeout=None)

    async def start(self, *, timeout: float = 180.0) -> None:
        await asyncio.to_thread(self._start_container)
        await self._wait_up(timeout)

    async def restart(self, *, timeout: float = 180.0) -> None:
        """Start the stopped container again: same hostname, same PID 1, same worker id."""
        await self.start(timeout=timeout)

    async def replace(self, *, timeout: float = 180.0) -> None:
        """Start a new container in place of a killed one, the way a recreate does.

        The new container has a new worker id; on SQLite it may only take the
        single supervisor lease once the dead container's lease expired.
        """
        await asyncio.to_thread(self._remove_container)
        await asyncio.sleep(self._worker_lease_expires_in() + 1.0)
        self.name = f"tth-live-proxy-{secrets.token_hex(4)}"
        await self.start(timeout=timeout)

    async def kill(self) -> None:
        """Stop the proxy the way a crash does: no shutdown, no lease release."""
        if self._container is not None and self._running():
            await asyncio.to_thread(self._container.kill)

    async def stop(self) -> None:
        """A graceful stop: the lifespan shutdown runs."""
        if self._container is not None:
            await asyncio.to_thread(self._container.stop, timeout=30)

    async def freeze(self, seconds: float) -> None:
        """Freeze the proxy's processes for ``seconds``, as a host that sleeps does."""
        assert self._container is not None
        await asyncio.to_thread(self._container.pause)
        try:
            await asyncio.sleep(seconds)
        finally:
            await asyncio.to_thread(self._container.unpause)

    def _start_container(self) -> None:
        import docker
        from docker.errors import NotFound

        client = docker.from_env()
        try:
            if self._container is not None:
                self._container.start()
                return
            try:
                client.networks.get(self.network)
            except NotFound:
                client.networks.create(self.network, driver="bridge")
            self._run(client)
        finally:
            client.close()

    def _run(self, client: Any) -> None:
        workspace = str(self.layout.workspace)
        binds = {
            str(path): {"bind": str(path), "mode": "rw"}
            for path in (self.layout.workspace, *self.environment.mounts)
        }
        passed = {
            name: value for name in ("TTH_SANDBOX_IMAGE_TAG",) if (value := os.environ.get(name))
        }
        self._container = client.containers.run(
            self.image,
            name=self.name,
            detach=True,
            network=self.network,
            ports={"8010/tcp": ("127.0.0.1", self.port)},
            extra_hosts={HOST_GATEWAY: "host-gateway"},
            volumes={
                str(daemon_socket()): {"bind": "/var/run/docker.sock", "mode": "rw"},
                **binds,
                str(self.layout.data): {"bind": "/var/lib/tth", "mode": "rw"},
            },
            environment={
                "HOST_UID": str(os.getuid()),
                "HOST_GID": str(os.getgid()),
                "TTH_SANDBOX_MOUNT_ROOTS": workspace,
                "TTH_GATEWAY_NETWORK": self.network,
                # Record the endpoints the gateways deny (tests/live/gateway_denials.py).
                "TTH_GATEWAY_LOG_DENIED_PATHS": "1",
                "TTH_TOKEN_USERNAME": TOKEN_USERNAME,
                "TTH_TOKEN_OUTPUT_FILE": f"/var/lib/tth/token/{TOKEN_USERNAME}",
                # The reaper also collects images on the shared daemon.
                "TTH_SANDBOX_REAPER": "0",
                **passed,
                **self.environment.variables,
            },
        )

    def _remove_container(self) -> None:
        import docker
        from docker.errors import NotFound

        client = docker.from_env()
        try:
            with contextlib.suppress(NotFound):
                client.containers.get(self.name).remove(force=True)
        finally:
            client.close()
        self._container = None

    def _running(self) -> bool:
        if self._container is None:
            return False
        with contextlib.suppress(Exception):
            self._container.reload()
            return self._container.status in {"created", "running"}
        return False

    async def _wait_up(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        async with AsyncTalkToHarnessesClient(self.base_url, timeout=2.0) as probe:
            while time.monotonic() < deadline:
                if not self._running():
                    raise AssertionError(
                        f"proxy exited during startup; log tail:\n{self.logs()[-4000:]}"
                    )
                # Not /ready, which also wants a fresh harness probe: a fresh
                # proxy has none. Commands sent before startup recovery ends
                # are refused as worker_unavailable, which the client retries.
                with contextlib.suppress(Exception):
                    if (await probe.health()).get("status") == "ok":
                        return
                await asyncio.sleep(0.5)
        raise AssertionError(f"proxy not up after {timeout}s; log tail:\n{self.logs()[-4000:]}")

    def _worker_lease_expires_in(self) -> float:
        """Seconds until the SQLite supervisor lease a killed proxy left expires."""
        if not self.layout.db.exists():
            return 0.0
        rows = self.query("SELECT expires_at FROM talktoharnesses_worker_lease")
        if not rows:
            return 0.0
        expires = datetime.fromisoformat(str(rows[0][0]))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        return max(0.0, (expires - datetime.now(UTC)).total_seconds())

    def container_logs(self) -> str:
        if self._container is None:
            return ""
        with contextlib.suppress(Exception):
            raw = self._container.logs()
            return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        return ""

    def logs(self) -> str:
        """The proxy's log file; the container's output while there is none yet.

        The server writes every record to both, so reading both doubles them.
        Before the file exists, only the container's output (the entrypoint,
        migrations) explains a failed start.
        """
        try:
            return self.layout.log.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return self.container_logs()

    def scopes(self) -> list[str]:
        """The sandbox scopes this proxy created, least recently used first."""
        return scope_names(self.layout.state)

    def query(self, sql: str, *params: object) -> list[tuple[Any, ...]]:
        """A read-only query against the proxy's SQLite database (UUIDs are bare hex)."""
        connection = sqlite3.connect(f"file:{self.layout.db}?mode=ro", uri=True, timeout=30)
        try:
            return connection.execute(sql, params).fetchall()
        finally:
            connection.close()

    def mid_turn_committed(self, conversation_id: UUID, command_id: UUID) -> bool:
        """The turn's command reached the split and the stream cursor names its first frames.

        Killing the proxy before this would test delivery ambiguity, not reattach.
        """
        commands = self.query(
            "SELECT status FROM talktoharnesses_command WHERE command_id = ?", command_id.hex
        )
        states = self.query(
            "SELECT state FROM talktoharnesses_conversation WHERE conversation_id = ?",
            conversation_id.hex,
        )
        if not commands or not states:
            return False
        state = json.loads(states[0][0])
        cursor = state.get("split_stream") or {}
        binding = state.get("binding") or {}
        return (
            commands[0][0] == "delivered"
            and cursor.get("binding_id") == binding.get("id")
            and int(cursor.get("frame_id") or 0) >= 2
        )

    def recovery_attempts(self, conversation_id: UUID) -> list[tuple[str, str, str | None]]:
        """(action, reason_code, result) of each recovery attempt, oldest first."""
        return [
            (str(action), str(reason), result)
            for action, reason, result in self.query(
                "SELECT action, reason_code, result FROM talktoharnesses_recovery_attempt "
                "WHERE conversation_id = ? ORDER BY started_at",
                conversation_id.hex,
            )
        ]

    def cleanup(self) -> None:
        """Remove the proxy, then every scope its state directory names, then its network."""
        import docker
        from docker.errors import NotFound

        client = docker.from_env()
        try:
            # The proxy first, so it recreates nothing; the gateways leave the
            # shared network with their scopes, and the network goes last.
            with contextlib.suppress(NotFound):
                client.containers.get(self.name).remove(force=True)
            for name in self.scopes():
                with contextlib.suppress(Exception):
                    ScopeLayout(name, self.layout.state).remove(client, purge=True)
            with contextlib.suppress(NotFound):
                client.networks.get(self.network).remove()
        finally:
            client.close()
