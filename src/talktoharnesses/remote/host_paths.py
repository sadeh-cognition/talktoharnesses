"""Translate the proxy's own paths into the bind sources the Docker daemon resolves.

A proxy on the Docker host hands its paths straight to the daemon. A proxy in
a container sees its bind mounts at their destinations, while the daemon
resolves a bind source on the host: the mount's ``Source``, which differs
when the operator mounted a host directory somewhere else in the container.

The map comes from ``TTH_HOST_PATH_MAP``, a JSON object of
``{"<proxy path>": "<daemon path>"}`` (``{}`` disables translation), or, when
it is unset and the proxy runs in a container, from that container's own bind
mounts. Paths translate by their longest matching prefix, compared component
by component. With an explicit map, paths outside every prefix are passed
unchanged.

With a detected map, a path outside every bind mount cannot be bound at all,
and neither can one on the container's named volumes: it lives in the
container's own filesystem, or in a volume whose ``Source``
(``/var/lib/docker/volumes/<name>/_data``) is not a host path on Docker
Desktop, which resolves bind sources on the host (or in the WSL distro) and
silently creates missing ones there, empty. Such paths raise
:class:`UnbindablePath`.

Docker Desktop for macOS reports a bind's ``Source`` as the VM's view of the
host path, ``/host_mnt/<host path>``; the detected map uses the host path,
which the Docker API accepts like any client's. Other ``Source`` values (on
WSL2, ``/run/desktop/mnt/host/wsl/docker-desktop-bind-mounts/<distro>/<hash>``)
are used as reported.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, cast

logger = logging.getLogger(__name__)

HOST_PATH_MAP_ENV = "TTH_HOST_PATH_MAP"
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
# /proc/self/mountinfo names the container's own /etc/hostname, resolv.conf
# and hosts files by their location under the daemon's containers directory.
_MOUNTINFO_ID = re.compile(r"/containers/([0-9a-f]{64})/")
# cgroup v1 paths and systemd scopes carry the id; cgroup v2 namespaces hide it.
_CGROUP_ID = re.compile(r"(?:docker[-/]|/)([0-9a-f]{64})(?:\.scope)?\s*$", re.M)
# Where Docker Desktop for macOS's VM sees the host's file system.
_DESKTOP_HOST_MOUNT = PurePosixPath("/host_mnt")


def _proxy_path(raw: str) -> PurePosixPath:
    path = PurePosixPath(raw)
    if not path.is_absolute():
        raise ValueError(f"{HOST_PATH_MAP_ENV} keys must be absolute paths, got {raw!r}")
    return path


def _daemon_path(raw: str) -> str:
    # Kept as text: the daemon's notation, not necessarily POSIX.
    if not raw.strip():
        raise ValueError(f"{HOST_PATH_MAP_ENV} values must be paths, got {raw!r}")
    return raw if raw == "/" else raw.rstrip("/")


class UnbindablePath(ValueError):
    """The path is on a named volume of the proxy's container, or under none of its
    bind mounts; no bind can reach it. ``reason`` tells the two apart."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class HostPathsUnavailable(RuntimeError):
    """The proxy's container could not be inspected; retried on the next use."""


def _desktop_host_path(source: str) -> str:
    """``source`` without Docker Desktop for macOS's ``/host_mnt`` prefix."""
    path = PurePosixPath(source)
    if path.is_relative_to(_DESKTOP_HOST_MOUNT) and path != _DESKTOP_HOST_MOUNT:
        return "/" + path.relative_to(_DESKTOP_HOST_MOUNT).as_posix()
    return source


@dataclass(frozen=True)
class HostPathMap:
    """Proxy path prefix to daemon path prefix, longest prefix first."""

    entries: tuple[tuple[PurePosixPath, str], ...] = ()
    # Destinations of the proxy container's named volumes.
    volumes: tuple[PurePosixPath, ...] = ()
    # Set for a detected map: a path under no entry is in the container's own
    # file system, not on the host.
    bind_mounts_only: bool = False

    @classmethod
    def from_mapping(
        cls,
        mapping: Mapping[str, str],
        *,
        volumes: Iterable[str] = (),
        bind_mounts_only: bool = False,
    ) -> HostPathMap:
        entries = [
            (_proxy_path(source), _daemon_path(target)) for source, target in mapping.items()
        ]
        entries.sort(key=lambda entry: len(entry[0].parts), reverse=True)
        return cls(
            tuple(entries), tuple(_proxy_path(volume) for volume in volumes), bind_mounts_only
        )

    @classmethod
    def parse(cls, raw: str) -> HostPathMap:
        """Read a ``TTH_HOST_PATH_MAP`` value: a JSON object of absolute paths."""
        try:
            value: object = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{HOST_PATH_MAP_ENV} is not valid JSON: {exc}") from exc
        if not isinstance(value, dict) or not all(
            isinstance(key, str) and isinstance(item, str)
            for key, item in cast(dict[object, object], value).items()
        ):
            raise ValueError(
                f'{HOST_PATH_MAP_ENV} must be a JSON object like {{"/proxy/path": "/daemon/path"}}'
            )
        return cls.from_mapping(cast(dict[str, str], value))

    @classmethod
    def from_mounts(cls, mounts: Iterable[Mapping[str, Any]]) -> HostPathMap:
        """Map each bind mount's destination to its source; anything else is unbindable."""
        mounts = [mount for mount in mounts if mount.get("Destination")]
        return cls.from_mapping(
            {
                str(mount["Destination"]): _desktop_host_path(str(mount["Source"]))
                for mount in mounts
                if mount.get("Type") == "bind" and mount.get("Source")
            },
            volumes=[
                str(mount["Destination"]) for mount in mounts if mount.get("Type") == "volume"
            ],
            bind_mounts_only=True,
        )

    def translate(self, path: str | os.PathLike[str]) -> str:
        """The daemon-side source for the proxy's absolute ``path``.

        Raises :class:`UnbindablePath` for a path on a named volume, and, for a
        detected map, for a path under no bind mount.
        """
        pure = PurePosixPath(os.fspath(path))
        match = next((entry for entry in self.entries if pure.is_relative_to(entry[0])), None)
        depth = len(match[0].parts) if match is not None else 0
        for volume in self.volumes:
            if pure.is_relative_to(volume) and len(volume.parts) > depth:
                raise UnbindablePath(
                    f"{pure} is on the Docker named volume mounted at {volume}, which sandbox "
                    "containers cannot bind; mount a host directory there instead",
                    reason="path_on_volume",
                )
        if match is None:
            if self.bind_mounts_only:
                raise UnbindablePath(
                    f"{pure} is under no bind mount of the TalkToHarnesses container, so "
                    "sandbox containers cannot bind it; mount a host directory there",
                    reason="path_not_bind_mounted",
                )
            return str(pure)
        source, target = match
        rest = pure.relative_to(source).as_posix()
        if rest == ".":
            return target
        return target + rest if target.endswith("/") else f"{target}/{rest}"


