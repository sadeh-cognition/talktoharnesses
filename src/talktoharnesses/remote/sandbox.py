"""Docker sandbox lifecycle for split services.

The proxy owns one long-lived container per harness kind, spawned on demand
the first time a kind's endpoint is resolved. A missing image is built locally
from the repo's per-kind build context. Containers are health-checked before
an endpoint is handed out, reused across client requests, recorded in the
sandbox store so the proxy can reattach to them after a restart, and left
running when the proxy shuts down.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, cast

import httpx
from pydantic import BaseModel
from tth_types.base import FROZEN
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.sandbox import SandboxStatus

from talktoharnesses.domain.errors import SandboxReplacementDeferred
from talktoharnesses.remote import docker_ops, sandbox_auth, sandbox_rtk, sandbox_workspace
from talktoharnesses.remote.docker_ops import container_otlp_endpoint as _container_otlp_endpoint
from talktoharnesses.remote.docker_ops import (
    ensure_docker_cli_available as ensure_docker_cli_available,
)
from talktoharnesses.remote.docker_ops import kind_slug as _kind_slug
from talktoharnesses.remote.docker_ops import rewrite_loopback_url as rewrite_loopback_url
from talktoharnesses.remote.host_paths import (
    HOST_PATH_MAP_ENV,
    HostPathMap,
    HostPaths,
    HostPathsUnavailable,
    UnbindablePath,
)
from talktoharnesses.remote.managed_logins import ManagedLogins, login_dir_from_env
from talktoharnesses.remote.sandbox_auth import AuthFileSpec as AuthFileSpec
from talktoharnesses.remote.sandbox_auth import HostCredentials as HostCredentials
from talktoharnesses.remote.sandbox_mounts import MountedPath, resolve_mount
from talktoharnesses.remote.sandbox_sessions import SPLIT_PORT as _CONTAINER_PORT
from talktoharnesses.remote.sandbox_sessions import health_field, require_no_sessions
from talktoharnesses.remote.sandbox_specs import HARNESS_SANDBOX_SPECS
from talktoharnesses.remote.sandbox_workspace import TOOLCHAIN_ENV as TOOLCHAIN_ENV
from talktoharnesses.remote.sandbox_workspace import WorkspaceSetupFailed as WorkspaceSetupFailed
from talktoharnesses.remote.sandbox_workspace import WorkspaceSetupOutcome as WorkspaceSetupOutcome
from talktoharnesses.remote.sandbox_workspace import WorkspaceSetupStarted as WorkspaceSetupStarted
from talktoharnesses.remote.workspace_preparation import WorkspacePreparation

logger = logging.getLogger(__name__)

DEFAULT_PORTS: dict[HarnessKind, int] = {
    kind: spec.default_port for kind, spec in HARNESS_SANDBOX_SPECS.items()
}

# Host credential sources. Scoped sandboxes receive opaque handles, never these values.
DEFAULT_ENV_PASSTHROUGH: dict[HarnessKind, tuple[str, ...]] = {
    kind: spec.default_env_passthrough for kind, spec in HARNESS_SANDBOX_SPECS.items()
}

# Kinds whose sandboxes may start without any host credential. Unset, that is
# OpenCode, whose free models need none (as every kind could before credentials
# were checked); a value, even blank, replaces the default.
CREDENTIAL_OPTIONAL_ENV = "TTH_SANDBOX_CREDENTIAL_OPTIONAL"
DEFAULT_CREDENTIAL_OPTIONAL = frozenset(
    kind for kind, spec in HARNESS_SANDBOX_SPECS.items() if spec.credential_optional
)

# An operator-only split test/embedding hook a kind may pass through: a Python
# import path, not a credential.
SPLIT_ADAPTER_FACTORY_ENV = "TTH_SPLIT_ADAPTER_FACTORY"

_OTEL_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"
_OTEL_HEADERS_ENV = "OTEL_EXPORTER_OTLP_HEADERS"
# Container env the manager owns; operator passthrough may never override it.
_MANAGED_ENV_KEYS = frozenset(
    {"TTH_SPLIT_TOKEN", _OTEL_ENDPOINT_ENV, _OTEL_HEADERS_ENV, *TOOLCHAIN_ENV}
)


DEFAULT_WORKSPACE_SETUP_TIMEOUT = 900.0


def _split_port_env(kind: HarnessKind) -> str:
    return f"TTH_SPLIT_PORT_{kind.value.upper()}"


def security_options(kind: HarnessKind) -> list[str]:
    return ["no-new-privileges:true", *HARNESS_SANDBOX_SPECS[kind].extra_security_opts]


@dataclass(frozen=True, slots=True)
class BindMountSpec:
    target: str
    source: str
    read_only: bool = False


@dataclass(frozen=True, slots=True)
class ContainerSpec:
    """Single source of truth for creating and matching a split container."""

    image: str
    name: str
    environment: Mapping[str, str]
    volumes: Mapping[str, str]
    binds: tuple[BindMountSpec, ...]
    security_opts: tuple[str, ...]
    pids_limit: int
    memory_limit: int
    checked_env_keys: frozenset[str] | None = None
    ports: Mapping[str, tuple[str, int]] | None = None
    network: str | None = None
    network_disabled: bool = False
    dns: tuple[str, ...] | None = None
    labels: Mapping[str, str] | None = None
    exact_mounts: bool = False
    check_bind_rw: bool = False

    def to_run_kwargs(
        self,
        mount_type: Any,
        bind_builder: Any,
    ) -> dict[str, Any]:
        mounts: list[Any] = [
            mount_type(target=target, source=volume_name, type="volume")
            for target, volume_name in self.volumes.items()
        ]
        for bind in self.binds:
            mounts.append(
                bind_builder(mount_type, bind.target, bind.source, read_only=bind.read_only)
            )
        kwargs: dict[str, Any] = {
            "name": self.name,
            "detach": True,
            "init": True,
            "restart_policy": {"Name": "unless-stopped"},
            "mounts": mounts,
            "environment": dict(self.environment),
            "cap_drop": ["ALL"],
            "security_opt": list(self.security_opts),
            "pids_limit": self.pids_limit,
            "mem_limit": self.memory_limit,
        }
        if self.ports is not None:
            kwargs["ports"] = dict(self.ports)
        if self.network is not None:
            kwargs["network"] = self.network
        if self.network_disabled:
            kwargs["network_disabled"] = True
        if self.dns is not None:
            kwargs["dns"] = list(self.dns)
        if self.labels is not None:
            kwargs["labels"] = dict(self.labels)
        return kwargs

    def matches(self, container: Any) -> bool:
        tags = list(getattr(container.image, "tags", []) or [])
        if self.image not in tags:
            return False
        attrs: dict[str, Any] = container.attrs
        actual_env = docker_ops.image_environment(attrs.get("Config"))
        if self.checked_env_keys is not None:
            if any(
                actual_env.get(key) != self.environment.get(key) for key in self.checked_env_keys
            ):
                return False
        elif any(actual_env.get(key) != value for key, value in self.environment.items()):
            return False

        host_config: dict[str, Any] = attrs.get("HostConfig", {})
        if set(host_config.get("SecurityOpt", [])) != set(self.security_opts):
            return False
        if host_config.get("PidsLimit") != self.pids_limit:
            return False
        if host_config.get("Memory") != self.memory_limit:
            return False

        if self.ports is not None:
            port_bindings = host_config.get("PortBindings", {})
            for container_port, (host_ip, host_port) in self.ports.items():
                bindings = cast(object, port_bindings.get(container_port))
                if not isinstance(bindings, list) or not bindings:
                    return False
                first = cast(object, bindings[0])
                if not isinstance(first, dict):
                    return False
                binding = cast(dict[str, Any], first)
                if binding.get("HostIp") != host_ip or binding.get("HostPort") != str(host_port):
                    return False
        elif host_config.get("PortBindings"):
            return False

        if self.network_disabled:
            extra_hosts = cast("list[str]", host_config.get("ExtraHosts") or [])
            if extra_hosts or host_config.get("NetworkMode") != "none":
                return False
        if self.network is not None:
            if set(attrs["NetworkSettings"]["Networks"]) != {self.network}:
                return False
            if set(host_config.get("CapDrop", [])) != {"ALL"}:
                return False
        if self.dns is not None and host_config.get("Dns") != list(self.dns):
            return False

        actual_mounts = {mount.get("Destination"): mount for mount in attrs.get("Mounts", [])}
        expected_targets = {*self.volumes, *(bind.target for bind in self.binds)}
        if self.exact_mounts and set(actual_mounts) != expected_targets:
            return False
        for target, volume_name in self.volumes.items():
            mount = actual_mounts.get(target)
            if mount is None or mount.get("Name") != volume_name:
                return False
            if not self.exact_mounts and mount.get("Type") != "volume":
                return False
        for bind in self.binds:
            mount = actual_mounts.get(bind.target)
            if mount is None or mount.get("Type") != "bind":
                return False
            if self.check_bind_rw and mount.get("RW") != (not bind.read_only):
                return False
        return True


# Every harness sandbox's pids limit unless TTH_SANDBOX_PIDS_LIMIT sets one.
# It counts threads, and harness CLIs are thread-hungry: around ten concurrent
# grok or Codex sessions (35-40 threads each for Codex) exhausted the 512
# these sandboxes once had.
DEFAULT_SANDBOX_PIDS_LIMIT = 2048
SANDBOX_PIDS_LIMIT_ENV = "TTH_SANDBOX_PIDS_LIMIT"

# Every harness sandbox's memory limit unless TTH_SANDBOX_MEMORY_LIMIT sets one.
DEFAULT_SANDBOX_MEMORY_LIMIT = 4 * 1024**3
MIN_SANDBOX_MEMORY_LIMIT = 64 * 1024**2
SANDBOX_MEMORY_LIMIT_ENV = "TTH_SANDBOX_MEMORY_LIMIT"

_MEMORY_LIMIT_RE = re.compile(r"^\s*(\d+)\s*([kmgt]i?b?|b)?\s*$", re.IGNORECASE)
_MEMORY_MULTIPLIERS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "ki": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mi": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gi": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
    "ti": 1024**4,
    "tib": 1024**4,
}


class SandboxConfig(BaseModel):
    model_config = FROZEN

    ports: dict[HarnessKind, int] = {}
    image_tag: str = "latest"
    # Host roots bind-mounted into every sandbox container at the same path.
    # Set via TTH_SANDBOX_MOUNT_ROOTS (colon-separated absolute paths),
    # defaulting to $HOME/dev; harness working directories and workspace
    # roots must live under one of them.
    mount_roots: tuple[str, ...] = ()
    env_passthrough: dict[HarnessKind, tuple[str, ...]] = {}
    # Login files configured through TTH_SANDBOX_<KIND>_AUTH_FILE; default
    # logins under $HOME are looked up on use (see auth_file), so logging in or
    # out needs no restart.
    auth_files: dict[HarnessKind, str] = {}
    # TTH_LOGIN_DIR: where logins made through the API are kept, one directory
    # per kind (see managed_logins). None keeps no such logins.
    login_dir: str | None = None
    # TTH_SANDBOX_CREDENTIAL_OPTIONAL: kinds whose sandboxes may start without
    # any host credential (a free model, or a provider the project configures).
    credential_optional: frozenset[HarnessKind] = frozenset()
    forward_otel_headers: bool = False
    # TTH_SANDBOX_PIDS_LIMIT: processes and threads one harness sandbox may
    # run, shared by all its sessions. A sandbox created with another limit is
    # recreated once its split holds no sessions.
    pids_limit: int = DEFAULT_SANDBOX_PIDS_LIMIT
    # TTH_SANDBOX_MEMORY_LIMIT: memory one harness sandbox may use (in bytes),
    # shared by all its sessions. A sandbox created with another limit is
    # recreated once its split holds no sessions.
    memory_limit: int = DEFAULT_SANDBOX_MEMORY_LIMIT
    health_timeout: float = 90.0
    health_poll_interval: float = 1.0
    build_timeout: float = 1800.0
    prepare_grace: float = 60.0
    # Repo-declared ``.tth/setup.sh`` runs before a session starts in a
    # working directory; TTH_WORKSPACE_SETUP=0 is the operator kill switch.
    workspace_setup_enabled: bool = True
    workspace_setup_timeout: float = DEFAULT_WORKSPACE_SETUP_TIMEOUT
    # TTH_HOST_PATH_MAP: the proxy's path prefixes and the paths the Docker
    # daemon binds for them. None detects them when the proxy runs in a
    # container (see host_paths); {} turns translation off.
    host_path_map: dict[str, str] | None = None
    # TTH_GATEWAY_NETWORK: an existing Docker network the proxy shares with
    # the scope gateways, which it then reaches by container name instead of
    # a published loopback port (a proxy in a container has no host loopback).
    gateway_network: str | None = None
    # TTH_GATEWAY_LOG_DENIED_PATHS=1: scope gateways also log a denied request's
    # path, never its query. For live gates; paths can carry arbitrary text.
    log_denied_paths: bool = False
    # TTH_SCOPE_NAMESPACE: mixed into scope names, so proxies that share a
    # Docker daemon never pick the same container, network or volume names
    # for one project. Unset, scopes keep the names they always had.
    scope_namespace: str | None = None

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> SandboxConfig:
        env = dict(os.environ) if environ is None else environ
        ports: dict[HarnessKind, int] = dict(DEFAULT_PORTS)
        for kind in HarnessKind:
            port = env.get(_split_port_env(kind))
            if port:
                ports[kind] = int(port)
        passthrough = dict(DEFAULT_ENV_PASSTHROUGH)
        for kind in HarnessKind:
            raw = env.get(f"TTH_SANDBOX_ENV_{kind.value.upper()}")
            if raw is not None:
                passthrough[kind] = tuple(name.strip() for name in raw.split(",") if name.strip())
        auth_files = sandbox_auth.configured_auth_files(env)
        home = env.get("HOME")
        raw_mount_roots = env.get("TTH_SANDBOX_MOUNT_ROOTS")
        if raw_mount_roots is not None:
            mount_roots = tuple(root.strip() for root in raw_mount_roots.split(":") if root.strip())
        else:
            mount_roots = (str(Path(home) / "dev"),) if home else ()
        raw_setup_timeout = env.get("TTH_WORKSPACE_SETUP_TIMEOUT")
        raw_optional = env.get(CREDENTIAL_OPTIONAL_ENV)
        credential_optional = (
            DEFAULT_CREDENTIAL_OPTIONAL
            if raw_optional is None
            else frozenset(
                _harness_kind(name.strip(), CREDENTIAL_OPTIONAL_ENV)
                for name in raw_optional.split(",")
                if name.strip()
            )
        )
        raw_path_map = env.get(HOST_PATH_MAP_ENV, "").strip()
        host_path_map = (
            {str(source): target for source, target in HostPathMap.parse(raw_path_map).entries}
            if raw_path_map
            else None
        )
        return cls(
            ports=ports,
            image_tag=env.get("TTH_SANDBOX_IMAGE_TAG", "latest"),
            mount_roots=mount_roots,
            env_passthrough=passthrough,
            auth_files=auth_files,
            login_dir=login_dir_from_env(env),
            credential_optional=credential_optional,
            forward_otel_headers=env.get("TTH_SANDBOX_FORWARD_OTEL_HEADERS") == "1",
            pids_limit=_pids_limit(env.get(SANDBOX_PIDS_LIMIT_ENV, "")),
            memory_limit=_memory_limit(env.get(SANDBOX_MEMORY_LIMIT_ENV, "")),
            workspace_setup_enabled=env.get("TTH_WORKSPACE_SETUP") != "0",
            workspace_setup_timeout=(
                float(raw_setup_timeout) if raw_setup_timeout else DEFAULT_WORKSPACE_SETUP_TIMEOUT
            ),
            host_path_map=host_path_map,
            gateway_network=env.get("TTH_GATEWAY_NETWORK", "").strip() or None,
            log_denied_paths=env.get("TTH_GATEWAY_LOG_DENIED_PATHS") == "1",
            scope_namespace=env.get("TTH_SCOPE_NAMESPACE", "").strip() or None,
        )

    def host_credentials(self, kind: HarnessKind, environ: Mapping[str, str]) -> HostCredentials:
        """``kind``'s credential sources: its auth file and the passthrough API keys
        ``environ`` sets (``HOME`` there locates the default login).

        A blank variable is no credential: Compose files pass optional keys as
        ``KEY: ${KEY:-}``, and a blank API key would replace the host login.
        """
        names = tuple(
            name for name in self.env_passthrough.get(kind, ()) if name != SPLIT_ADAPTER_FACTORY_ENV
        )
        resolved = self.resolved_auth_file(kind, environ)
        return HostCredentials(
            kind=kind,
            auth_file=resolved.path if resolved is not None else None,
            auth_file_source=resolved.source if resolved is not None else None,
            api_keys={name: value for name in names if (value := environ.get(name, "").strip())},
            api_key_variables=names,
            default_auth_file=sandbox_auth.default_auth_file(
                environ, sandbox_auth.AUTH_FILE_DEFAULTS[kind]
            ),
            optional=kind in self.credential_optional,
        )

    def resolved_auth_file(
        self, kind: HarnessKind, environ: Mapping[str, str]
    ) -> sandbox_auth.ResolvedAuthFile | None:
        """``kind``'s login file together with its provenance."""
        configured = self.auth_files.get(kind)
        if configured is not None:
            return sandbox_auth.ResolvedAuthFile(configured, "configured_file")
        spec = sandbox_auth.AUTH_FILE_DEFAULTS[kind]
        if self.login_file_configured(kind, environ):
            path = sandbox_auth.auth_file_from_env(environ, spec)
            return (
                sandbox_auth.ResolvedAuthFile(path, "configured_file") if path is not None else None
            )
        managed = self.managed_logins()
        if managed is not None and managed.exists(kind):
            return sandbox_auth.ResolvedAuthFile(str(managed.file(kind)), "managed_login")
        path = sandbox_auth.auth_file_from_env(environ, spec)
        return sandbox_auth.ResolvedAuthFile(path, "host_login") if path is not None else None

    def auth_file(self, kind: HarnessKind, environ: Mapping[str, str]) -> str | None:
        """``kind``'s login file: the one configured at startup, else the login
        made through the API, else as ``environ`` resolves it now, so a login
        created or deleted needs no proxy restart. Setting the kind's variable,
        even blank, rules out the other two.
        """
        resolved = self.resolved_auth_file(kind, environ)
        return resolved.path if resolved is not None else None

    def login_file_configured(self, kind: HarnessKind, environ: Mapping[str, str]) -> bool:
        """Whether the operator fixed ``kind``'s login file with its
        ``TTH_SANDBOX_<KIND>_AUTH_FILE``, which a login made through the API
        would never replace."""
        variable = sandbox_auth.AUTH_FILE_DEFAULTS[kind].environment_variable
        return kind in self.auth_files or variable in environ

    def managed_logins(self) -> ManagedLogins | None:
        """The logins made through the API, when a directory for them is set."""
        return ManagedLogins(self.login_dir) if self.login_dir is not None else None

    def managed_logins_for(
        self, kind: HarnessKind, environ: Mapping[str, str]
    ) -> ManagedLogins | None:
        """The managed logins that a sign-in of ``kind`` would take effect in, or
        ``None`` when this host keeps none, fixes ``kind``'s login file, or
        overrides it with an API key."""
        managed = self.managed_logins()
        if (
            managed is None
            or self.login_file_configured(kind, environ)
            or bool(self.host_credentials(kind, environ).api_keys)
        ):
            return None
        return managed

    def current_auth_files(self, environ: Mapping[str, str]) -> list[str]:
        """Every kind's login file, as :meth:`auth_file` finds it now."""
        return [path for kind in HarnessKind if (path := self.auth_file(kind, environ))]

    def split_adapter_factory(self, kind: HarnessKind, environ: Mapping[str, str]) -> str | None:
        """The :data:`SPLIT_ADAPTER_FACTORY_ENV` hook, when the kind passes it through.

        ``TTH_SPLIT_ADAPTER_FACTORY_<KIND>`` overrides it for one kind, so kinds
        whose splits name different factories can run side by side.
        """
        if SPLIT_ADAPTER_FACTORY_ENV not in self.env_passthrough.get(kind, ()):
            return None
        specific = environ.get(f"{SPLIT_ADAPTER_FACTORY_ENV}_{kind.value.upper()}", "").strip()
        return specific or environ.get(SPLIT_ADAPTER_FACTORY_ENV, "").strip() or None

    def host_paths(self, client_factory: Callable[[], Any] | None = None) -> HostPaths:
        """A resolver for :attr:`host_path_map`; share one per proxy process.

        ``client_factory`` defaults to :func:`docker_ops.docker_client`, looked
        up when the resolver first needs Docker.
        """
        explicit = self.host_path_map
        return HostPaths(
            HostPathMap.from_mapping(explicit) if explicit is not None else None,
            client_factory or (lambda: docker_ops.docker_client()),
        )


