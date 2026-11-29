"""Docker mechanics for a single immutable project policy and mount set."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessMcpServer, WorkspaceGrant
from tth_types.sandbox import SandboxPolicyRevision

from talktoharnesses.domain.errors import SandboxReplacementDeferred
from talktoharnesses.gateway.credentials import (
    CredentialVault,
    MissingLogin,
    UnsupportedCredential,
    atomic_json,
)
from talktoharnesses.gateway.routes import GATEWAY_HOST, GATEWAY_PORT
from talktoharnesses.remote import custom_images, docker_ops, sandbox_auth, sandbox_rtk
from talktoharnesses.remote.host_paths import HostPaths
from talktoharnesses.remote.mcp_relay import ROUTES_FILE, ensure_mcp_relay, register_mcp_servers
from talktoharnesses.remote.mount_plan import MountPlan, resolve_workspace_paths
from talktoharnesses.remote.sandbox import (
    SPLIT_ADAPTER_FACTORY_ENV,
    HostCredentials,
    SandboxConfig,
    SandboxManager,
    SandboxStore,
    SplitEndpoint,
    security_options,
)
from talktoharnesses.remote.sandbox_paths import git_directories
from talktoharnesses.remote.sandbox_sessions import require_no_sessions
from talktoharnesses.remote.sandbox_workspace import TOOLCHAIN_ENV
from talktoharnesses.remote.scope_layout import SCOPE_LABEL, ScopeLayout
from talktoharnesses.remote.service_relay import ensure_service_relay

GATEWAY_IMAGE = "tth-policy-gateway"
# The gateway's proxy for its sandbox, which reaches it as GATEWAY_HOST.
_GATEWAY_PROXY = f"http://{GATEWAY_HOST}:{GATEWAY_PORT}"
CA_MOUNT_PATHS = ("/etc/tth/ca.pem", "/etc/ssl/certs/ca-certificates.crt")

# What a gateway image can serve beyond the policy fields every gateway reads
# (deploy/gateway.Dockerfile sets it). Images are only built when missing, so
# one built before local services would refuse such a policy's configuration,
# and one built before denied-path records would ignore TTH_GATEWAY_LOG_DENIED_PATHS.
GATEWAY_FEATURES_LABEL = "io.talktoharnesses.gateway-features"
LOCAL_SERVICES_FEATURE = "local-services"
DENIED_PATHS_FEATURE = "denied-paths"
# Claude Code 2.1.322 keeps the host's MCP server logins next to its own in
# ~/.claude/.credentials.json. A gateway built before the vault left them out
# refuses the whole file on every request, with nothing but a provider error
# in the turn. The file can gain them at any time, so every Claude Code sandbox
# that runs on a login file needs this feature.
CLAUDE_LOGIN_ENTRY_FEATURE = "claude-login-entry"
# The kinds every gateway image serves. A gateway parses its configuration
# strictly, so one built before a later kind refuses a sandbox of that kind;
# a later kind's image feature is kind_feature(kind).
_ORIGINAL_GATEWAY_KINDS = frozenset(
    {
        HarnessKind.GROK,
        HarnessKind.CURSOR,
        HarnessKind.CODEX,
        HarnessKind.CLAUDE,
        HarnessKind.OPENCODE,
        HarnessKind.PRIME_AGENT,
        HarnessKind.MUSE,
    }
)

# Policy fields the gateway never reads, left out of its configuration.
_UNREAD_POLICY_FIELDS = {"image_dockerfile", "providers", "companion_repositories"}


def kind_feature(kind: HarnessKind) -> str | None:
    """The gateway feature a sandbox of ``kind`` needs, None for the first kinds."""
    return None if kind in _ORIGINAL_GATEWAY_KINDS else f"kind-{kind.value}"


class SandboxMounts(BaseModel):
    """Daemon bind identities recorded only when we create the container.

    Docker Desktop can replace host paths with opaque VM paths. Keep that
    translation in private host state so reuse still checks exact sources.
    ``requested`` holds the sources the proxy asked for, so a changed host path
    map (``TTH_HOST_PATH_MAP`` or the detected mounts) recreates the container.
    """

    container_id: str
    sources: dict[str, str]
    requested: dict[str, str] = {}

    @classmethod
    def inspect(cls, container: Any) -> SandboxMounts:
        return cls(
            container_id=container.id,
            sources={
                mount["Destination"]: mount["Source"]
                for mount in container.attrs["Mounts"]
                if mount["Type"] == "bind"
            },
        )


@dataclass(frozen=True)
class _Prerequisites:
    """What :meth:`IsolatedSandbox._check_prerequisites` found, for the container step."""

    credentials: HostCredentials
    gateway_network: str
    gateway_ports: dict[str, tuple[str, None]]


class IsolatedSandbox(SandboxManager):
    def __init__(
        self,
        config: SandboxConfig,
        *,
        store: SandboxStore | None,
        revision: SandboxPolicyRevision,
        name: str,
        mount_plan: MountPlan,
        state_root: Path,
        host_paths: HostPaths | None = None,
    ) -> None:
        super().__init__(config, store=store, host_paths=host_paths)
        self.revision = revision
        self.name = name
        self.mount_plan = mount_plan
        self.layout = ScopeLayout(name, state_root)
        self.state = self.layout.state
        # Where the proxy reaches the gateway, once it runs (see _gateway_address).
        self.gateway_address = ("127.0.0.1", 0)
        self.gateway_image = f"{GATEWAY_IMAGE}:{config.image_tag}"
        # The image each kind's split container runs: its base image, or the
        # image derived from it by the policy's Dockerfile text.
        self._split_images: dict[HarnessKind, str] = {}
        self._users: set[object] = set()
        # Checked before the image build, consumed by _ensure_container.
        self._prerequisites: dict[HarnessKind, _Prerequisites] = {}

    def acquire(self, user: object) -> None:
        """Mark the scope in use by ``user`` until :meth:`release`."""
        self._users.add(user)
        self.layout.touch()

    def release(self, user: object) -> None:
        self._users.discard(user)
        self.layout.touch()

    @property
    def in_use(self) -> bool:
        return bool(self._users) or any(not task.done() for task in self._prepare_tasks.values())

    def _container_name(self, kind: HarnessKind) -> str:
        return self.name

    async def running_endpoint(
        self, kind: HarnessKind, *, require_ready: bool = True
    ) -> SplitEndpoint | None:
        """The ready endpoint, unless the proxy no longer reaches the gateway there.

        A record made under another ``TTH_GATEWAY_NETWORK`` (the proxy moved into
        a container, or out of one) names an address this process cannot reach;
        the next preparation moves the gateway.
        """
        endpoint = await super().running_endpoint(kind, require_ready=require_ready)
        if (
            endpoint is not None
            and urlsplit(endpoint.base_url).hostname == self._gateway_host()
            and await asyncio.to_thread(self._resume_relays)
        ):
            return endpoint
        return None

    def _resume_relays(self) -> bool:
        """Blocking; whether the scope's gateway runs, serving the policy's local
        services and the sessions' MCP routes from this process while it does.

        A proxy restarted under a running sandbox reattaches without preparing
        it, and its gateway still forwards the services and the MCP servers of
        the turns in flight here. The relays start only under the scope lock,
        so a reaper or stop removing the scope cannot interleave; while another
        holds it, a preparation (which starts the relays itself, also when it
        defers the sandbox's replacement) or a removal is underway, and this
        does not wait for it.
        """
        with self.layout.locked(wait=False) as held:
            if not self._container_running(self.layout.gateway):
                return False
            if held and self.state.is_dir():
                self._serve_relays()
        return True

    def _serve_relays(self) -> None:
        """Blocking; serve the sessions' MCP routes and the policy's local
        services from this process. Callers hold the scope lock.

        Sessions configured by an earlier proxy process keep their gateway MCP
        URLs, so their routes are served again.
        """
        if (self.state / ROUTES_FILE).exists():
            ensure_mcp_relay(self.state)
        ensure_service_relay(self.state, self.revision)

    @contextlib.contextmanager
    def _serving_sessions_that_stay(self) -> Iterator[None]:
        """Serve the relays when the preparation in the block defers the
        sandbox's replacement.

        Its sessions keep running, and a reattach that found the scope lock
        held left their relays to this preparation, which now ends before it
        starts them.
        """
        try:
            yield
        except SandboxReplacementDeferred:
            self._serve_relays()
            raise

    async def split_mcp_servers(
        self, servers: tuple[HarnessMcpServer, ...]
    ) -> tuple[HarnessMcpServer, ...]:
        """Replace ``servers`` with gateway URLs the host relay resolves to them.

        Call after the sandbox is prepared: registration needs its identity seed.
        """
        if not servers:
            return servers
        seed = json.loads((self.state / "identity.json").read_text())["seed"]
        virtual = await asyncio.to_thread(register_mcp_servers, self.state, seed, servers)
        await asyncio.to_thread(ensure_mcp_relay, self.state)
        return virtual

    def _image(self, kind: HarnessKind) -> str:
        return docker_ops.base_image(kind, self.config.image_tag)

    def _ensure_image(self, kind: HarnessKind) -> None:
        """Blocking; also builds the policy's derived image, before the scope lock is taken.

        A derived build can take up to the build timeout, and the scope lock
        would hold up the reaper and closes of this scope that long. Under the
        lock, :meth:`_split_image` then finds the image built.
        """
        super()._ensure_image(kind)
        # Existing images are never rebuilt, so one built before the kind's
        # command guard hook would run here without it.
        docker_ops.require_command_guard_hook(self._docker_client(kind), kind, self._image(kind))
        if self.revision.policy.image_dockerfile is not None:
            self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self._split_image(self._docker_client(kind), kind):
                pass

    def _container_image(self, kind: HarnessKind) -> str:
        return self._split_images.get(kind, self._image(kind))

    def _split_image(
        self, client: Any, kind: HarnessKind
    ) -> contextlib.AbstractContextManager[str]:
        """Blocking; the image the split runs, held until its container exists.

        Without Dockerfile text in the policy that is the base image, which
        :meth:`_ensure_image` has already ensured.
        """
        dockerfile = self.revision.policy.image_dockerfile
        base_image = self._image(kind)
        if dockerfile is None:
            return contextlib.nullcontext(base_image)
        # Written first, so garbage collection keeps the image once it exists.
        atomic_json(
            self.layout.image_file, custom_images.image_record(kind, base_image, dockerfile)
        )
        return custom_images.ensure_derived_image(
            client,
            kind,
            base_tag=base_image,
            dockerfile=dockerfile,
            state_root=self.layout.state_root,
            timeout=self.config.build_timeout,
        )

    async def workspace_grant(self, paths: tuple[str, ...], *, git: bool) -> WorkspaceGrant:
        """What a session on ``paths``, the working directory first, may do
        here: write what :meth:`MountPlan.grant` admits, with the Git
        directories of their checkouts only when ``git``, since finding them
        asks Git; and open network connections, since this scope's gateway
        decides what leaves the sandbox."""
        lookup = git_directories if git else None

        def grant() -> WorkspaceGrant:
            writes = self.mount_plan.grant(resolve_workspace_paths(paths), lookup)
            return writes.model_copy(update={"network": True})

        return await asyncio.to_thread(grant)

    def _mount_roots(self) -> tuple[str, ...]:
        return tuple(m.destination for m in self.mount_plan.mounts)

    def _setup_writable(self, working_directory: str) -> bool:
        # A read-only dependency or a companion's checkout is bound read-only.
        return self.mount_plan.is_writable(Path(working_directory))

    def _port_for(self, kind: HarnessKind) -> int:
        return self.gateway_address[1]

    def _base_url(self, kind: HarnessKind) -> str:
        host, port = self.gateway_address
        return f"http://{host}:{port}/split"

    def _gateway_placement(
        self, client: Any, kind: HarnessKind
    ) -> tuple[str, dict[str, tuple[str, None]]]:
        """Blocking; the network the gateway joins besides the scope's own, and
        the ports it publishes.

        A proxy sharing ``TTH_GATEWAY_NETWORK`` with the gateways reaches them
        by name, so nothing is published; otherwise the gateway publishes its
        port on the host's loopback.
        """
        from docker.errors import NotFound

        name = self.config.gateway_network
        if not name:
            return "bridge", {f"{GATEWAY_PORT}/tcp": ("127.0.0.1", None)}
        try:
            client.networks.get(name)
        except NotFound:
            raise DomainError(
                ErrorCode.SANDBOX_UNAVAILABLE,
                f"TTH_GATEWAY_NETWORK names the Docker network {name!r}, which does not exist",
                details={"kind": kind.value, "reason": "gateway_network_missing"},
            ) from None
        return name, {}

    def _gateway_host(self) -> str:
        """The host this process reaches the scope's gateway on (see _gateway_address)."""
        return self.layout.gateway if self.config.gateway_network else "127.0.0.1"

    def _gateway_address(self, gateway: Any) -> tuple[str, int]:
        """Where the proxy reaches the running ``gateway``: its published loopback
        port, else its name on the shared network, whose DNS resolves it."""
        published = gateway.attrs["NetworkSettings"]["Ports"].get(f"{GATEWAY_PORT}/tcp")
        if published:
            return "127.0.0.1", int(published[0]["HostPort"])
        return self.layout.gateway, GATEWAY_PORT

    def _ensure_gateway_image(
        self, client: Any, kind: HarnessKind, auth_file: str | None = None
    ) -> None:
        from docker.errors import ImageNotFound

        try:
            client.images.get(self.gateway_image)
        except ImageNotFound:
            docker_ops.run_image_build(
                [
                    docker_ops.ensure_docker_cli_available(kind),
                    "build",
                    "-f",
                    "deploy/gateway.Dockerfile",
                    "-t",
                    self.gateway_image,
                    "--label",
                    f"{custom_images.IMAGE_ROLE_LABEL}=gateway",
                    "--build-arg",
                    f"UID={os.getuid()}",
                    "--build-arg",
                    f"GID={os.getgid()}",
                    ".",
                ],
                kind=kind,
                image=self.gateway_image,
                cwd=Path(__file__).resolve().parents[3],
                timeout=self.config.build_timeout,
            )
        required = [
            feature
            for feature, wanted in (
                (LOCAL_SERVICES_FEATURE, bool(self.revision.policy.local_services)),
                (DENIED_PATHS_FEATURE, self.config.log_denied_paths),
            )
            if wanted
        ]
        if (feature := kind_feature(kind)) is not None:
            required.append(feature)
        if kind is HarnessKind.CLAUDE and auth_file is not None:
            required.append(CLAUDE_LOGIN_ENTRY_FEATURE)
        if required:
            labels: dict[str, str] = (
                client.images.get(self.gateway_image).attrs["Config"].get("Labels") or {}
            )
            offered = labels.get(GATEWAY_FEATURES_LABEL, "").split(",")
            if missing := [feature for feature in required if feature not in offered]:
                raise DomainError(
                    ErrorCode.SANDBOX_UNAVAILABLE,
                    f"{self.gateway_image} predates {', '.join(missing)}; rebuild it",
                    details={"kind": kind.value, "reason": "gateway_outdated"},
                )

    def _service_names(self) -> list[str]:
        return [service.name for service in self.revision.policy.local_services]

    def _credentials(self, kind: HarnessKind) -> HostCredentials:
        """Blocking; the kind's credential sources, or the reason it has none."""
        credentials = self.config.host_credentials(kind, os.environ)
        problem = credentials.problem()
        if problem is not None:
            raise problem
        return credentials

    def _check_prerequisites(self, kind: HarnessKind) -> None:
        """Blocking; before any image build or container work, a kind without a
        usable credential, a bind source the daemon cannot reach (the state
        directory, the login, a project or read-only root), and a missing
        gateway network fail first."""
        credentials = self._credentials(kind)
        self._daemon_path(self.state)
        if credentials.auth_file:
            self._daemon_path(Path(credentials.auth_file).resolve().parent)
        self._requested_sources()
        network, ports = self._gateway_placement(self._docker_client(kind), kind)
        self._prerequisites[kind] = _Prerequisites(credentials, network, ports)

    def _checked_prerequisites(self, kind: HarnessKind) -> _Prerequisites:
        """Blocking; what :meth:`_check_prerequisites` found, checking now when it
        did not run. The login is checked again: an image build may have taken
        minutes, and a login gone since must fail as such."""
        checked = self._prerequisites.pop(kind, None)
        if checked is None:
            self._check_prerequisites(kind)
            checked = self._prerequisites.pop(kind)
        elif (problem := checked.credentials.problem()) is not None:
            raise problem
        return checked

    def _ensure_container(self, kind: HarnessKind, token: str) -> None:
        from docker.errors import NotFound
        from docker.types import Mount

        prerequisites = self._checked_prerequisites(kind)
        credentials = prerequisites.credentials
        auth_file, keys = credentials.auth_file, credentials.api_keys
        adapter_factory = self.config.split_adapter_factory(kind, os.environ)
        with self.layout.locked(), self._serving_sessions_that_stay():
            self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
            client = self._docker_client(kind)
            self._ensure_gateway_image(client, kind, auth_file)
            identity_path = self.state / "identity.json"
            if not identity_path.exists():
                atomic_json(
                    identity_path,
                    {"seed": secrets.token_hex(32), "split_token": secrets.token_urlsafe(32)},
                )
            identity = json.loads(identity_path.read_text())
            vault = CredentialVault(
                kind=kind,
                seed=identity["seed"],
                auth_file=Path(auth_file) if auth_file else None,
                api_keys=keys,
            )
            try:
                virtual_env, virtual_auth = vault.snapshot()
            except MissingLogin as exc:
                # The file is there, the kind's login in it is not: the fix is
                # the one for a host that never signed in.
                raise credentials.missing() from exc
            except (OSError, ValueError, UnsupportedCredential) as exc:
                raise DomainError(
                    ErrorCode.CREDENTIAL_PROXY_UNSUPPORTED,
                    "The configured login cannot be proxied safely.",
                ) from exc
            network_name = self.layout.network
            try:
                network = client.networks.get(network_name)
            except NotFound:
                network = client.networks.create(
                    network_name,
                    driver="bridge",
                    internal=True,
                    options={
                        "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
                        "com.docker.network.bridge.gateway_mode_ipv6": "isolated",
                    },
                    labels={SCOPE_LABEL: self.name},
                )
            network.reload()
            if not network.attrs.get("Internal") or any(
                network.attrs.get("Options", {}).get(
                    "com.docker.network.bridge.gateway_mode_" + version
                )
                != "isolated"
                for version in ("ipv4", "ipv6")
            ):
                raise DomainError(
                    ErrorCode.SANDBOX_POLICY_DENIED, "Sandbox network is not internal."
                )
            ca_file = self.state / "ca" / "mitmproxy-ca-cert.pem"
            if not ca_file.exists():
                client.containers.run(
                    self.gateway_image,
                    entrypoint=["python", "-c"],
                    command=[
                        "from mitmproxy.certs import CertStore; "
                        "CertStore.from_store('/state/ca', 'mitmproxy', 2048)"
                    ],
                    mounts=[self._bind(Mount, "/state", self.state)],
                    network_disabled=True,
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                    remove=True,
                )
            certificate = self.state / "ca-public.pem"
            shutil.copyfile(ca_file, certificate)
            certificate.chmod(0o644)
            with self._split_image(client, kind) as image:
                # The split reaches local services directly at the gateway's
                # alias; through the proxy, the gateway would deny them.
                no_proxy = ",".join(("localhost", "127.0.0.1", "::1", *self._service_names()))
                environment = {
                    **TOOLCHAIN_ENV,
                    **virtual_env,
                    "TTH_SPLIT_TOKEN": identity["split_token"],
                    "HTTPS_PROXY": _GATEWAY_PROXY,
                    "https_proxy": _GATEWAY_PROXY,
                    "NO_PROXY": no_proxy,
                    "no_proxy": no_proxy,
                    "NODE_USE_ENV_PROXY": "1",
                    "NODE_EXTRA_CA_CERTS": "/etc/tth/ca.pem",
                    "npm_config_proxy": _GATEWAY_PROXY,
                    "npm_config_https_proxy": _GATEWAY_PROXY,
                    "npm_config_cafile": "/etc/tth/ca.pem",
                    "SSL_CERT_FILE": "/etc/tth/ca.pem",
                    "REQUESTS_CA_BUNDLE": "/etc/tth/ca.pem",
                    "UV_NATIVE_TLS": "true",
                    "OTEL_SDK_DISABLED": "true",
                    "NODE_NO_WARNINGS": "1",
                    "TTH_COMMAND_CHECK_URL": f"{_GATEWAY_PROXY}/__tth/command-check",
                }
                if adapter_factory:
                    environment[SPLIT_ADAPTER_FACTORY_ENV] = adapter_factory
                # Before the home volume is seeded from the new image: never
                # under sessions that still run on the old one.
                container = self._retire_drifted_container(
                    client,
                    NotFound,
                    kind=kind,
                    name=self.name,
                    image=image,
                    environment=environment,
                )
                if virtual_auth is not None:
                    virtual_file = self.state / "virtual-auth.json"
                    atomic_json(virtual_file, virtual_auth)
                    sandbox_auth.seed_auth_file(
                        client,
                        Mount,
                        kind=kind,
                        auth_file=str(virtual_file),
                        image=image,
                        home_volume=self.layout.home_volume,
                        daemon_source=self._daemon_path(virtual_file),
                    )
                sandbox_rtk.seed_rtk_config(
                    client, Mount, kind=kind, image=image, home_volume=self.layout.home_volume
                )
                self._run_container(
                    client,
                    Mount,
                    container,
                    kind=kind,
                    name=self.name,
                    image=image,
                    environment=environment,
                )
                self._split_images[kind] = image
            sandbox = client.containers.get(self.name)
            sandbox.reload()
            address = sandbox.attrs["NetworkSettings"]["Networks"][network_name]["IPAddress"]
            gateway_binds: dict[str, Path] = {"/state": self.state}
            gateway_auth = None
            source = None
            if auth_file:
                source = Path(auth_file).resolve(strict=True)
                gateway_binds["/credentials"] = source.parent
                gateway_auth = "/credentials/" + source.name
            gateway_mounts = [
                self._bind(Mount, target, bound) for target, bound in gateway_binds.items()
            ]
            gateway_config = {
                # Only what the gateway reads: older gateway images reject
                # fields they predate, such as the companion repositories or
                # a later provider in the list.
                "revision": self.revision.model_dump(
                    mode="json", exclude={"policy": _UNREAD_POLICY_FIELDS}
                ),
                "kind": kind.value,
                "seed": identity["seed"],
                "control_token": token,
                "split_token": identity["split_token"],
                "split_address": address,
                "auth_file": gateway_auth,
                "auth_source": str(source) if source is not None else None,
                # A changed host path map moves the binds, so the gateway is recreated.
                "mount_sources": {
                    target: self._daemon_path(bound) for target, bound in gateway_binds.items()
                },
                "api_keys": keys,
            }
            if self.config.log_denied_paths:
                # Only when set, so existing gateways keep their configuration.
                gateway_config["log_denied_paths"] = True
            config_path = self.layout.config_file
            config_changed = (
                not config_path.exists() or json.loads(config_path.read_text()) != gateway_config
            )
            gateway_name = self.layout.gateway
            gateway_network = prerequisites.gateway_network
            gateway_ports = prerequisites.gateway_ports
            try:
                gateway = client.containers.get(gateway_name)
                # Compare the recorded image id: after a rebuild the old image
                # is gone, and resolving it would raise NotFound for a gateway
                # that still exists. The gateway keeps no state of its own, so
                # a stopped one is recreated rather than restarted: a Docker
                # Desktop restart can leave its bind-mount sources invalid.
                if gateway.status == "running" and (
                    config_changed
                    or gateway.attrs["Image"] != client.images.get(self.gateway_image).id
                    or gateway_network not in gateway.attrs["NetworkSettings"]["Networks"]
                ):
                    # Every stream between the proxy and the split runs
                    # through the gateway: replacing it would end the turns
                    # of the sessions the split still holds.
                    require_no_sessions(sandbox, kind, name=self.name, part="gateway")
                    gateway.remove(force=True)
                    gateway = None
                elif gateway.status != "running":
                    gateway.remove(force=True)
                    gateway = None
            except NotFound:
                gateway = None
            # Only mark the desired configuration after the old gateway has
            # been removed. A failed removal must remain retryable.
            atomic_json(config_path, gateway_config)
            if gateway is None:
                gateway = client.containers.create(
                    self.gateway_image,
                    name=gateway_name,
                    mounts=gateway_mounts,
                    network=gateway_network,
                    ports=gateway_ports,
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                    # Docker already sets net.ipv4.ip_unprivileged_port_start=0,
                    # so the gateway listens on a service's privileged port
                    # without capabilities.
                    sysctls={"net.ipv4.ip_forward": "0", "net.ipv6.conf.all.forwarding": "0"},
                    mem_limit="512m",
                    pids_limit=128,
                    restart_policy={"Name": "unless-stopped"},
                    labels={SCOPE_LABEL: self.name},
                )
            gateway.reload()
            if network_name not in gateway.attrs["NetworkSettings"]["Networks"]:
                # The split resolves each local service's name to the gateway
                # through the network's DNS.
                network.connect(gateway, aliases=[GATEWAY_HOST, *self._service_names()])
            if gateway.status != "running":
                gateway.start()
            gateway.reload()
            self.gateway_address = self._gateway_address(gateway)
            self._serve_relays()

    def _container_matches(
        self,
        container: Any,
        kind: HarnessKind,
        *,
        image: str,
        name: str,
        environment: dict[str, str],
    ) -> bool:
        attrs = container.attrs
        actual_env = docker_ops.image_environment(attrs["Config"])
        mounts = {mount["Destination"]: mount for mount in attrs.get("Mounts", [])}
        expected_paths = {
            *self._mount_roots(),
            "/home/agent",
            "/data",
            *CA_MOUNT_PATHS,
        }
        return (
            image in (container.image.tags or [])
            and self._mounts_match(container)
            and set(mounts) == expected_paths
            and all(actual_env.get(key) == value for key, value in environment.items())
            and set(attrs["NetworkSettings"]["Networks"]) == {self.layout.network}
            and set(attrs["HostConfig"].get("CapDrop", [])) == {"ALL"}
            and set(attrs["HostConfig"].get("SecurityOpt", [])) == set(security_options(kind))
            and attrs["HostConfig"].get("PidsLimit") == self.config.pids_limit
            and attrs["HostConfig"].get("Memory") == self.config.memory_limit
            and attrs["HostConfig"].get("Dns") == ["127.0.0.1"]
            and not attrs["HostConfig"].get("PortBindings")
            and all(
                mounts[m.destination]["Type"] == "bind"
                and mounts[m.destination]["RW"] == (not m.read_only)
                for m in self.mount_plan.mounts
            )
            and mounts["/home/agent"].get("Name") == self.layout.home_volume
            and mounts["/data"].get("Name") == self.layout.data_volume
            and all(
                mounts[target]["Type"] == "bind" and not mounts[target]["RW"]
                for target in CA_MOUNT_PATHS
            )
        )

    def _mounts_match(self, container: Any) -> bool:
        """Blocking; ``container`` has the binds recorded at its creation, and
        those are the sources the current host path map asks for."""
        recorded_file = self.layout.mounts_file
        if not recorded_file.exists():
            return False
        recorded = SandboxMounts.model_validate_json(recorded_file.read_text())
        inspected = SandboxMounts.inspect(container)
        return (
            recorded.container_id == inspected.container_id
            and recorded.sources == inspected.sources
            and recorded.requested == self._requested_sources()
        )

    def _split_binds(self) -> dict[str, tuple[Path | str, bool]]:
        """The split container's binds: target, the proxy's source, read-only."""
        certificate = self.state / "ca-public.pem"
        # In the plan's order, parents before the binds inside them (see
        # MountPlan), then the certificate files, which contain nothing.
        return {
            # Identical container paths: harness configs and git worktrees
            # embed absolute host paths.
            **{m.destination: (m.destination, m.read_only) for m in self.mount_plan.mounts},
            **{target: (certificate, True) for target in CA_MOUNT_PATHS},
        }

    def _requested_sources(self) -> dict[str, str]:
        """Blocking on first use; the daemon source of each split bind."""
        return {
            target: self._daemon_path(source) for target, (source, _) in self._split_binds().items()
        }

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
        mounts = [
            mount_type(target="/home/agent", source=self.layout.home_volume, type="volume"),
            mount_type(target="/data", source=self.layout.data_volume, type="volume"),
            *(
                self._bind(mount_type, target, source, read_only=read_only)
                for target, (source, read_only) in self._split_binds().items()
            ),
        ]
        container = client.containers.run(
            image,
            name=name,
            detach=True,
            init=True,
            mounts=mounts,
            environment=environment,
            network=self.layout.network,
            dns=["127.0.0.1"],
            cap_drop=["ALL"],
            security_opt=security_options(kind),
            pids_limit=self.config.pids_limit,
            mem_limit=self.config.memory_limit,
            restart_policy={"Name": "unless-stopped"},
            labels={SCOPE_LABEL: name},
        )
        container.reload()
        recorded = SandboxMounts.inspect(container).model_copy(
            update={"requested": self._requested_sources()}
        )
        atomic_json(self.layout.mounts_file, recorded.model_dump())
