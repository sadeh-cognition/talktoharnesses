"""Typed container specification for creating and matching split sandboxes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from talktoharnesses.remote import docker_ops


@dataclass(frozen=True, slots=True)
class BindMountSpec:
    target: str
    source: str
    read_only: bool = False


@dataclass(frozen=True, slots=True)
class DisabledNetwork:
    """Container runs with networking disabled (``network_disabled=True``)."""


@dataclass(frozen=True, slots=True)
class AttachedNetwork:
    """Container attaches to an isolated Docker network with optional DNS."""

    name: str
    dns: tuple[str, ...] = ()


ContainerNetwork = DisabledNetwork | AttachedNetwork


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
    network: ContainerNetwork = DisabledNetwork()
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
        match self.network:
            case DisabledNetwork():
                kwargs["network_disabled"] = True
            case AttachedNetwork(name=network_name, dns=dns):
                kwargs["network"] = network_name
                if dns:
                    kwargs["dns"] = list(dns)
        if self.labels is not None:
            kwargs["labels"] = dict(self.labels)
        return kwargs

    def matches(self, container: Any) -> bool:
        tags = list(getattr(container.image, "tags", []) or [])
        if self.image not in tags:
            return False
        attrs: dict[str, Any] = container.attrs
        config = attrs.get("Config") or {}
        actual_env = docker_ops.image_environment(config)
        if self.checked_env_keys is not None:
            if any(
                actual_env.get(key) != self.environment.get(key) for key in self.checked_env_keys
            ):
                return False
        elif any(actual_env.get(key) != value for key, value in self.environment.items()):
            return False

        if self.labels is not None:
            actual_labels = config.get("Labels") or {}
            if any(actual_labels.get(key) != value for key, value in self.labels.items()):
                return False

        host_config: dict[str, Any] = attrs.get("HostConfig") or {}
        if set(host_config.get("CapDrop") or []) != {"ALL"}:
            return False
        if set(host_config.get("SecurityOpt") or []) != set(self.security_opts):
            return False
        if host_config.get("PidsLimit") != self.pids_limit:
            return False
        if host_config.get("Memory") != self.memory_limit:
            return False

        if self.ports is not None:
            port_bindings = host_config.get("PortBindings") or {}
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

        match self.network:
            case DisabledNetwork():
                extra_hosts = cast("list[str]", host_config.get("ExtraHosts") or [])
                if extra_hosts or host_config.get("NetworkMode") != "none":
                    return False
            case AttachedNetwork(name=network_name, dns=dns):
                networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
                if set(networks) != {network_name}:
                    return False
                if dns and host_config.get("Dns") != list(dns):
                    return False

        actual_mounts = {mount.get("Destination"): mount for mount in (attrs.get("Mounts") or [])}
        expected_targets = {*self.volumes, *(bind.target for bind in self.binds)}
        if self.exact_mounts and set(actual_mounts) != expected_targets:
            return False
        for target, volume_name in self.volumes.items():
            mount = actual_mounts.get(target)
            if mount is None or mount.get("Name") != volume_name or mount.get("Type") != "volume":
                return False
        for bind in self.binds:
            mount = actual_mounts.get(bind.target)
            if mount is None or mount.get("Type") != "bind":
                return False
            if self.check_bind_rw and mount.get("RW") != (not bind.read_only):
                return False
        return True