def _pids_limit(raw: str) -> int:
    """The pids limit ``TTH_SANDBOX_PIDS_LIMIT`` sets; the default when blank."""
    if not raw.strip():
        return DEFAULT_SANDBOX_PIDS_LIMIT
    try:
        limit = int(raw)
    except ValueError:
        limit = 0
    if limit < 1:
        raise ValueError(f"{SANDBOX_PIDS_LIMIT_ENV} must be a positive integer, not {raw!r}")
    return limit


def _memory_limit(raw: str) -> int:
    """The memory limit in bytes ``TTH_SANDBOX_MEMORY_LIMIT`` sets; the default when blank."""
    if not raw.strip():
        return DEFAULT_SANDBOX_MEMORY_LIMIT
    match = _MEMORY_LIMIT_RE.match(raw)
    if match is None:
        raise ValueError(
            f"{SANDBOX_MEMORY_LIMIT_ENV} must be a memory size of at least 64m "
            f"(for example '4g' or '6144m'), not {raw!r}"
        )
    amount = int(match.group(1))
    unit = (match.group(2) or "").lower()
    limit = amount * _MEMORY_MULTIPLIERS[unit]
    if limit < MIN_SANDBOX_MEMORY_LIMIT:
        raise ValueError(
            f"{SANDBOX_MEMORY_LIMIT_ENV} must be a memory size of at least 64m "
            f"(for example '4g' or '6144m'), not {raw!r}"
        )
    return limit


