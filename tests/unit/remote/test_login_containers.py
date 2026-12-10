"""Login containers against a stand-in for the Docker daemon."""

from __future__ import annotations

import base64
import io
import socket
import tarfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from docker.errors import APIError, ImageNotFound, NotFound
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError

from talktoharnesses.remote import docker_ops
from talktoharnesses.remote.login_containers import (
    LOGIN_KIND_LABEL,
    LOGIN_OWNER_LABEL,
    DockerLoginContainers,
)
from talktoharnesses.remote.managed_logins import MAX_LOGIN_BYTES
from talktoharnesses.remote.sandbox import SandboxConfig


def _tar(*members: tuple[tarfile.TarInfo, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for info, content in members:
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _file(name: str, content: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(content)
    return info, content


class FakeContainer:
    name = "login-1"

    def __init__(self, create: dict[str, Any]) -> None:
        self.create = create
        self.events: list[str] = []
        self.sizes: list[tuple[int, int]] = []
        self.execs: list[list[str]] = []
        self.exec_result: tuple[int, bytes] | Exception = (0, b"null")
        self.archives: dict[str, bytes] = {}
        self.attrs: dict[str, Any] = {"State": {"Running": True, "ExitCode": 0}}
        self.exit = 0
        self.fail: dict[str, Exception] = {}
        # The far end is the container's terminal.
        self.stream, self.far = socket.socketpair()

    def _step(self, name: str) -> None:
        self.events.append(name)
        if name in self.fail:
            raise self.fail[name]

    def attach_socket(self, params: dict[str, int]) -> socket.socket:
        self._step("attach")
        self.attached = params
        return self.stream

    def start(self) -> None:
        self._step("start")

    def resize(self, height: int, width: int) -> None:
        if "resize" in self.fail:
            raise self.fail["resize"]
        self.sizes.append((width, height))

    def exec_run(self, command: list[str], stderr: bool) -> tuple[int, bytes]:
        assert stderr is False
        self.execs.append(command)
        if isinstance(self.exec_result, Exception):
            raise self.exec_result
        return self.exec_result

    def get_archive(self, path: str) -> tuple[Iterator[bytes], dict[str, Any]]:
        if "get_archive" in self.fail:
            raise self.fail["get_archive"]
        if path not in self.archives:
            raise NotFound("no such file")
        data = self.archives[path]
        if "archive_stream" in self.fail:
            exc = self.fail["archive_stream"]

            def broken() -> Iterator[bytes]:
                yield data[:16]
                raise exc

            return broken(), {}
        return iter([data[:700], data[700:]]), {}

    def reload(self) -> None:
        self._step("reload")

    def wait(self, timeout: float) -> dict[str, int]:
        self._step("wait")
        return {"StatusCode": self.exit}

    def remove(self, force: bool) -> None:
        assert force
        self._step("remove")


class FakeClient:
    def __init__(self) -> None:
        self.present = True
        self.image_failure: Exception | None = None
        self.created: list[FakeContainer] = []
        self.prepare: Any = None
        self.listed: list[dict[str, Any]] = []
        self.images = self
        self.containers = self

    def get(self, image: str) -> object:
        if self.image_failure is not None:
            raise self.image_failure
        if not self.present:
            raise ImageNotFound(image)
        return object()

    def create(self, image: str, **options: Any) -> FakeContainer:
        container = FakeContainer({"image": image, **options})
        if self.prepare is not None:
            self.prepare(container)
        self.created.append(container)
        return container

    def list(self, all: bool, filters: dict[str, str]) -> Sequence[FakeContainer]:  # noqa: A002
        self.listed.append({"all": all, **filters})
        return self.created


@pytest.fixture
def client() -> FakeClient:
    return FakeClient()


def _containers(client: FakeClient, **config: Any) -> DockerLoginContainers:
    return DockerLoginContainers(
        SandboxConfig(login_dir="/var/lib/tth/logins", **config),
        client_factory=lambda kind: client,
        lifetime=1200,
    )


def test_a_login_container_runs_the_images_login_module_on_a_terminal(client: FakeClient) -> None:
    containers = _containers(client, image_tag="v7")

    terminal = containers.open(HarnessKind.PRIME_AGENT, columns=100, rows=30)

    container = client.created[0]
    assert container.create == {
        "image": "tth-prime-agent:v7",
        "command": [
            "timeout",
            "--foreground",
            "--signal=KILL",
            "1200",
            "/opt/tth/venv/bin/python",
            "-m",
            "tth_prime_agent.login",
        ],
        "tty": True,
        "stdin_open": True,
        "environment": {"HOME": "/home/agent", "TERM": "xterm-256color"},
        "working_dir": "/home/agent",
        "labels": {LOGIN_OWNER_LABEL: containers.owner, LOGIN_KIND_LABEL: "prime_agent"},
        "init": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "pids_limit": 512,
        "mem_limit": 1024**3,
    }
    # Attached before it starts, so nothing the CLI prints is missed.
    assert container.events == ["attach", "start"]
    assert container.attached == {"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1}
    assert container.sizes == [(100, 30)]

    container.far.sendall(b"Sign in at https://example.test\r\n")
    assert terminal.read() == b"Sign in at https://example.test\r\n"
    terminal.write(b"code\r")
    assert container.far.recv(100) == b"code\r"
    terminal.resize(80, 24)
    assert container.sizes[-1] == (80, 24)
    container.far.close()
    assert terminal.read() == b""

    terminal.close()
    assert container.events[-1] == "remove"
    # Closing again, as a cancelled and then ended flow does, is harmless.
    container.fail["remove"] = NotFound("gone")
    terminal.close()
    container.fail["remove"] = APIError("daemon busy")
    terminal.close()
    container.fail["remove"] = ConnectionError("socket reset")
    terminal.close()


def test_a_container_that_cannot_start_is_removed(client: FakeClient) -> None:
    def break_start(container: FakeContainer) -> None:
        container.fail["start"] = APIError("port is already allocated")

    client.prepare = break_start

    with pytest.raises(DomainError) as failed:
        _containers(client).open(HarnessKind.CODEX, columns=120, rows=40)

    assert failed.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert client.created[0].events == ["attach", "start", "remove"]


def test_a_fast_exiting_container_survives_initial_resize_failure(client: FakeClient) -> None:
    def break_resize(container: FakeContainer) -> None:
        container.fail["resize"] = APIError("cannot resize a stopped container")

    client.prepare = break_resize

    terminal = _containers(client).open(HarnessKind.CODEX, columns=120, rows=40)

    container = client.created[0]
    assert container.events == ["attach", "start"]
    assert container.stream.fileno() != -1
    container.far.sendall(b"No module named tth_codex.login\r\n")
    assert terminal.read() == b"No module named tth_codex.login\r\n"
    terminal.close()


def test_a_missing_image_is_built_first(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[tuple[HarnessKind, str, Path, float]] = []

    def build(kind: HarnessKind, image: str, *, root: Path, timeout: float) -> None:
        built.append((kind, image, root, timeout))

    def build_root(kind: HarnessKind) -> Path:
        return Path("/repo")

    monkeypatch.setattr(docker_ops, "build_image", build)
    monkeypatch.setattr(docker_ops, "resolve_build_root", build_root)
    client.present = False

    _containers(client, build_timeout=77.0).open(HarnessKind.CODEX, columns=120, rows=40)

    assert built == [(HarnessKind.CODEX, "tth-codex:latest", Path("/repo"), 77.0)]

    client.image_failure = APIError("daemon gone")
    with pytest.raises(DomainError) as failed:
        _containers(client).open(HarnessKind.CODEX, columns=120, rows=40)
    assert failed.value.details["reason"] == "docker_unavailable"


def test_the_image_reads_the_clis_output(client: FakeClient) -> None:
    terminal = _containers(client).open(HarnessKind.CODEX, columns=120, rows=40)
    container = client.created[0]
    container.exec_result = (0, b'{"interaction": null, "input": null, "terminal": true}')

    reading = terminal.read_prompt("Enter the code …\n")

    assert reading == {"interaction": None, "input": None, "terminal": True}
    command = container.execs[0]
    assert command[:4] == ["/opt/tth/venv/bin/python", "-m", "tth_codex.login", "parse"]
    assert base64.b64decode(command[4]).decode() == "Enter the code …\n"

    for result in (
        (2, b"usage"),
        (0, b"not json"),
        (0, b"[1]"),
        APIError("container stopped"),
        TimeoutError("daemon timed out"),
    ):
        container.exec_result = result
        assert terminal.read_prompt("text") is None


def test_the_login_file_is_copied_out_only_when_it_is_one_small_file(client: FakeClient) -> None:
    terminal = _containers(client).open(HarnessKind.CLAUDE, columns=120, rows=40)
    container = client.created[0]
    path = "/home/agent/.claude/.credentials.json"
    assert terminal.login_file() is None

    container.archives[path] = _tar(_file(".credentials.json", b'{"claudeAiOauth": {}}'))
    assert terminal.login_file() == b'{"claudeAiOauth": {}}'

    link = tarfile.TarInfo(".credentials.json")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    oversized = _file(".credentials.json", b"x" * (MAX_LOGIN_BYTES + 1))
    for archive in (
        _tar((link, b"")),
        _tar(_file("a", b"1"), _file("b", b"2")),
        _tar(oversized),
        b"not a tar archive",
    ):
        container.archives[path] = archive
        assert terminal.login_file() is None

    container.archives[path] = _tar(_file(".credentials.json", b'{"claudeAiOauth": {}}'))
    container.fail["get_archive"] = TimeoutError("daemon timed out")
    assert terminal.login_file() is None
    container.fail.pop("get_archive")
    container.fail["archive_stream"] = ConnectionError("stream reset")
    assert terminal.login_file() is None


def test_the_exit_status_is_known_once_the_cli_has_ended(client: FakeClient) -> None:
    terminal = _containers(client).open(HarnessKind.CODEX, columns=120, rows=40)
    container = client.created[0]
    # Still marked Running right after PTY EOF: wait() catches containerd's exit code.
    container.exit = 1
    assert terminal.exit_status() == 1
    assert container.events[-2:] == ["reload", "wait"]

    # If the container genuinely has not exited within the wait timeout, report None.
    container.fail["wait"] = TimeoutError("still running")
    assert terminal.exit_status() is None

    # Already marked stopped: reload() returns ExitCode directly without wait().
    container.attrs = {"State": {"Running": False, "ExitCode": 137}}
    assert terminal.exit_status() == 137

    container.fail["reload"] = NotFound("gone")
    assert terminal.exit_status() is None


def test_logout_runs_on_a_copy_of_the_login_sent_through_stdin(client: FakeClient) -> None:
    containers = _containers(client)
    login = b'{"tokens": {"access_token": "secret"}}'

    assert containers.logout(HarnessKind.CODEX, login) is True

    container = client.created[0]
    assert container.far.recv(1000) == login
    assert container.stream.fileno() == -1
    assert container.events == ["attach", "start", "wait", "remove"]
    assert (container.create["tty"], container.attached) == (False, {"stdin": 1, "stream": 1})
    command = container.create["command"]
    assert command[:5] == ["timeout", "--signal=KILL", "15", "/opt/tth/venv/bin/python", "-c"]
    script = command[5]
    assert "'/home/agent/.codex'" in script and "'auth.json'" in script
    assert f"sys.stdin.buffer.read({len(login)})" in script
    assert "os.fdopen(descriptor, 'wb')" in script
    assert "os.dup2(null.fileno(), 0)" in script
    assert "'tth_codex.login', 'logout'" in script
    # The login is in no part of the container's configuration.
    assert "secret" not in repr(container.create)

    # A CLI without a logout command, and one whose logout failed.
    for status in (3, 1):

        def ends(container: FakeContainer, status: int = status) -> None:
            container.exit = status

        client.prepare = ends
        assert containers.logout(HarnessKind.CODEX, login) is False
        assert client.created[-1].events[-1] == "remove"

    def break_start(container: FakeContainer) -> None:
        container.fail["start"] = APIError("no")

    client.prepare = break_start
    with pytest.raises(DomainError):
        containers.logout(HarnessKind.CODEX, login)
    assert client.created[-1].events[-1] == "remove"

    def timeout_wait(container: FakeContainer) -> None:
        container.fail["wait"] = TimeoutError("daemon timed out")

    client.prepare = timeout_wait
    with pytest.raises(DomainError):
        containers.logout(HarnessKind.CODEX, login)
    assert client.created[-1].events[-1] == "remove"


def test_logout_skips_without_building_when_image_is_missing(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_build(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("logout must not build a missing split image")

    monkeypatch.setattr(docker_ops, "build_image", fail_build)
    client.present = False

    assert _containers(client).logout(HarnessKind.CODEX, b"{}") is False
    assert client.created == []


def test_a_proxy_removes_only_its_own_leftover_containers(client: FakeClient) -> None:
    containers = _containers(client)
    containers.open(HarnessKind.CODEX, columns=120, rows=40)
    containers.open(HarnessKind.GROK, columns=120, rows=40)

    assert containers.remove_leftovers() == 2

    assert client.listed == [{"all": True, "label": f"{LOGIN_OWNER_LABEL}={containers.owner}"}]
    assert all(container.events[-1] == "remove" for container in client.created)
    # Another proxy on the same daemon, with its own state, has another owner.
    assert _containers(client, scope_namespace="other").owner != containers.owner