IDENTITY = HostPathMap()


def in_container(root: Path = Path("/")) -> bool:
    """True when this process runs in a Docker (or compatible) container."""
    return (root / ".dockerenv").exists() or (root / "run" / ".containerenv").exists()


def own_container_ids(proc: Path = Path("/proc")) -> list[str]:
    """Candidate identifiers of this process's container, most reliable first.

    mountinfo and the cgroup path name the full id. Docker sets the hostname
    to the short container id unless the operator picked one.
    """
    candidates: list[str] = []
    for name, pattern in (("self/mountinfo", _MOUNTINFO_ID), ("self/cgroup", _CGROUP_ID)):
        try:
            text = (proc / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        candidates.extend(match.group(1) for match in pattern.finditer(text))
    candidates += [os.environ.get("HOSTNAME", ""), socket.gethostname()]
    return [candidate for candidate in dict.fromkeys(candidates) if candidate]


def detect(client: Any, *, proc: Path = Path("/proc")) -> HostPathMap | None:
    """The mounts of this process's own container, or ``None`` when it cannot be found.

    Raises the Docker error when the daemon fails for another reason than an
    unknown candidate.
    """
    from docker.errors import APIError, NotFound

    hostname = socket.gethostname()
    for candidate in own_container_ids(proc):
        try:
            container = client.containers.get(candidate)
        except NotFound:
            continue
        except APIError as exc:
            # Not a valid container reference at all.
            if exc.is_client_error():
                continue
            raise
        # A candidate other than a full id must be a prefix of the container's
        # id: a hostname such as "tth" can name an unrelated container.
        if not (_CONTAINER_ID.fullmatch(candidate) or str(container.id).startswith(candidate)):
            continue
        if container.attrs.get("Config", {}).get("Hostname") != hostname:
            continue
        mounts: list[dict[str, Any]] = container.attrs.get("Mounts") or []
        return HostPathMap.from_mounts(mounts)
    return None


class HostPaths:
    """Resolves the map once per process: explicit, detected, or the identity.

    A failed inspection (Docker unreachable) raises :class:`HostPathsUnavailable`
    and is retried on the next use, so no bind is ever created untranslated; a
    container that cannot be found among the candidates falls back to the
    identity for good, with a warning. ``containerized`` defaults to
    :func:`in_container`, looked up on each use.
    """

    def __init__(
        self,
        explicit: HostPathMap | None,
        client_factory: Callable[[], Any],
        *,
        containerized: Callable[[], bool] | None = None,
    ) -> None:
        self._client_factory = client_factory
        self._containerized = containerized
        self._resolved: HostPathMap | None = explicit
        self._lock = threading.Lock()

    def map(self) -> HostPathMap:
        """Blocking on first use in a container (it inspects the container)."""
        with self._lock:
            if self._resolved is not None:
                return self._resolved
            containerized = self._containerized or in_container
            if not containerized():
                self._resolved = IDENTITY
                return IDENTITY
            try:
                detected = detect(self._client_factory())
            except Exception as exc:
                logger.warning("could not inspect this container's mounts", exc_info=True)
                raise HostPathsUnavailable(
                    f"could not inspect the TalkToHarnesses container's mounts to translate "
                    f"bind sources: {exc}"
                ) from exc
            if detected is None:
                logger.warning(
                    "running in a container that could not be found through the Docker API; "
                    "bind mounts use the proxy's own paths. Set %s if the daemon sees them "
                    "elsewhere.",
                    HOST_PATH_MAP_ENV,
                )
                detected = IDENTITY
            else:
                logger.info(
                    "bind mount sources are translated through this container's mounts: %s "
                    "(named volumes, which cannot be bound: %s)",
                    {str(source): target for source, target in detected.entries},
                    [str(volume) for volume in detected.volumes],
                )
            self._resolved = detected
            return detected

    def translate(self, path: str | os.PathLike[str]) -> str:
        return self.map().translate(path)