def _harness_kind(name: str, variable: str) -> HarnessKind:
    """``name`` as a kind value (``prime_agent``) or image slug (``prime-agent``),
    the form :mod:`talktoharnesses.remote.credential_table` prints."""
    for kind in HarnessKind:
        if name in (kind.value, _kind_slug(kind)):
            return kind
    known = ", ".join(_kind_slug(kind) for kind in HarnessKind)
    raise ValueError(f"{variable} names an unknown harness {name!r} (known: {known})")


def credentialed_kinds(environ: Mapping[str, str]) -> list[HarnessKind]:
    """The kinds whose sandboxes can start under ``environ``, in :class:`HarnessKind`
    order: they find a usable provider credential (``HOME`` there locates the
    default logins), or ``TTH_SANDBOX_CREDENTIAL_OPTIONAL`` lets them start without.

    Raises :class:`ValueError` for an invalid TalkToHarnesses environment.
    """
    config = SandboxConfig.from_env(dict(environ))
    return [
        kind for kind in HarnessKind if config.host_credentials(kind, environ).problem() is None
    ]


def _retrieve_outcome(task: asyncio.Task[SplitEndpoint]) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.info("sandbox preparation failed: %r", error)


@dataclass(frozen=True)
class SplitEndpoint:
    base_url: str
    token: str | None = None
    # Set for proxy-managed sandboxes: the hostname a container uses to reach
    # loopback services on the proxy host, so harness-facing URLs in the
    # configuration (MCP servers) can be rewritten before they cross over.
    loopback_alias: str | None = None


