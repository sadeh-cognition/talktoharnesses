"""A proxy run out of process, for gates that crash, restart or containerize it.

The in-process ``live_http`` fixture cannot test what survives a proxy crash:
its service tasks keep running in the test's loop and a graceful stop settles
every turn. :class:`SubprocessProxy` runs the production ``host`` settings as
a child process that can be SIGKILLed; :class:`ContainerProxy` runs the proxy
image as a container. Both drive the credential-free echo split, so the gates
need Docker but no provider login.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from talktoharnesses.client import AsyncTalkToHarnessesClient
from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.remote.scope_layout import SCOPE_NAME, ScopeLayout

REPO_ROOT = Path(__file__).resolve().parents[2]
TOKEN_USERNAME = "live"
_SECRET_NAMES = ("TTH_SECRET_KEY", "TALKTOHARNESSES_JWT_SIGNING_KEY")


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
    def secrets(self) -> Path:
        return self.data / "secrets"

    @property
    def state(self) -> Path:
        return self.data / "sandboxes"

    @property
    def token_file(self) -> Path:
        return self.data / "token" / TOKEN_USERNAME

    @property
    def auth_file(self) -> Path:
        return self.root / "auth" / ".credentials.json"

    def create(self) -> None:
        for directory in (
            self.workspace,
            self.db.parent,
            self.log.parent,
            self.secrets,
            self.state,
            self.token_file.parent,
            self.auth_file.parent,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        # The echo adapter needs no credential, but sandbox creation seeds the
        # kind's auth file.
        self.auth_file.write_text('{"access_token":"test-only"}', encoding="utf-8")
        # Fixed keys keep the issued token valid across restarts.
        for name in _SECRET_NAMES:
            (self.secrets / name).write_text(secrets.token_urlsafe(48), encoding="utf-8")


def echo_environment(layout: ProxyLayout, kind: HarnessKind = HarnessKind.CLAUDE) -> dict[str, str]:
    """Boot ``kind``'s sandboxed split with its echo adapter instead of the SDK."""
    upper = kind.value.upper()
    package = f"tth_{kind.value}"
    return {
        f"TTH_SANDBOX_{upper}_AUTH_FILE": str(layout.auth_file),
        # Forward the factory override into the container instead of a credential.
        f"TTH_SANDBOX_ENV_{upper}": "TTH_SPLIT_ADAPTER_FACTORY",
        "TTH_SPLIT_ADAPTER_FACTORY": f"{package}.testing:echo_adapter_factory",
    }


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ExternalProxy(ABC):
    """A proxy process the test can start, SIGKILL and restart."""

    def __init__(self, layout: ProxyLayout, environment: dict[str, str]) -> None:
        self.layout = layout
        self.environment = environment
        self.port = _free_port()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/v1/"

    @property
    def token(self) -> str:
        return self.layout.token_file.read_text(encoding="utf-8").strip()

    def client(self) -> AsyncTalkToHarnessesClient:
        return AsyncTalkToHarnessesClient(self.base_url, token=self.token, timeout=None)

    @abstractmethod
    async def start(self, *, timeout: float = 180.0) -> None: ...

    @abstractmethod
    async def kill(self) -> None:
        """Stop the proxy the way a crash does: no shutdown, no lease release."""

    async def restart(self, *, timeout: float = 180.0) -> None:
        await self.start(timeout=timeout)

    def logs(self) -> str:
        try:
            return self.layout.log.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ""

    def scopes(self) -> list[str]:
        """The sandbox scopes this proxy created, oldest first."""
        if not self.layout.state.is_dir():
            return []
        found = [
            path
            for path in self.layout.state.iterdir()
            if path.is_dir() and SCOPE_NAME.fullmatch(path.name)
        ]
        return [path.name for path in sorted(found, key=lambda path: path.stat().st_mtime)]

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
        """Remove every scope this proxy's state directory names, then the proxy."""
        import docker

        client = docker.from_env()
        try:
            for name in self.scopes():
                with contextlib.suppress(Exception):
                    ScopeLayout(name, self.layout.state).remove(client, purge=True)
        finally:
            client.close()

    async def _wait_up(self, timeout: float, alive: Any) -> None:
        deadline = time.monotonic() + timeout
        async with AsyncTalkToHarnessesClient(self.base_url, timeout=2.0) as probe:
            while time.monotonic() < deadline:
                if not alive():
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


