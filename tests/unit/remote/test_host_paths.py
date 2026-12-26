"""Translating the proxy's paths into the bind sources the Docker daemon resolves."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from docker.errors import APIError, NotFound
from tth_types.errors import DomainError
from tth_types.public_messages import public_message

from talktoharnesses.remote import host_paths
from talktoharnesses.remote.host_paths import (
    IDENTITY,
    HostPathMap,
    HostPaths,
    HostPathsUnavailable,
    UnbindablePath,
)
from talktoharnesses.remote.sandbox import SandboxConfig, SandboxManager

# The real check; the remote conftest replaces the module's in every test.
in_container = host_paths.in_container

WSL = "/run/desktop/mnt/host/wsl/docker-desktop-bind-mounts/Ubuntu"
CONTAINER_ID = "f" * 64


def test_longest_prefix_wins_and_matches_whole_components() -> None:
    paths = HostPathMap.parse(
        '{"/home/me/dev": "/vm/dev", "/home/me/dev/proj": "/vm/proj", "/home/me": "/vm/home"}'
    )

    assert paths.translate("/home/me/dev/proj/sub/file") == "/vm/proj/sub/file"
    assert paths.translate("/home/me/dev/proj") == "/vm/proj"
    assert paths.translate("/home/me/dev/project") == "/vm/dev/project"
    assert paths.translate(Path("/home/me/.claude")) == "/vm/home/.claude"
    assert paths.translate("/home/mex/dev") == "/home/mex/dev"
    assert paths.translate("/var/lib/tth") == "/var/lib/tth"


def test_paths_with_colons_and_spaces_survive() -> None:
    paths = HostPathMap.parse('{"/srv/a:b c": "C:/Users/me/a b"}')
    assert paths.translate("/srv/a:b c/x:y") == "C:/Users/me/a b/x:y"


def test_empty_map_is_the_identity() -> None:
    assert HostPathMap.parse("{}") == IDENTITY
    assert IDENTITY.translate("/home/me/dev") == "/home/me/dev"


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ("/home/me=/vm", "not valid JSON"),
        ('["/home/me", "/vm"]', "JSON object"),
        ('{"/home/me": 1}', "JSON object"),
        ('{"home/me": "/vm"}', "keys must be absolute"),
        ('{"/home/me": " "}', "values must be paths"),
    ],
)
def test_invalid_maps_are_rejected(raw: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        HostPathMap.parse(raw)


def test_config_reads_the_map_and_the_gateway_settings() -> None:
    config = SandboxConfig.from_env(
        {
            "HOME": "/home/me",
            "TTH_HOST_PATH_MAP": '{"/home/me/dev": "/vm/dev"}',
            "TTH_GATEWAY_NETWORK": " tth-net ",
            "TTH_GATEWAY_LOG_DENIED_PATHS": "1",
        }
    )

    assert config.host_path_map == {"/home/me/dev": "/vm/dev"}
    assert config.gateway_network == "tth-net"
    assert config.log_denied_paths is True
    assert config.host_paths().translate("/home/me/dev/x") == "/vm/dev/x"
    unset = SandboxConfig.from_env({"HOME": "/home/me", "TTH_HOST_PATH_MAP": " "})
    assert unset.host_path_map is None and unset.gateway_network is None
    assert unset.log_denied_paths is False
    assert SandboxConfig.from_env({"TTH_HOST_PATH_MAP": "{}"}).host_path_map == {}
    with pytest.raises(ValueError, match="TTH_HOST_PATH_MAP"):
        SandboxConfig.from_env({"TTH_HOST_PATH_MAP": "nope"})


def _mounts() -> list[dict[str, Any]]:
    return [
        {"Type": "bind", "Source": f"{WSL}/abc", "Destination": "/home/me/dev/proj"},
        {"Type": "bind", "Source": f"{WSL}/def", "Destination": "/home/me/.claude"},
        {"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock"},
        {
            "Type": "volume",
            "Name": "tth-data",
            "Source": "/var/lib/docker/volumes/tth-data/_data",
            "Destination": "/var/lib/tth",
        },
        {"Type": "tmpfs", "Source": "", "Destination": "/tmp"},
    ]


def test_container_mounts_become_the_map() -> None:
    paths = HostPathMap.from_mounts(_mounts())

    assert paths.translate("/home/me/dev/proj/.git") == f"{WSL}/abc/.git"
    assert paths.translate("/home/me/.claude") == f"{WSL}/def"


@pytest.mark.parametrize("path", ["/tmp/x", "/home/me/dev/other", "/var/lib"])
def test_detected_map_refuses_paths_under_no_bind_mount(path: str) -> None:
    """They are in the container's own file system (or a tmpfs), not on the host."""
    with pytest.raises(UnbindablePath, match="under no bind mount") as excinfo:
        HostPathMap.from_mounts(_mounts()).translate(path)

    assert excinfo.value.reason == "path_not_bind_mounted"
    # An explicit map passes them unchanged.
    assert HostPathMap.parse('{"/home/me/dev/proj": "/vm"}').translate(path) == path


