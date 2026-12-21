"""Login containers: a kind's own CLI login on a pseudo-terminal (ADR 0010).

A login container is made from the kind's split image, so the CLI is the
version the agent runs, and it runs the image's ``login`` module, which names
the CLI's command and reads its output. It has no project or workspace mount,
no split service and no agent, and it reaches the provider directly: the
policy gateway would replace the very secrets the CLI has to receive. It lives
as long as its sign-in, and a ``timeout`` inside it ends it even when the proxy
that made it is gone.

Everything here blocks; :mod:`talktoharnesses.remote.login_flows` runs it in
threads.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import logging
import tarfile
from collections.abc import Callable, Iterable, Mapping
from typing import Any, cast

from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError

from talktoharnesses.remote import docker_ops
from talktoharnesses.remote.managed_logins import MAX_LOGIN_BYTES
from talktoharnesses.remote.sandbox import SandboxConfig
from talktoharnesses.remote.sandbox_auth import AUTH_FILE_DEFAULTS

__all__ = ["DockerLoginContainers", "LoginContainer"]

logger = logging.getLogger(__name__)

# Every login container carries it, naming the proxy state it belongs to, so a
# proxy that restarts removes only what it left behind.
LOGIN_OWNER_LABEL = "io.talktoharnesses.login-owner"
LOGIN_KIND_LABEL = "io.talktoharnesses.login-kind"

_PYTHON = "/opt/tth/venv/bin/python"
_READ_BYTES = 65536
# A sign-in is a few short-lived CLI processes, not an agent.
_PIDS_LIMIT = 512
_MEMORY_LIMIT = 1024**3
# Stays well inside the HTTP client's default 30s timeout on DELETE /credentials/{kind}.
_LOGOUT_SECONDS = 15
_LOGOUT_WAIT_BUFFER_SECONDS = 5
_EXIT_WAIT_SECONDS = 5
# The exit status of a split's login module when its CLI has no logout command.
_NO_LOGOUT_STATUS = 3


def login_module(kind: HarnessKind) -> str:
    """The module of ``kind``'s split package that runs its CLI's login."""
    return f"tth_{kind.value}.login"


def _login_path(kind: HarnessKind) -> str:
    spec = AUTH_FILE_DEFAULTS[kind]
    return f"{spec.target_directory}/{spec.target_filename}"


def _single_file(chunks: Iterable[bytes], limit: int) -> bytes | None:
    """The one regular file in a tar stream, when it is at most ``limit`` bytes."""
    data = bytearray()
    for chunk in chunks:
        data += chunk
        # A tar adds a 512-byte header and pads to 10240-byte records.
        if len(data) > limit + 20480:
            return None
    try:
        with tarfile.open(fileobj=io.BytesIO(bytes(data))) as archive:
            members = archive.getmembers()
            if len(members) != 1 or not members[0].isfile() or members[0].size > limit:
                return None
            stream = archive.extractfile(members[0])
            return stream.read() if stream is not None else None
    except tarfile.TarError:
        return None


class LoginContainer:
    """One running login container and the stream attached to its terminal."""

    def __init__(self, container: Any, stream: Any, kind: HarnessKind) -> None:
        self.kind = kind
        self._container = container
        self._stream = stream

    def read(self) -> bytes:
        """The next bytes the CLI wrote; empty once the terminal is closed."""
        from docker.utils.socket import read as read_socket

        while True:
            try:
                data = read_socket(self._stream, _READ_BYTES)
            except (OSError, ValueError):
                return b""
            if data is not None:
                return cast(bytes, data)

    def write(self, data: bytes) -> None:
        """Type ``data`` into the CLI's terminal."""
        raw = getattr(self._stream, "_sock", self._stream)
        raw.sendall(data)

    def resize(self, columns: int, rows: int) -> None:
        self._container.resize(height=rows, width=columns)

    def read_prompt(self, text: str) -> Mapping[str, object] | None:
        """What the image's login module makes of the CLI's output so far
        (plain ``text``): its reading as decoded JSON, or ``None`` when it
        gave none, as it does once the container has stopped."""
        from docker.errors import DockerException

        encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
        try:
            status, output = self._container.exec_run(
                [_PYTHON, "-m", login_module(self.kind), "parse", encoded], stderr=False
            )
        except (DockerException, OSError):
            return None
        if status != 0:
            return None
        try:
            reading = json.loads(output)
        except ValueError:
            return None
        return cast("dict[str, object]", reading) if isinstance(reading, dict) else None

    def login_file(self) -> bytes | None:
        """The kind's native login file as the CLI has written it, if it has."""
        from docker.errors import DockerException

        try:
            chunks, _ = self._container.get_archive(_login_path(self.kind))
            return _single_file(chunks, MAX_LOGIN_BYTES)
        except (DockerException, OSError):
            return None

    def exit_status(self) -> int | None:
        """How the CLI ended, or ``None`` while it runs or when Docker cannot say."""
        from docker.errors import DockerException

        try:
            self._container.reload()
            state: dict[str, Any] = self._container.attrs.get("State") or {}
            if not state.get("Running"):
                return state.get("ExitCode")
            # The terminal has already closed; give containerd a moment to finish
            # reaping PID 1 so a fast exit is not reported as unknown.
            result = self._container.wait(timeout=_EXIT_WAIT_SECONDS)
            return result.get("StatusCode")
        except (DockerException, OSError):
            return None

    def close(self) -> None:
        """Remove the container and everything the CLI wrote in it."""
        _remove(self._container)
        with contextlib.suppress(OSError):
            self._stream.close()