class SubprocessProxy(ExternalProxy):
    """The ``host`` settings served by uvicorn in a child process."""

    def __init__(self, layout: ProxyLayout, environment: dict[str, str]) -> None:
        super().__init__(layout, environment)
        self._process: subprocess.Popen[bytes] | None = None
        self._output = layout.root / "uvicorn.out"

    def _env(self) -> dict[str, str]:
        empty_env_file = self.layout.root / "empty.env"
        empty_env_file.touch()
        inherited = {
            name: value
            for name, value in os.environ.items()
            if name in {"PATH", "HOME", "LANG", "LC_ALL", "DOCKER_HOST", "TMPDIR", "USER"}
        }
        return {
            **inherited,
            "DJANGO_SETTINGS_MODULE": "host.settings",
            # Never the developer's ~/.config/agentbahn/env.
            "TTH_ENV_FILE": str(empty_env_file),
            "TTH_DEBUG": "0",
            "TTH_SECRETS_DIR": str(self.layout.secrets),
            "TTH_DB_PATH": str(self.layout.db),
            "TTH_LOG_FILE": str(self.layout.log),
            "TTH_SANDBOX_MOUNT_ROOTS": str(self.layout.workspace),
            "TTH_SANDBOX_STATE_DIR": str(self.layout.state),
            # The reaper also collects images on the shared daemon.
            "TTH_SANDBOX_REAPER": "0",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "false",
            "PYTHONUNBUFFERED": "1",
            **self.environment,
        }

    def _manage(self, *args: str) -> None:
        subprocess.run(
            [sys.executable, "host/manage.py", *args],
            cwd=REPO_ROOT,
            env=self._env(),
            check=True,
            capture_output=True,
        )

    def _worker_lease_expires_in(self) -> float:
        """Seconds until the SQLite supervisor lease a killed process left expires."""
        if not self.layout.db.exists():
            return 0.0
        rows = self.query("SELECT expires_at FROM talktoharnesses_worker_lease")
        if not rows:
            return 0.0
        from datetime import UTC, datetime

        expires = datetime.fromisoformat(str(rows[0][0]))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        return max(0.0, (expires - datetime.now(UTC)).total_seconds())

    async def start(self, *, timeout: float = 180.0) -> None:
        assert self._process is None or self._process.poll() is not None, "already running"
        await asyncio.to_thread(self._manage, "migrate", "--noinput")
        if not self.layout.token_file.exists():
            await asyncio.to_thread(
                self._manage,
                "talktoharnesses_issue_token",
                "--username",
                TOKEN_USERNAME,
                "--output-file",
                str(self.layout.token_file),
            )
        # A new process has a new worker id; on SQLite it may only take the
        # single supervisor lease once the dead process's lease expired.
        await asyncio.sleep(self._worker_lease_expires_in() + 1.0)
        with self._output.open("ab") as output:
            self._process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "host.asgi:application",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(self.port),
                ],
                cwd=REPO_ROOT,
                env=self._env(),
                stdout=output,
                stderr=subprocess.STDOUT,
            )
        process = self._process
        await self._wait_up(timeout, lambda: process.poll() is None)

    async def kill(self) -> None:
        if self._process is None or self._process.poll() is not None:
            return
        self._process.send_signal(signal.SIGKILL)
        await asyncio.to_thread(self._process.wait)

    def logs(self) -> str:
        output = (
            self._output.read_text(encoding="utf-8", errors="replace")
            if self._output.exists()
            else ""
        )
        return super().logs() + output

    def cleanup(self) -> None:
        if self._process is not None and self._process.poll() is None:
            self._process.kill()
            self._process.wait()
        super().cleanup()


class ContainerProxy(ExternalProxy):
    """The proxy image (deploy/proxy.Dockerfile) driving the host daemon."""

    def __init__(self, layout: ProxyLayout, environment: dict[str, str], *, image: str) -> None:
        super().__init__(layout, environment)
        self.image = image
        suffix = secrets.token_hex(4)
        self.name = f"tth-live-proxy-{suffix}"
        self.network = f"tth-live-{suffix}"
        self._container: Any | None = None

    async def start(self, *, timeout: float = 180.0) -> None:
        await asyncio.to_thread(self._start_container)
        await self._wait_up(timeout, self._running)

    def _start_container(self) -> None:
        import docker

        client = docker.from_env()
        try:
            if self._container is not None:
                # A restart keeps the container: same hostname, same PID 1.
                self._container.start()
                return
            client.networks.create(self.network, driver="bridge")
            workspace = str(self.layout.workspace)
            auth_dir = str(self.layout.auth_file.parent)
            self._container = client.containers.run(
                self.image,
                name=self.name,
                detach=True,
                network=self.network,
                ports={"8010/tcp": ("127.0.0.1", self.port)},
                volumes={
                    "/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"},
                    workspace: {"bind": workspace, "mode": "rw"},
                    auth_dir: {"bind": auth_dir, "mode": "rw"},
                    str(self.layout.data): {"bind": "/var/lib/tth", "mode": "rw"},
                },
                environment={
                    "HOST_UID": str(os.getuid()),
                    "HOST_GID": str(os.getgid()),
                    "TTH_SANDBOX_MOUNT_ROOTS": workspace,
                    "TTH_GATEWAY_NETWORK": self.network,
                    "TTH_TOKEN_USERNAME": TOKEN_USERNAME,
                    "TTH_TOKEN_OUTPUT_FILE": f"/var/lib/tth/token/{TOKEN_USERNAME}",
                    "TTH_SANDBOX_REAPER": "0",
                    **self.environment,
                },
            )
        finally:
            client.close()

    def _running(self) -> bool:
        if self._container is None:
            return False
        with contextlib.suppress(Exception):
            self._container.reload()
            return self._container.status in {"created", "running"}
        return False

    async def kill(self) -> None:
        if self._container is not None and self._running():
            await asyncio.to_thread(self._container.kill)

    async def stop(self) -> None:
        """A graceful stop: the lifespan shutdown runs."""
        if self._container is not None:
            await asyncio.to_thread(self._container.stop, timeout=30)

    def container_logs(self) -> str:
        if self._container is None:
            return ""
        raw = self._container.logs()
        return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)

    def logs(self) -> str:
        return super().logs() + self.container_logs()

    def cleanup(self) -> None:
        import docker
        from docker.errors import NotFound

        client = docker.from_env()
        try:
            # The proxy first, so it recreates nothing; the gateways leave the
            # shared network with their scopes, and the network goes last.
            with contextlib.suppress(NotFound):
                client.containers.get(self.name).remove(force=True)
            super().cleanup()
            with contextlib.suppress(NotFound):
                client.networks.get(self.network).remove()
        finally:
            client.close()