def test_docker_desktop_for_macos_sources_become_host_paths() -> None:
    paths = HostPathMap.from_mounts(
        [
            {"Type": "bind", "Source": "/host_mnt/Users/me/dev", "Destination": "/Users/me/dev"},
            {"Type": "bind", "Source": "/host_mnt/Users/me/state", "Destination": "/var/lib/tth"},
            {"Type": "bind", "Source": "/host_mntx/a", "Destination": "/a"},
        ]
    )

    assert paths.translate("/Users/me/dev/proj") == "/Users/me/dev/proj"
    assert paths.translate("/var/lib/tth/sandboxes") == "/Users/me/state/sandboxes"
    assert paths.translate("/a/b") == "/host_mntx/a/b"


def test_paths_on_named_volumes_cannot_be_bound() -> None:
    """Docker Desktop resolves a volume's Source on the host and creates it there, empty."""
    mounts = [
        *_mounts(),
        {"Type": "bind", "Source": "/srv/state", "Destination": "/var/lib/tth/sandboxes"},
    ]
    paths = HostPathMap.from_mounts(mounts)

    with pytest.raises(UnbindablePath, match="named volume mounted at /var/lib/tth") as excinfo:
        paths.translate("/var/lib/tth/db/db.sqlite3")
    assert excinfo.value.reason == "path_on_volume"
    # A host directory mounted inside the volume is bindable.
    assert paths.translate("/var/lib/tth/sandboxes/tth-scope-x") == "/srv/state/tth-scope-x"


def test_sandbox_reports_a_state_directory_on_a_named_volume() -> None:
    manager = SandboxManager(
        SandboxConfig(),
        host_paths=HostPaths(
            HostPathMap.from_mounts(_mounts()), Mock(), containerized=lambda: True
        ),
    )

    with pytest.raises(DomainError) as excinfo:
        manager._daemon_path("/var/lib/tth/sandboxes/tth-scope-x")

    assert excinfo.value.details == {
        "reason": "path_on_volume",
        "path": "/var/lib/tth/sandboxes/tth-scope-x",
    }
    assert "mount a host directory there" in public_message(
        excinfo.value.code, details=excinfo.value.details
    )
    with pytest.raises(DomainError) as excinfo:
        manager._daemon_path("/srv/elsewhere")
    assert excinfo.value.details == {"reason": "path_not_bind_mounted", "path": "/srv/elsewhere"}
    assert "under no bind mount" in public_message(
        excinfo.value.code, details=excinfo.value.details
    )


def _proc(tmp_path: Path, *, mountinfo: str = "", cgroup: str = "") -> Path:
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "mountinfo").write_text(mountinfo)
    (proc / "self" / "cgroup").write_text(cgroup)
    return proc