def _remove(container: Any) -> None:
    from docker.errors import DockerException, NotFound

    try:
        container.remove(force=True)
    except NotFound:
        pass
    except (DockerException, OSError) as exc:
        logger.warning("could not remove login container %s: %s", container.name, exc)


class DockerLoginContainers:
    """Makes login containers for one proxy; ``owner`` tells its containers
    from those of other proxies on the same Docker daemon."""

    def __init__(
        self,
        config: SandboxConfig,
        *,
        client_factory: Callable[[HarnessKind | None], Any] | None = None,
        lifetime: float = 1200.0,
    ) -> None:
        self.config = config
        self.lifetime = lifetime
        self._client = client_factory or docker_ops.docker_client
        identity = f"{config.login_dir or ''}\n{config.scope_namespace or ''}"
        self.owner = hashlib.sha256(identity.encode()).hexdigest()[:16]

    def open(self, kind: HarnessKind, *, columns: int, rows: int) -> LoginContainer:
        """Start ``kind``'s login on a terminal of ``columns`` by ``rows``.

        Builds the kind's image when it is missing, as a sandbox preparation
        does. Raises ``sandbox_unavailable`` when Docker, the image or the
        container fails.
        """
        from docker.errors import DockerException

        if kind not in AUTH_FILE_DEFAULTS:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                f"{kind.value} does not support native CLI sign-ins",
                details={"kind": kind.value},
            )
        client = self._client(kind)
        image = self._image(client, kind)
        command = [
            # In the foreground, or the CLI is stopped when it reads the terminal.
            "timeout",
            "--foreground",
            "--signal=KILL",
            str(int(self.lifetime)),
            _PYTHON,
            "-m",
            login_module(kind),
        ]
        try:
            container = self._create(client, kind, image, command, tty=True)
            stream: Any = None
            try:
                stream = container.attach_socket(
                    params={"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1}
                )
                container.start()
                # A fast-exiting CLI (such as an outdated image without the
                # login module) may have stopped already; keep its output and
                # exit status instead of failing open().
                with contextlib.suppress(DockerException, OSError):
                    container.resize(height=rows, width=columns)
            except BaseException:
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
                _remove(container)
                raise
        except (DockerException, OSError) as exc:
            raise docker_ops.docker_failure(exc, name=f"login of {kind.value}", kind=kind) from exc
        return LoginContainer(container, stream, kind)

    def logout(self, kind: HarnessKind, login: bytes) -> bool:
        """Run the CLI's logout command on a copy of ``login``; whether it had
        one and it succeeded. The copy goes in through the container's input,
        so it is never part of the container's configuration. Skips without
        building when ``kind``'s split image is not present locally."""
        from docker.errors import DockerException

        if kind not in AUTH_FILE_DEFAULTS:
            return False
        client = self._client(kind)
        image = self._existing_image(client, kind)
        if image is None:
            return False
        spec = AUTH_FILE_DEFAULTS[kind]
        script = (
            "import os, pathlib, sys\n"
            f"target = pathlib.Path({spec.target_directory!r})\n"
            "target.mkdir(parents=True, exist_ok=True)\n"
            f"descriptor = os.open(target / {spec.target_filename!r}, "
            "os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
            "with os.fdopen(descriptor, 'wb') as stream:\n"
            f"    stream.write(sys.stdin.buffer.read({len(login)}))\n"
            "with open(os.devnull, 'rb') as null:\n"
            "    os.dup2(null.fileno(), 0)\n"
            f"os.execv(sys.executable, [sys.executable, '-m', {login_module(kind)!r}, 'logout'])\n"
        )
        command = ["timeout", "--signal=KILL", str(_LOGOUT_SECONDS), _PYTHON, "-c", script]
        try:
            container = self._create(client, kind, image, command, tty=False)
            stream: Any = None
            try:
                stream = container.attach_socket(params={"stdin": 1, "stream": 1})
                container.start()
                getattr(stream, "_sock", stream).sendall(login)
                status = container.wait(timeout=_LOGOUT_SECONDS + _LOGOUT_WAIT_BUFFER_SECONDS)[
                    "StatusCode"
                ]
            finally:
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
                _remove(container)
        except (DockerException, OSError) as exc:
            raise docker_ops.docker_failure(exc, name=f"logout of {kind.value}", kind=kind) from exc
        if status not in (0, _NO_LOGOUT_STATUS):
            logger.warning("the %s logout command ended with status %s", kind.value, status)
        return status == 0

    def remove_leftovers(self) -> int:
        """Remove this proxy's login containers; none is in use when it starts."""
        client = self._client(None)
        leftovers = client.containers.list(
            all=True, filters={"label": f"{LOGIN_OWNER_LABEL}={self.owner}"}
        )
        for container in leftovers:
            _remove(container)
        return len(leftovers)

    def _existing_image(self, client: Any, kind: HarnessKind) -> str | None:
        """Blocking; the kind's local split image when present, else ``None``."""
        from docker.errors import DockerException, ImageNotFound

        image = docker_ops.base_image(kind, self.config.image_tag)
        try:
            client.images.get(image)
        except ImageNotFound:
            return None
        except (DockerException, OSError) as exc:
            raise docker_ops.docker_failure(exc, name=f"logout of {kind.value}", kind=kind) from exc
        return image

    def _image(self, client: Any, kind: HarnessKind) -> str:
        """Blocking; the kind's split image, built first when it is missing."""
        return docker_ops.ensure_base_image(
            client,
            kind,
            image_tag=self.config.image_tag,
            build_timeout=self.config.build_timeout,
        )

    def _create(
        self, client: Any, kind: HarnessKind, image: str, command: list[str], *, tty: bool
    ) -> Any:
        return client.containers.create(
            image,
            command=command,
            tty=tty,
            stdin_open=True,
            environment={"HOME": docker_ops.SANDBOX_HOME, "TERM": "xterm-256color"},
            working_dir=docker_ops.SANDBOX_HOME,
            labels={LOGIN_OWNER_LABEL: self.owner, LOGIN_KIND_LABEL: kind.value},
            init=True,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            pids_limit=_PIDS_LIMIT,
            mem_limit=_MEMORY_LIMIT,
        )