SandboxRecordStatus = Literal["preparing", "ready", "failed"]


class SandboxRecordData(BaseModel):
    """One sandbox the proxy has spawned, as persisted in the sandbox store."""

    kind: HarnessKind
    scope: str = ""
    container_name: str
    image: str
    host_port: int
    base_url: str
    split_token: str
    status: SandboxRecordStatus
    created_at: datetime
    updated_at: datetime
    last_ready_at: datetime | None = None


class SandboxStore(Protocol):
    """Persistence for sandbox records; implemented by the Django layer."""

    async def get(self, scope: str) -> SandboxRecordData | None: ...

    async def upsert(self, record: SandboxRecordData) -> None: ...

    async def reserve(self, record: SandboxRecordData) -> SandboxRecordData:
        """Atomically insert ``record`` unless the kind already has a row.

        Returns the stored record either way. Concurrent workers preparing the
        same kind must all end up with the first writer's split token; a plain
        get-then-upsert would let each mint its own and recreate each other's
        container.
        """
        ...

    async def delete(self, scope: str) -> None:
        """Remove ``scope``'s row, if any."""
        ...


@dataclass
class SandboxManager:
    """Ensures a healthy split endpoint per kind; boots Docker sandboxes on demand."""

    config: SandboxConfig
    store: SandboxStore | None = None
    # Translates bind sources for the daemon; created from the config on first
    # use unless the owner shares one.
    host_paths: HostPaths | None = None
    _locks: dict[HarnessKind, asyncio.Lock] = field(default_factory=dict[HarnessKind, asyncio.Lock])
    _endpoints: dict[HarnessKind, SplitEndpoint] = field(
        default_factory=dict[HarnessKind, SplitEndpoint]
    )
    _prepare_tasks: dict[HarnessKind, asyncio.Task[SplitEndpoint]] = field(
        default_factory=dict[HarnessKind, asyncio.Task[SplitEndpoint]]
    )
    _workspace_preparation: WorkspacePreparation | None = field(default=None, init=False)

    def _lock_for(self, kind: HarnessKind) -> asyncio.Lock:
        lock = self._locks.get(kind)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[kind] = lock
        return lock

    def _port_for(self, kind: HarnessKind) -> int:
        return self.config.ports.get(kind, DEFAULT_PORTS[kind])

    def _daemon_path(self, path: str | Path) -> str:
        """Blocking on first use; the bind source the Docker daemon resolves for ``path``."""
        if self.host_paths is None:
            # Through _docker_client, so whatever replaces it reaches Docker here too.
            self.host_paths = self.config.host_paths(lambda: self._docker_client(None))
        try:
            return self.host_paths.translate(path)
        except UnbindablePath as exc:
            raise DomainError(
                ErrorCode.SANDBOX_UNAVAILABLE,
                str(exc),
                details={"reason": exc.reason, "path": str(path)},
            ) from exc
        except HostPathsUnavailable as exc:
            raise DomainError(
                ErrorCode.SANDBOX_UNAVAILABLE, str(exc), details={"reason": "docker_unavailable"}
            ) from exc

    def _bind(
        self, mount_type: Any, target: str, source: str | Path, *, read_only: bool = False
    ) -> Any:
        """Blocking on first use; a bind mount of the proxy's ``source`` at ``target``.

        Every bind goes through here, so none skips :meth:`_daemon_path`.
        """
        return mount_type(
            target=target, source=self._daemon_path(source), type="bind", read_only=read_only
        )

    def _mount_roots(self) -> tuple[str, ...]:
        """Host roots bind-mounted into every sandbox (patched by live gates)."""
        return self.config.mount_roots

    def _resolve_mount(self, kind: HarnessKind, directory: str) -> MountedPath:
        return resolve_mount(kind, directory, self._mount_roots())

    def sandbox_path(self, kind: HarnessKind, directory: str) -> str:
        """The admitted path spelled where the sandbox actually binds it."""
        return self._resolve_mount(kind, directory).sandbox

    def _require_mounted(self, kind: HarnessKind, required_paths: tuple[str, ...]) -> None:
        for directory in required_paths:
            self.sandbox_path(kind, directory)

    async def endpoint(
        self,
        kind: HarnessKind,
        required_paths: tuple[str, ...] = (),
    ) -> SplitEndpoint:
        preparation = await self._preparation(kind, required_paths)
        if isinstance(preparation, SplitEndpoint):
            return preparation
        # Shield the shared prepare task: a caller timing out (or being
        # cancelled) must not abort an image build other callers will join.
        try:
            return await asyncio.wait_for(asyncio.shield(preparation), self.config.prepare_grace)
        except TimeoutError:
            raise DomainError(
                ErrorCode.SANDBOX_PREPARING,
                f"sandbox for {kind.value} is being prepared",
                details={"kind": kind.value},
            ) from None

    async def start_preparing(
        self, kind: HarnessKind, required_paths: tuple[str, ...] = ()
    ) -> None:
        """Begin preparing the kind's sandbox unless it is ready or underway; no waiting."""
        await self._preparation(kind, required_paths)

    async def _preparation(
        self, kind: HarnessKind, required_paths: tuple[str, ...]
    ) -> SplitEndpoint | asyncio.Task[SplitEndpoint]:
        """The kind's healthy endpoint, else the task preparing it, started if none runs."""
        await asyncio.to_thread(self._require_mounted, kind, required_paths)
        async with self._lock_for(kind):
            cached = self._endpoints.get(kind)
            if cached is not None:
                if await self._endpoint_healthy(kind, cached):
                    return cached
                self._endpoints.pop(kind, None)
            task = self._prepare_tasks.get(kind)
            if task is None or task.done():
                task = asyncio.create_task(self._prepare(kind))
                # Nobody may await it (a caller that started it and left):
                # retrieving the outcome keeps a failure from being reported
                # as never retrieved; status() reads it from the task.
                task.add_done_callback(_retrieve_outcome)
                self._prepare_tasks[kind] = task
            return task

    async def status(self, kind: HarnessKind) -> SandboxStatus:
        """The kind's sandbox as this process sees it.

        Its preparation in this process decides while it runs or after it
        failed; otherwise a ready, running sandbox is ``ready`` and anything
        else ``stopped``. A preparation in another process reads as stopped
        until it is ready.

        A read that finds the last preparation deferred the sandbox's
        replacement starts the next try: a client that asked for the
        preparation once follows it here, and nothing else would replace the
        sandbox once its sessions end.
        """
        task = self._prepare_tasks.get(kind)
        if task is not None:
            if not task.done():
                return SandboxStatus(state="preparing")
            if not task.cancelled() and (error := task.exception()) is not None:
                if isinstance(error, SandboxReplacementDeferred):
                    # New sessions wait for the replacement; nothing failed.
                    # The first try checked the mounts.
                    await self._preparation(kind, ())
                    return SandboxStatus(state="preparing")
                message = error.message if isinstance(error, DomainError) else str(error)
                return SandboxStatus(state="failed", error=message or type(error).__name__)
        if await self.running_endpoint(kind) is not None:
            return SandboxStatus(state="ready")
        return SandboxStatus(state="stopped")

    async def prepare_workspace(
        self,
        kind: HarnessKind,
        working_directory: str,
        *,
        redaction_patterns: tuple[str, ...] = (),
        on_started: Callable[[WorkspaceSetupStarted], None] | None = None,
    ) -> WorkspaceSetupOutcome | None:
        """Delegate repo-declared setup after the caller resolves the endpoint."""
        if not self.config.workspace_setup_enabled:
            return None
        if self._workspace_preparation is None:
            self._workspace_preparation = WorkspacePreparation(
                resolve=self._resolve_mount,
                writable=self._setup_writable,
                run=self._run_workspace_setup,
                timeout=self.config.workspace_setup_timeout,
            )
        return await self._workspace_preparation.prepare(
            kind, working_directory, redaction_patterns=redaction_patterns, on_started=on_started
        )

    def _setup_writable(self, working_directory: str) -> bool:
        """Whether this sandbox binds ``working_directory``, as
        the mount resolver spells it, writable; every mount root is
        writable here."""
        del working_directory
        return True

    def _run_workspace_setup(
        self,
        kind: HarnessKind,
        working_directory: str,
        *,
        timeout: float,
        redaction_patterns: tuple[str, ...],
        on_started: Callable[[WorkspaceSetupStarted], None],
    ) -> WorkspaceSetupOutcome:
        """Blocking docker-py path; always called via asyncio.to_thread."""
        return sandbox_workspace.run_setup(
            self._docker_client(kind),
            container_name=self._container_name(kind),
            kind=kind,
            working_directory=working_directory,
            timeout=timeout,
            redaction_patterns=redaction_patterns,
            on_started=on_started,
        )

    async def _prepare(self, kind: HarnessKind) -> SplitEndpoint:
        name = self._container_name(kind)
        image = self._image(kind)
        port = self._port_for(kind)
        base_url = f"http://127.0.0.1:{port}"
        now = datetime.now(UTC)
        record = SandboxRecordData(
            kind=kind,
            scope=name,
            container_name=name,
            image=image,
            host_port=port,
            base_url=base_url,
            split_token=secrets.token_urlsafe(32),
            status="preparing",
            created_at=now,
            updated_at=now,
            last_ready_at=None,
        )
        stored: SandboxRecordData | None = None
        if self.store is not None:
            # Atomic claim: whichever worker inserts the kind's row first owns
            # the split token, and everyone else adopts it.
            stored = await self.store.reserve(record)
            record = record.model_copy(
                update={
                    "split_token": stored.split_token,
                    "created_at": stored.created_at,
                    "last_ready_at": stored.last_ready_at,
                    # Where the sandbox was last reached. It may still run
                    # there with turns in flight, which a restarted proxy
                    # reattaches to while this preparation builds an image.
                    "image": stored.image,
                    "host_port": stored.host_port,
                    "base_url": stored.base_url,
                }
            )
        token = record.split_token
        await self._save(record)
        try:
            await self._start_container(kind, token)
            base_url = self._base_url(kind)
            record = record.model_copy(
                update={
                    "base_url": base_url,
                    "host_port": self._port_for(kind),
                    "image": self._container_image(kind),
                }
            )
            await self._wait_healthy(kind, base_url)
        except SandboxReplacementDeferred:
            # The sandbox is as it was before this preparation.
            if stored is not None:
                await self._save(record.model_copy(update={"status": stored.status}))
            raise
        except BaseException:
            await self._save(record.model_copy(update={"status": "failed"}))
            raise
        ready_at = datetime.now(UTC)
        await self._save(record.model_copy(update={"status": "ready", "last_ready_at": ready_at}))
        endpoint = SplitEndpoint(base_url=base_url, token=token, loopback_alias=None)
        self._endpoints[kind] = endpoint
        return endpoint

    async def _start_container(self, kind: HarnessKind, token: str) -> None:
        """Check the prerequisites, build the image when it is missing, then run
        the container.

        Docker failures from any step become SANDBOX_UNAVAILABLE with a
        classified reason; subclasses override only the blocking steps.
        """
        from docker.errors import DockerException

        try:
            await asyncio.to_thread(self._check_prerequisites, kind)
            await asyncio.to_thread(self._ensure_image, kind)
            await asyncio.to_thread(self._ensure_container, kind, token)
        except DockerException as exc:
            raise docker_ops.docker_failure(
                exc, name=self._container_name(kind), kind=kind
            ) from exc

    def _base_url(self, kind: HarnessKind) -> str:
        return f"http://127.0.0.1:{self._port_for(kind)}"

    async def _endpoint_healthy(self, kind: HarnessKind, endpoint: SplitEndpoint) -> bool:
        try:
            async with httpx.AsyncClient(base_url=endpoint.base_url, timeout=2.0) as client:
                response = await client.get("/v1/health")
            return (
                response.status_code == 200 and health_field(response.content, "kind") == kind.value
            )
        except httpx.HTTPError:
            return False

    async def _save(self, record: SandboxRecordData) -> None:
        if self.store is None:
            return
        await self.store.upsert(record.model_copy(update={"updated_at": datetime.now(UTC)}))

    async def running_endpoint(
        self, kind: HarnessKind, *, require_ready: bool = True
    ) -> SplitEndpoint | None:
        """Read an existing endpoint without preparing, repairing or building.

        ``require_ready=False`` also returns where a sandbox that is being
        prepared again, or whose latest preparation failed, was last reached:
        a reattach asks the split there for its session, and the split's
        answer decides.
        """
        record = (
            await self.store.get(self._container_name(kind)) if self.store is not None else None
        )
        if record is not None:
            if require_ready and record.status != "ready":
                return None
            endpoint = SplitEndpoint(base_url=record.base_url, token=record.split_token)
        else:
            endpoint = self._endpoints.get(kind)
        if endpoint is None or not await asyncio.to_thread(
            self._container_running, self._container_name(kind)
        ):
            return None
        return endpoint

    def _container_running(self, container_name: str) -> bool:
        return docker_ops.container_running(container_name)

    def _container_name(self, kind: HarnessKind) -> str:
        return f"tth-{_kind_slug(kind)}"

    def _image(self, kind: HarnessKind) -> str:
        return docker_ops.base_image(kind, self.config.image_tag)

    def _container_image(self, kind: HarnessKind) -> str:
        """The image the kind's running container was created from."""
        return self._image(kind)

    def _environment(self, kind: HarnessKind, token: str) -> dict[str, str]:
        # OTel vars are always managed (not via the per-kind passthrough
        # tuples) so TTH_SANDBOX_ENV_<KIND> overrides cannot drop them.
        # OTEL_SERVICE_NAME is deliberately not forwarded: each split bakes
        # its own service name.
        environment = {
            **TOOLCHAIN_ENV,
            "TTH_SPLIT_TOKEN": token,
            _OTEL_ENDPOINT_ENV: _container_otlp_endpoint(os.environ.get(_OTEL_ENDPOINT_ENV)),
        }
        return environment

    def _container_spec(
        self,
        kind: HarnessKind,
        *,
        image: str,
        name: str,
        environment: dict[str, str],
    ) -> ContainerSpec:
        return ContainerSpec(
            image=image,
            name=name,
            environment=environment,
            checked_env_keys=frozenset(
                {*_MANAGED_ENV_KEYS, *self.config.env_passthrough.get(kind, ())}
            ),
            volumes={"/home/agent": f"{name}-home", "/data": f"{name}-data"},
            binds=tuple(
                BindMountSpec(target=str(Path(root)), source=str(Path(root)))
                for root in self._mount_roots()
            ),
            ports={f"{_CONTAINER_PORT}/tcp": ("127.0.0.1", self._port_for(kind))},
            network_disabled=True,
            security_opts=tuple(security_options(kind)),
            pids_limit=self.config.pids_limit,
            memory_limit=self.config.memory_limit,
        )

    def _container_matches(
        self,
        container: Any,
        kind: HarnessKind,
        *,
        image: str,
        name: str,
        environment: dict[str, str],
    ) -> bool:
        return self._container_spec(kind, image=image, name=name, environment=environment).matches(
            container
        )

    def _docker_client(self, kind: HarnessKind | None) -> Any:
        """``kind`` names the sandbox in failures; ``None`` for work shared by every kind."""
        return docker_ops.docker_client(kind)

    def _check_prerequisites(self, kind: HarnessKind) -> None:
        """Blocking; raises what would fail the preparation, before an image
        build (up to the build timeout) or any container work."""

    def _ensure_image(self, kind: HarnessKind) -> None:
        """Blocking; builds the split image locally when it is missing."""
        docker_ops.ensure_base_image(
            self._docker_client(kind),
            kind,
            image_tag=self.config.image_tag,
            build_timeout=self.config.build_timeout,
        )

    def _resolve_build_root(self, kind: HarnessKind) -> Path:
        return docker_ops.resolve_build_root(kind)

    def _ensure_container(self, kind: HarnessKind, token: str) -> None:
        """Blocking docker-py path; always called via asyncio.to_thread."""
        client = self._docker_client(kind)
        from docker.errors import NotFound
        from docker.types import Mount

        name = self._container_name(kind)
        image = self._image(kind)
        environment = self._environment(kind, token)
        container = self._retire_drifted_container(
            client, NotFound, kind=kind, name=name, image=image, environment=environment
        )
        # Idempotent; re-running also upgrades homes after an image bump. After
        # the retiring, so the home volume never changes under sessions that
        # still run in an outdated container.
        sandbox_rtk.seed_rtk_config(
            client, Mount, kind=kind, image=image, home_volume=f"{name}-home"
        )
        self._run_container(
            client, Mount, container, kind=kind, name=name, image=image, environment=environment
        )

    def _retire_drifted_container(
        self,
        client: Any,
        not_found: type[Exception],
        *,
        kind: HarnessKind,
        name: str,
        image: str,
        environment: dict[str, str],
    ) -> Any | None:
        """Blocking; the sandbox's container when it keeps its managed
        configuration, else None, after removing one that drifted.

        Raises :class:`SandboxReplacementDeferred`, changing nothing, while the
        split in a drifted container holds sessions. Callers change the
        sandbox's volumes only after this, then :meth:`_run_container`.
        """
        try:
            container = client.containers.get(name)
        except not_found:
            return None
        container.reload()
        try:
            if container.status != "dead" and self._container_matches(
                container, kind, image=image, name=name, environment=environment
            ):
                return container
        except not_found:
            # The container's image was rebuilt and the old layer pruned:
            # docker-py resolves ``container.image`` through the image API,
            # which now 404s. That is configuration drift, not an outage.
            logger.info("sandbox %s references an image that no longer exists", name)
        require_no_sessions(container, kind, name=name, part="container")
        logger.info("recreating sandbox %s for managed configuration drift", name)
        if container.status not in {"dead", "exited"}:
            container.stop(timeout=10)
        container.remove(force=True)
        return None

    def _run_container(
        self,
        client: Any,
        mount_type: Any,
        container: Any | None,
        *,
        kind: HarnessKind,
        name: str,
        image: str,
        environment: dict[str, str],
    ) -> None:
        """Blocking; create the sandbox's container, or start the ``container``
        that :meth:`_retire_drifted_container` kept."""
        if container is None:
            self._create_container(
                client, mount_type, kind=kind, name=name, image=image, environment=environment
            )
            return

        container.reload()
        # A "restarting" container is left to Docker's restart policy; the
        # health wait below decides whether it comes back in time.
        if container.status in {"running", "restarting"}:
            return
        from docker.errors import DockerException

        try:
            container.start()
        except DockerException as exc:
            # A stopped container can become unstartable, e.g. Docker Desktop
            # restarts invalidate recorded bind-mount sources on WSL.
            logger.warning("sandbox %s failed to start; recreating it: %s", name, exc)
            container.remove(force=True)
            self._create_container(
                client, mount_type, kind=kind, name=name, image=image, environment=environment
            )

    def _create_container(
        self,
        client: Any,
        mount_type: Any,
        *,
        kind: HarnessKind,
        name: str,
        image: str,
        environment: dict[str, str],
    ) -> None:
        spec = self._container_spec(kind, image=image, name=name, environment=environment)
        client.containers.run(spec.image, **spec.to_run_kwargs(mount_type, self._bind))

    async def _wait_healthy(self, kind: HarnessKind, base_url: str) -> None:
        deadline = asyncio.get_running_loop().time() + self.config.health_timeout
        last_error: str | None = None
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            while asyncio.get_running_loop().time() < deadline:
                try:
                    response = await client.get("/v1/health")
                except httpx.HTTPError as exc:
                    last_error = str(exc)
                else:
                    if response.status_code == 200:
                        # Same contract as _endpoint_healthy: a 200 from a
                        # leftover process (or the wrong split) on the
                        # published port must not mark this kind ready.
                        reported = health_field(response.content, "kind")
                        if reported == kind.value:
                            return
                        last_error = f"health kind mismatch: {reported!r}"
                    else:
                        last_error = f"HTTP {response.status_code}"
                await asyncio.sleep(self.config.health_poll_interval)
        logger.warning(
            "split sandbox for %s did not become healthy at %s: %s",
            kind.value,
            base_url,
            last_error or "timeout",
        )
        raise DomainError(
            ErrorCode.SANDBOX_UNAVAILABLE,
            f"split sandbox for {kind.value} did not become healthy",
            details={
                "kind": kind.value,
                "reason": "health_timeout",
                "last_error": last_error or "timeout",
            },
        )

    async def shutdown(self) -> None:
        """Containers deliberately stay running; nothing to release."""
        return