def test_own_container_ids_come_from_mountinfo_cgroup_and_hostname(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOSTNAME", "abc123")
    other = "e" * 64
    proc = _proc(
        tmp_path,
        mountinfo=(
            f"1 2 8:1 /var/lib/docker/containers/{CONTAINER_ID}/hostname /etc/hostname rw\n"
            f"3 2 8:1 /var/lib/docker/containers/{CONTAINER_ID}/hosts /etc/hosts rw\n"
        ),
        cgroup=f"12:pids:/docker/{other}\n",
    )

    candidates = host_paths.own_container_ids(proc)

    # Full ids first: a hostname is not unique.
    assert candidates[:2] == [CONTAINER_ID, other]
    assert "abc123" in candidates
    assert candidates.count(CONTAINER_ID) == 1
    assert host_paths.own_container_ids(tmp_path / "no-proc")[0] == "abc123"


def _client(**containers: Any) -> Any:
    client: Any = Mock()

    def get(name: str) -> Any:
        if name not in containers:
            raise NotFound(name)
        return containers[name]

    client.containers.get.side_effect = get
    return client


def _container(hostname: str, container_id: str = CONTAINER_ID) -> Any:
    container: Any = Mock()
    container.id = container_id
    container.attrs = {"Config": {"Hostname": hostname}, "Mounts": _mounts()}
    return container


def test_detect_inspects_the_own_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTNAME", "renamed")
    proc = _proc(tmp_path, mountinfo=f"1 2 8:1 /docker/containers/{CONTAINER_ID}/hosts /etc/hosts")
    # A container that merely shares the hostname's name is not this one.
    client = _client(renamed=_container("someone-else"), **{CONTAINER_ID: _container("x")})
    monkeypatch.setattr(socket, "gethostname", lambda: "x")

    detected = host_paths.detect(client, proc=proc)

    assert detected is not None
    assert detected.translate("/home/me/dev/proj") == f"{WSL}/abc"
    assert host_paths.detect(_client(), proc=proc) is None


def test_detect_never_takes_a_container_named_like_the_hostname(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two Compose projects may both set ``hostname: tth``; a name is not an id."""
    monkeypatch.setenv("HOSTNAME", "tth")
    monkeypatch.setattr(socket, "gethostname", lambda: "tth")
    other = _container("tth", container_id="e" * 64)
    proc = _proc(tmp_path)

    assert host_paths.detect(_client(tth=other), proc=proc) is None
    # Docker's default hostname, the short id, still finds the container.
    monkeypatch.setenv("HOSTNAME", "eeeeeeeeeeee")
    monkeypatch.setattr(socket, "gethostname", lambda: "eeeeeeeeeeee")
    own = _container("eeeeeeeeeeee", container_id="e" * 64)
    assert host_paths.detect(_client(eeeeeeeeeeee=own), proc=proc) is not None


def test_detect_raises_when_the_daemon_fails(tmp_path: Path) -> None:
    client: Any = Mock()
    client.containers.get.side_effect = APIError(
        "daemon restarting", response=Mock(status_code=500)
    )
    proc = _proc(tmp_path, mountinfo=f"1 2 8:1 /docker/containers/{CONTAINER_ID}/hosts /etc/hosts")

    with pytest.raises(APIError):
        host_paths.detect(client, proc=proc)


def test_explicit_map_is_used_without_docker() -> None:
    factory = Mock(side_effect=AssertionError("no inspection"))
    paths = HostPaths(HostPathMap.parse('{"/a": "/b"}'), factory, containerized=lambda: True)
    assert paths.translate("/a/c") == "/b/c"


def test_outside_a_container_paths_pass_unchanged() -> None:
    factory = Mock(side_effect=AssertionError("no inspection"))
    paths = HostPaths(None, factory, containerized=lambda: False)
    assert paths.map() == IDENTITY


def test_detection_runs_once_and_retries_only_after_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    detected = HostPathMap.from_mapping({"/home/me": "/vm/me"})
    calls: list[Any] = []

    def detect(client: Any) -> HostPathMap | None:
        calls.append(client)
        if len(calls) == 1:
            raise RuntimeError("docker is restarting")
        return detected

    monkeypatch.setattr(host_paths, "detect", detect)
    paths = HostPaths(None, lambda: "client", containerized=lambda: True)

    # Never the untranslated path: the bind would mount the wrong directory.
    with pytest.raises(HostPathsUnavailable, match="docker is restarting"):
        paths.translate("/home/me/x")
    assert paths.translate("/home/me/x") == "/vm/me/x"
    assert paths.translate("/home/me/y") == "/vm/me/y"
    assert len(calls) == 2
    assert "could not inspect this container's mounts" in caplog.text


def test_unfindable_container_falls_back_to_the_identity_for_good(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[Any] = []

    def detect(client: Any) -> None:
        calls.append(client)

    monkeypatch.setattr(host_paths, "detect", detect)
    paths = HostPaths(None, lambda: "client", containerized=lambda: True)

    assert paths.map() == IDENTITY and paths.map() == IDENTITY
    assert len(calls) == 1
    assert "TTH_HOST_PATH_MAP" in caplog.text


def test_sandbox_reports_an_uninspectable_container_as_docker_unavailable() -> None:
    def unreachable() -> Any:
        raise RuntimeError("connection refused")

    manager = SandboxManager(
        SandboxConfig(), host_paths=HostPaths(None, unreachable, containerized=lambda: True)
    )

    with pytest.raises(DomainError) as excinfo:
        manager._daemon_path("/home/me/dev")

    assert excinfo.value.details == {"reason": "docker_unavailable"}


def test_manager_detects_through_its_own_docker_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defaults resolve on use, so replacing the client or the check reaches them."""
    monkeypatch.setattr(host_paths, "in_container", lambda: True)
    manager = SandboxManager(SandboxConfig())
    clients: list[object] = []

    def docker_client(kind: object) -> Any:
        clients.append(kind)
        return "client"

    def detect(client: object) -> HostPathMap:
        assert client == "client"
        return HostPathMap.from_mapping({"/home/me": "/vm/me"})

    monkeypatch.setattr(manager, "_docker_client", docker_client)
    monkeypatch.setattr(host_paths, "detect", detect)

    assert manager._daemon_path("/home/me/dev") == "/vm/me/dev"
    assert clients == [None]


def test_in_container_looks_for_the_runtime_marker(tmp_path: Path) -> None:
    assert not in_container(tmp_path)
    (tmp_path / ".dockerenv").touch()
    assert in_container(tmp_path)
