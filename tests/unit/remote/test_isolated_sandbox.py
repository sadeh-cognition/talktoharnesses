import contextlib
import fcntl
import json
import subprocess
from collections.abc import Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, PropertyMock
from uuid import uuid4

import pytest
from docker.errors import APIError, ImageNotFound, NotFound
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.public_messages import public_message
from tth_types.sandbox import LocalService, SandboxPolicy, SandboxPolicyRef, SandboxPolicyRevision
from tth_types.split_api import SplitHealth

from talktoharnesses.domain.errors import SandboxReplacementDeferred
from talktoharnesses.gateway.credentials import MissingLogin
from talktoharnesses.gateway.server import GatewayConfig
from talktoharnesses.remote import custom_images, docker_ops
from talktoharnesses.remote.host_paths import HostPathMap, HostPaths
from talktoharnesses.remote.isolated_sandbox import (
    CLAUDE_LOGIN_ENTRY_FEATURE,
    DENIED_PATHS_FEATURE,
    GATEWAY_FEATURES_LABEL,
    LOCAL_SERVICES_FEATURE,
    IsolatedSandbox,
    kind_feature,
)
from talktoharnesses.remote.mount_plan import MountPlan
from talktoharnesses.remote.sandbox import (
    SandboxConfig,
    SandboxManager,
    SplitEndpoint,
    WorkspaceSetupOutcome,
    credentialed_kinds,
)


@pytest.mark.parametrize(
    "failure",
    [
        "none",
        "companion",
        "attachment",
        "replacement",
        "credentials",
        "stopped_gateway",
        "custom_image",
        "gateway_network",
        "host_paths",
        "denied_paths",
        "local_services",
        "live_sessions",
    ],
)
def test_launch_keeps_secrets_and_public_network_outside_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    dependency = tmp_path / "dependency"
    dependency.mkdir()
    auth = tmp_path / "auth.json"
    auth.write_text('{"tokens":{"access_token":"real-secret"}}')
    revision = SandboxPolicyRevision(
        ref=SandboxPolicyRef(id=uuid4(), revision=1),
        policy=SandboxPolicy(
            project_root=str(root),
            read_only_roots=(str(dependency),),
            image_dockerfile="USER root\nRUN true" if failure == "custom_image" else None,
            # Older gateway images predate the field, which the gateway never reads.
            companion_repositories=(str(tmp_path / "sdk"),) if failure == "none" else (),
            local_services=(
                LocalService(name="pg", host="localhost", port=5433),
                LocalService(name="mail", host="127.0.0.1", port=25),
            )
            if failure == "local_services"
            else (),
        ),
    )
    writable = (str(root),)
    companions: tuple[str, ...] = ()
    companion = tmp_path / "sdk"
    git_directory, nested = companion / ".git", companion / "run"
    if failure == "companion":
        git_directory.mkdir(parents=True)
        nested.mkdir()
        writable += (str(git_directory), str(nested))
        companions = (str(companion),)
    manager = IsolatedSandbox(
        SandboxConfig(
            auth_files={HarnessKind.CODEX: str(auth)},
            gateway_network="tth-proxy" if failure == "gateway_network" else None,
            log_denied_paths=failure == "denied_paths",
        ),
        store=None,
        revision=revision,
        name="scope",
        mount_plan=MountPlan.for_roots(writable, revision.policy.read_only_roots, companions),
        state_root=tmp_path / "private",
        # A proxy in a container: the daemon binds its paths from elsewhere.
        host_paths=HostPaths(
            HostPathMap.from_mapping({str(tmp_path): "/vm/bind"}), client_factory=Mock()
        )
        if failure == "host_paths"
        else None,
    )
    client: Any = Mock()
    client.images.get.return_value.attrs = {
        "Config": {
            "Labels": {
                GATEWAY_FEATURES_LABEL: f"{LOCAL_SERVICES_FEATURE},{DENIED_PATHS_FEATURE},"
                "kind-antigravity"
            }
        }
    }
    network: Any = Mock()
    network.attrs = {
        "Internal": True,
        "Options": {
            "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
            "com.docker.network.bridge.gateway_mode_ipv6": "isolated",
        },
    }
    client.networks.get.return_value = network
    containers: dict[str, Any] = {}
    runs: list[dict[str, Any]] = []
    gateways: list[dict[str, Any]] = []
    created: list[Any] = []

    def get(name: str) -> Any:
        if name not in containers:
            raise NotFound(name)
        return containers[name]

    def run(image: str, **kwargs: Any) -> Any:
        runs.append({"image": image, **kwargs})
        if image == manager.gateway_image:
            ca = manager.state / "ca" / "mitmproxy-ca-cert.pem"
            ca.parent.mkdir()
            ca.write_text("public-certificate")
        elif kwargs.get("name") == manager.name:
            container: Any = Mock()
            container.id = "sandbox-container"
            container.status = "running"
            container.image.tags = [image]
            container.attrs = {
                "Config": {
                    "Env": [f"{key}={value}" for key, value in kwargs["environment"].items()],
                    "Labels": dict(kwargs.get("labels", {})),
                },
                "Mounts": [
                    {
                        "Destination": mount["Target"],
                        "Source": "/daemon" + mount["Source"]
                        if mount["Type"] == "bind"
                        else mount["Source"],
                        "Type": mount["Type"],
                        "RW": not mount.get("ReadOnly", False),
                        "Name": mount["Source"],
                    }
                    for mount in kwargs["mounts"]
                ],
                "NetworkSettings": {"Networks": {"scope-network": {"IPAddress": "172.20.0.2"}}},
                "HostConfig": {
                    "CapDrop": kwargs["cap_drop"],
                    "SecurityOpt": kwargs["security_opt"],
                    "PidsLimit": kwargs["pids_limit"],
                    "Memory": kwargs["mem_limit"],
                    "Dns": kwargs["dns"],
                },
            }
            containers[manager.name] = container
            return container
        return b""

    def create(image: str, **kwargs: Any) -> Any:
        gateways.append(kwargs)
        container: Any = Mock()
        container.status = "created"
        # Resolving a container's image fails once a rebuild removed it; the
        # recorded id remains readable.
        type(container).image = PropertyMock(side_effect=ImageNotFound("removed"))
        container.attrs = {
            "Image": client.images.get.return_value.id,
            "NetworkSettings": {
                "Networks": {kwargs["network"]: dict[str, object]()},
                "Ports": {"8080/tcp": [{"HostPort": "19234"}]}
                if kwargs["ports"]
                else dict[str, object](),
            },
        }
        container.start.side_effect = lambda: setattr(container, "status", "running")
        created.append(container)
        containers[manager.name + "-gateway"] = container
        return container

    client.containers.get.side_effect = get
    client.containers.run.side_effect = run
    client.containers.create.side_effect = create

    def connect(container: Any, *, aliases: list[str]) -> None:
        if failure == "attachment" and network.connect.call_count == 1:
            raise RuntimeError("network attachment failed")
        container.attrs["NetworkSettings"]["Networks"]["scope-network"] = {"Aliases": aliases}

    network.connect.side_effect = connect

    def docker_client(kind: HarnessKind) -> Any:
        return client

    monkeypatch.setattr(manager, "_docker_client", docker_client)
    derived: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def derived_image(client: Any, kind: HarnessKind, **options: Any) -> Generator[str]:
        derived.append({"kind": kind, **options})
        yield "tth-codex-custom:" + "a" * 24

    monkeypatch.setattr(custom_images, "ensure_derived_image", derived_image)
    relays: list[Path] = []
    monkeypatch.setattr("talktoharnesses.remote.isolated_sandbox.ensure_mcp_relay", relays.append)
    service_relays: list[tuple[Path, SandboxPolicyRevision]] = []

    def service_relay(state: Path, revision: SandboxPolicyRevision) -> None:
        service_relays.append((state, revision))

    monkeypatch.setattr(
        "talktoharnesses.remote.isolated_sandbox.ensure_service_relay", service_relay
    )
    if failure == "attachment":
        with pytest.raises(RuntimeError, match="network attachment failed"):
            manager._ensure_container(HarnessKind.CODEX, "host-only-control")
    manager._ensure_container(HarnessKind.CODEX, "host-only-control")
    sandbox = next(call for call in runs if call.get("name") == "scope")
    assert "real-secret" not in json.dumps(sandbox)
    assert "host-only-control" not in json.dumps(sandbox)
    assert sandbox["network"] == "scope-network" and sandbox["dns"] == ["127.0.0.1"]
    assert "ports" not in sandbox
    assert "real-secret" not in (manager.state / "virtual-auth.json").read_text()
    assert "real-secret" not in containers["scope"].attrs["Config"]["Env"]
    if failure == "gateway_network":
        # A proxy in a container shares a network with the gateways and
        # reaches them by name; nothing is published on the host.
        assert gateways[0]["network"] == "tth-proxy" and gateways[0]["ports"] == {}
        assert manager.gateway_address == ("scope-gateway", 8080)
        assert manager._base_url(HarnessKind.CODEX) == "http://scope-gateway:8080/split"
        client.networks.get.assert_any_call("tth-proxy")
        manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        assert len(gateways) == 1
        # Leaving the shared network recreates the gateway with a loopback port.
        manager.config = manager.config.model_copy(update={"gateway_network": None})
        manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        assert len(gateways) == 2 and gateways[1]["network"] == "bridge"
        assert manager._base_url(HarnessKind.CODEX) == "http://127.0.0.1:19234/split"
        return
    if failure == "host_paths":
        binds = [
            mount
            for call in (*runs, *gateways)
            for mount in call.get("mounts", [])
            if mount["Type"] == "bind"
        ]
        # The CA store and gateway state, the credential directory, the seeded
        # virtual login, the CA certificates and the project, at least.
        targets = {mount["Target"] for mount in binds}
        assert {"/state", "/credentials", "/etc/tth/ca.pem", str(root)} <= targets
        assert any(target.startswith("/seed/") for target in targets)
        for mount in binds:
            assert Path(mount["Source"]).is_relative_to("/vm/bind"), mount
        project = next(mount for mount in binds if mount["Target"] == str(root))
        assert project["Source"] == "/vm/bind/project"
        # A corrected host path map moves every bind, so the split and the
        # gateway are recreated rather than reused with the old sources.
        matching = {
            "image": "tth-codex:latest",
            "name": "scope",
            "environment": sandbox["environment"],
        }
        assert manager._container_matches(containers["scope"], HarnessKind.CODEX, **matching)
        manager.host_paths = HostPaths(
            HostPathMap.from_mapping({str(tmp_path): "/vm/fixed"}), client_factory=Mock()
        )
        assert not manager._container_matches(containers["scope"], HarnessKind.CODEX, **matching)
        manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        assert len([call for call in runs if call.get("name") == "scope"]) == 2
        assert len(gateways) == 2
        for mount in gateways[1]["mounts"]:
            assert Path(mount["Source"]).is_relative_to("/vm/fixed"), mount
        return
    assert gateways[0]["network"] == "bridge"
    assert gateways[0]["ports"] == {"8080/tcp": ("127.0.0.1", None)}
    assert manager._base_url(HarnessKind.CODEX) == "http://127.0.0.1:19234/split"
    assert gateways[0]["sysctls"]["net.ipv4.ip_forward"] == "0"
    config = json.loads((manager.state / "config.json").read_text())
    # Every preparation serves the policy's local services from this process,
    # after the gateway runs.
    assert service_relays == [(manager.state, revision)]
    if failure == "local_services":
        # The split resolves each service's name to the gateway, which reads
        # the services from its configuration.
        assert network.connect.call_args.kwargs["aliases"] == ["tth-gateway.invalid", "pg", "mail"]
        assert config["revision"]["policy"]["local_services"] == [
            {"name": "pg", "host": "localhost", "port": 5433},
            {"name": "mail", "host": "127.0.0.1", "port": 25},
        ]
        assert GatewayConfig.model_validate(config).revision == revision
        # Proxy-honoring clients reach the services directly, not through the gateway.
        environment = sandbox["environment"]
        assert (
            environment["NO_PROXY"] == environment["no_proxy"] == "localhost,127.0.0.1,::1,pg,mail"
        )
        manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        assert len(gateways) == 1 and len(service_relays) == 2
        # A gateway image built before local services would refuse the configuration.
        client.images.get.return_value.attrs = {"Config": {"Labels": dict[str, str]()}}
        with pytest.raises(DomainError) as outdated:
            manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        assert outdated.value.details == {"kind": "codex", "reason": "gateway_outdated"}
        assert "rebuild" in public_message(outdated.value.code, details=outdated.value.details)
        return
    assert network.connect.call_args.kwargs["aliases"] == ["tth-gateway.invalid"]
    assert sandbox["environment"]["NO_PROXY"] == "localhost,127.0.0.1,::1"
    # No services: the configuration is the one older gateway images read.
    assert "local_services" not in config["revision"]["policy"]
    # The gateway never sees image text, so older gateway images accept the config.
    assert "image_dockerfile" not in config["revision"]["policy"]
    assert "companion_repositories" not in config["revision"]["policy"]
    GatewayConfig.model_validate_json((manager.state / "config.json").read_text())
    # Only an opted-in proxy logs denied paths; other gateways keep their configuration.
    assert config.get("log_denied_paths", False) is (failure == "denied_paths")
    if failure == "denied_paths":
        # A gateway image built before denied-path records would ignore the setting.
        client.images.get.return_value.attrs = {
            "Config": {"Labels": {GATEWAY_FEATURES_LABEL: LOCAL_SERVICES_FEATURE}}
        }
        with pytest.raises(DomainError) as outdated:
            manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        assert outdated.value.details == {"kind": "codex", "reason": "gateway_outdated"}
        return
    if failure == "none":
        # The gateway never reads the policy's providers, so a gateway image
        # built before Antigravity still serves the default policy, which
        # lists it, in every earlier kind's sandbox.
        assert "providers" not in config["revision"]["policy"]
        labelled = client.images.get.return_value.attrs
        client.images.get.return_value.attrs = {
            "Config": {
                "Labels": {
                    GATEWAY_FEATURES_LABEL: f"{LOCAL_SERVICES_FEATURE},{DENIED_PATHS_FEATURE}"
                }
            }
        }
        manager._ensure_gateway_image(client, HarnessKind.CODEX)
        # Only an Antigravity sandbox needs a gateway that serves the kind.
        with pytest.raises(DomainError) as outdated:
            manager._ensure_gateway_image(client, HarnessKind.ANTIGRAVITY)
        assert outdated.value.details == {"kind": "antigravity", "reason": "gateway_outdated"}
        assert "kind-antigravity" in str(outdated.value)
        client.images.get.return_value.attrs = labelled
    split_images = {call["image"] for call in runs if call["image"] != manager.gateway_image}
    if failure == "custom_image":
        # The seeders and the split all run the derived image, built on the base.
        assert split_images == {"tth-codex-custom:" + "a" * 24}
        assert derived[0]["base_tag"] == "tth-codex:latest"
        assert derived[0]["dockerfile"] == "USER root\nRUN true"
        assert json.loads(manager.layout.image_file.read_text()) == custom_images.image_record(
            HarnessKind.CODEX, "tth-codex:latest", "USER root\nRUN true"
        )
        assert manager._container_image(HarnessKind.CODEX) == "tth-codex-custom:" + "a" * 24
    else:
        assert split_images == {"tth-codex:latest"} and derived == []
        assert not manager.layout.image_file.exists()
    assert config["control_token"] == "host-only-control"
    assert config["auth_file"] == "/credentials/auth.json"
    assert config["split_token"] != config["control_token"]
    assert manager.gateway_address == ("127.0.0.1", 19234)
    # Only a sandbox with MCP routes gets a host relay, including after a
    # proxy restart where no split has been configured yet.
    assert relays == []
    (manager.state / "mcp-routes.json").write_text("{}")
    # Reattachment preserves identities, permissions, and isolated homes.
    manager._ensure_container(HarnessKind.CODEX, "host-only-control")
    assert relays == [manager.state]
    # A gateway left unstarted by the failed attachment is recreated.
    assert len(gateways) == (2 if failure == "attachment" else 1)
    assert len([call for call in runs if call.get("name") == "scope"]) == 1
    assert network.connect.call_count == (2 if failure == "attachment" else 1)
    if failure == "live_sessions":
        split, gateway = containers["scope"], containers["scope-gateway"]

        def holds(sessions: int) -> None:
            health = SplitHealth(
                kind=HarnessKind.CODEX, split_version="1", tth_types_version="1", sessions=sessions
            )
            split.exec_run.return_value = Mock(
                exit_code=0, output=health.model_dump_json().encode()
            )

        # Turns run in the split. Every stream to it goes through the gateway,
        # so a rebuilt gateway image must not replace the gateway under them.
        holds(2)
        client.images.get.return_value.id = "sha256:rebuilt"
        served = len(relays), len(service_relays)
        with pytest.raises(SandboxReplacementDeferred) as deferred:
            manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        assert deferred.value.code is ErrorCode.SANDBOX_PREPARING
        assert deferred.value.details["sessions"] == 2 and "gateway" in deferred.value.message
        gateway.remove.assert_not_called()
        # The sessions that stay keep their MCP routes and local services: a
        # reattach that found this preparation holding the scope lock left
        # the relays to it.
        assert (len(relays), len(service_relays)) == (served[0] + 1, served[1] + 1)
        # Nor does a rebuilt split image replace their container, or seed
        # their home volume from the new image.
        split.image.tags = ["tth-codex:previous"]
        seeded = len(runs)
        with pytest.raises(SandboxReplacementDeferred) as deferred:
            manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        assert "container" in deferred.value.message
        assert len(runs) == seeded
        assert (len(relays), len(service_relays)) == (served[0] + 2, served[1] + 2)
        split.stop.assert_not_called()
        split.remove.assert_not_called()
        gateway.remove.assert_not_called()
        # Once the sessions ended, the next preparation replaces both.
        holds(0)
        manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        split.remove.assert_called_once_with(force=True)
        gateway.remove.assert_called_once_with(force=True)
        assert len([call for call in runs if call.get("name") == "scope"]) == 2
        assert len(gateways) == 2
        return
    if failure == "companion":
        binds = {m["Target"]: m for m in sandbox["mounts"]}
        assert binds[str(companion)]["ReadOnly"] is True
        assert binds[str(git_directory)]["ReadOnly"] is False
        assert binds[str(nested)]["ReadOnly"] is False
        destinations = [m["Target"] for m in sandbox["mounts"]]
        assert destinations.index(str(companion)) < destinations.index(str(git_directory))
        assert destinations.index(str(companion)) < destinations.index(str(nested))
        # Reconciliation must enforce the very access modes used at creation.
        actual = next(
            m for m in containers["scope"].attrs["Mounts"] if m["Destination"] == str(git_directory)
        )
        actual["RW"] = False
        manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        assert len([call for call in runs if call.get("name") == "scope"]) == 2
        return
    if failure == "stopped_gateway":
        # A Docker Desktop restart can leave a stopped gateway unstartable;
        # it holds no state, so it is recreated instead of restarted.
        created[0].status = "exited"
        manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        created[0].remove.assert_called_once_with(force=True)
        created[0].start.assert_called_once()
        assert len(gateways) == 2 and created[1].status == "running"
        return
    assert "scope-network" in containers["scope-gateway"].attrs["NetworkSettings"]["Networks"]
    if failure == "replacement":
        previous = containers["scope-gateway"]
        previous.remove.side_effect = [RuntimeError("removal failed"), None]
        with pytest.raises(RuntimeError, match="removal failed"):
            manager._ensure_container(HarnessKind.CODEX, "new-control")
        assert json.loads((manager.state / "config.json").read_text()) == config
        manager._ensure_container(HarnessKind.CODEX, "new-control")
        assert previous.remove.call_count == 2
        assert len(gateways) == 2
        assert (
            json.loads((manager.state / "config.json").read_text())["control_token"]
            == "new-control"
        )
    if failure == "credentials":
        replacement_dir = tmp_path / "replacement-login"
        replacement_dir.mkdir()
        replacement_auth = replacement_dir / auth.name
        replacement_auth.write_text('{"tokens":{"access_token":"replacement-secret"}}')
        manager.config = manager.config.model_copy(
            update={"auth_files": {HarnessKind.CODEX: str(replacement_auth)}}
        )
        manager._ensure_container(HarnessKind.CODEX, "host-only-control")
        assert len(gateways) == 2
        assert len([call for call in runs if call.get("name") == "scope"]) == 1
        credential_mount = next(
            mount for mount in gateways[-1]["mounts"] if mount["Target"] == "/credentials"
        )
        assert credential_mount["Source"] == str(replacement_dir)
        assert json.loads((manager.state / "config.json").read_text())["auth_source"] == str(
            replacement_auth
        )
    # A rebuilt gateway image replaces the gateway even though the image the
    # running gateway was created from no longer exists.
    client.images.get.return_value.id = "sha256:rebuilt"
    previous = containers["scope-gateway"]
    previous.remove.side_effect = None
    previous.remove.reset_mock()
    manager._ensure_container(HarnessKind.CODEX, "host-only-control")
    previous.remove.assert_called_once_with(force=True)
    assert containers["scope-gateway"].attrs["Image"] == "sha256:rebuilt"
    # Recorded VM translations do not excuse a different bind source.
    bound = next(mount for mount in containers["scope"].attrs["Mounts"] if mount["Type"] == "bind")
    bound["Source"] = "/different-source"
    assert not manager._container_matches(
        containers["scope"],
        HarnessKind.CODEX,
        image="tth-codex:latest",
        name="scope",
        environment=sandbox["environment"],
    )


def _returning(client: Any) -> Any:
    def docker_client(kind: HarnessKind) -> Any:
        del kind
        return client

    return docker_client


def _image_present(kind: HarnessKind) -> None:
    del kind


def _base_image_present(self: SandboxManager, kind: HarnessKind) -> None:
    del self, kind


def _docker_cli(kind: HarnessKind | None = None) -> str:
    del kind
    return "docker"


def _scope(tmp_path: Path, image_dockerfile: str | None = None) -> IsolatedSandbox:
    root = tmp_path / "project"
    root.mkdir()
    revision = SandboxPolicyRevision(
        ref=SandboxPolicyRef(id=uuid4(), revision=1),
        policy=SandboxPolicy(project_root=str(root), image_dockerfile=image_dockerfile),
    )
    auth = tmp_path / "auth.json"
    auth.write_text('{"tokens":{"access_token":"real-secret"}}')
    return IsolatedSandbox(
        SandboxConfig(auth_files={HarnessKind.CODEX: str(auth)}),
        store=None,
        revision=revision,
        name="scope",
        mount_plan=MountPlan.for_roots((str(root),), revision.policy.read_only_roots),
        state_root=tmp_path / "private",
    )


@pytest.mark.parametrize(
    ("error_message", "reason"),
    [
        (
            "all predefined address pools have been fully subnetted",
            "network_pool_exhausted",
        ),
        ("driver failed: port is already allocated", "port_conflict"),
        ("invalid network options", "container_start_failed"),
    ],
)
async def test_docker_failures_become_sandbox_unavailable_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_message: str, reason: str
) -> None:
    manager = _scope(tmp_path)
    client: Any = Mock()
    client.networks.get.side_effect = NotFound("scope-network")
    client.networks.create.side_effect = APIError(error_message)
    monkeypatch.setattr(manager, "_docker_client", _returning(client))
    monkeypatch.setattr(manager, "_ensure_image", _image_present)

    with pytest.raises(DomainError) as excinfo:
        await manager._prepare(HarnessKind.CODEX)

    assert excinfo.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert excinfo.value.details == {"kind": "codex", "reason": reason}


def test_exhausted_network_pools_have_an_actionable_public_message() -> None:
    message = public_message(
        ErrorCode.SANDBOX_UNAVAILABLE, details={"reason": "network_pool_exhausted"}
    )

    assert "no free network address ranges" in message
    assert "subnetted" not in message


def test_failed_gateway_image_build_logs_its_output_and_keeps_it_from_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    manager = _scope(tmp_path)
    client: Any = Mock()
    client.images.get.side_effect = ImageNotFound("tth-policy-gateway")
    monkeypatch.setattr(manager, "_docker_client", _returning(client))
    monkeypatch.setattr(docker_ops, "ensure_docker_cli_available", _docker_cli)

    def failing_build(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="private output")

    monkeypatch.setattr("talktoharnesses.remote.docker_ops.subprocess.run", failing_build)

    with pytest.raises(DomainError) as excinfo:
        manager._ensure_container(HarnessKind.CODEX, "control")

    failure = excinfo.value
    assert failure.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert failure.details == {
        "kind": "codex",
        "reason": "image_build_failed",
        "build_tail": "private output",
    }
    assert "private output" not in failure.message
    assert "private output" not in public_message(failure.code, details=failure.details)
    # The operator reads the build output in the server log.
    assert "private output" in caplog.text


def test_derived_image_is_built_before_the_scope_lock_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build can take the whole build timeout; reaping and closing the scope must not wait."""
    manager = _scope(tmp_path, image_dockerfile="USER root\nRUN true")
    client = Mock()
    monkeypatch.setattr(manager, "_docker_client", _returning(client))
    monkeypatch.setattr(SandboxManager, "_ensure_image", _base_image_present)
    built: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def derived_image(client: Any, kind: HarnessKind, **options: Any) -> Generator[str]:
        lock = manager.layout.state_root / ".locks" / (manager.name + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("a") as handle:
            # Raises if the scope lock were held.
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        built.append(options)
        yield "tth-codex-custom:" + "a" * 24

    monkeypatch.setattr(custom_images, "ensure_derived_image", derived_image)

    manager._ensure_image(HarnessKind.CODEX)

    [options] = built
    assert options["base_tag"] == "tth-codex:latest"
    assert json.loads(manager.layout.image_file.read_text())["base_image"] == "tth-codex:latest"


def _grok_image_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, labels: dict[str, str] | None
) -> tuple[SandboxManager, Mock]:
    """A policy scope whose present Grok image carries ``labels``."""
    manager = _scope(tmp_path)
    client = Mock()
    client.images.get.return_value.attrs = {"Config": {"Labels": labels}}
    monkeypatch.setattr(manager, "_docker_client", _returning(client))
    monkeypatch.setattr(SandboxManager, "_ensure_image", _base_image_present)
    return manager, client


def test_policy_scope_admits_a_grok_image_that_declares_its_command_guard_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, client = _grok_image_scope(
        tmp_path, monkeypatch, {docker_ops.COMMAND_GUARD_LABEL: docker_ops.COMMAND_GUARD_HOOK}
    )

    manager._ensure_image(HarnessKind.GROK)
    # Kinds without an image hook are not inspected.
    manager._ensure_image(HarnessKind.CODEX)

    client.images.get.assert_called_once_with("tth-grok:latest")


@pytest.mark.parametrize(
    "labels",
    [
        pytest.param(None, id="no-labels"),
        pytest.param({}, id="empty-labels"),
        pytest.param({docker_ops.COMMAND_GUARD_LABEL: "other"}, id="other-hook"),
    ],
)
def test_policy_scope_refuses_a_grok_image_without_its_command_guard_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, labels: dict[str, str] | None
) -> None:
    """Images are never rebuilt; a stale one would run Grok's commands unguarded."""
    manager, client = _grok_image_scope(tmp_path, monkeypatch, labels)

    with pytest.raises(DomainError) as refused:
        manager._ensure_image(HarnessKind.GROK)

    assert refused.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert refused.value.details == {"kind": "grok", "reason": "image_outdated"}
    assert "rebuild" in public_message(refused.value.code, details=refused.value.details)
    client.images.get.assert_called_once_with("tth-grok:latest")


def test_the_grok_image_declares_the_hook_it_installs() -> None:
    dockerfile = (
        docker_ops.resolve_build_root(HarnessKind.GROK) / "tth-grok" / "Dockerfile"
    ).read_text()
    label = f'LABEL {docker_ops.COMMAND_GUARD_LABEL}="{docker_ops.COMMAND_GUARD_HOOK}"'
    assert label in dockerfile.splitlines()
    assert "tth_grok.command_guard" in dockerfile


def _unreachable_docker(kind: HarnessKind) -> Any:
    raise AssertionError(f"credential checks must fail before Docker is used for {kind}")


def _credential_scope(tmp_path: Path, config: SandboxConfig) -> IsolatedSandbox:
    root = tmp_path / "project"
    root.mkdir()
    return IsolatedSandbox(
        config,
        store=None,
        revision=SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=uuid4(), revision=1),
            policy=SandboxPolicy(project_root=str(root)),
        ),
        name="scope",
        mount_plan=MountPlan.for_roots((str(root),), ()),
        state_root=tmp_path / "private",
    )


async def test_preparation_refuses_expired_login_before_building_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "codex.json"
    path.write_text('{"tokens": {"access_token": "old", "expiresAt": 1577836800}}')
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    config = SandboxConfig(auth_files={HarnessKind.CODEX: str(path)})
    manager = _credential_scope(tmp_path, config)
    build = Mock()
    gateway_image = Mock()
    monkeypatch.setattr(manager, "_docker_client", _unreachable_docker)
    monkeypatch.setattr(manager, "_ensure_image", build)
    monkeypatch.setattr(manager, "_ensure_gateway_image", gateway_image)

    with pytest.raises(DomainError) as refused:
        await manager._start_container(HarnessKind.CODEX, "control")

    assert refused.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert refused.value.details["reason"] == "credential_expired"
    build.assert_not_called()
    gateway_image.assert_not_called()


@pytest.mark.parametrize("reason", ["auth_file_missing", "credential_expired"])
async def test_preparation_rechecks_login_after_building_the_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    manager = _scope(tmp_path)
    login = Path(manager.config.auth_files[HarnessKind.CODEX])
    client = Mock()
    monkeypatch.setattr(manager, "_docker_client", _returning(client))
    monkeypatch.setattr(manager, "_ensure_gateway_image", Mock())

    def build(kind: HarnessKind) -> None:
        if reason == "auth_file_missing":
            login.unlink()
        else:
            login.write_text('{"tokens": {"access_token": "old", "expiresAt": 1577836800}}')

    monkeypatch.setattr(manager, "_ensure_image", build)

    with pytest.raises(DomainError) as refused:
        await manager._start_container(HarnessKind.CODEX, "control")

    assert refused.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert refused.value.details["reason"] == reason
    client.networks.create.assert_not_called()
    client.containers.run.assert_not_called()
    client.containers.create.assert_not_called()


@pytest.mark.parametrize(
    ("kind", "name", "api_keys", "login", "fixes"),
    [
        (
            HarnessKind.CLAUDE,
            "Claude",
            ("ANTHROPIC_API_KEY",),
            ".claude/.credentials.json",
            "set TTH_SANDBOX_CLAUDE_AUTH_FILE to a credential file, or set ANTHROPIC_API_KEY",
        ),
        (
            HarnessKind.PRIME_AGENT,
            "Prime Agent",
            (),
            ".prime/agent/auth.json",
            "or set TTH_SANDBOX_PRIME_AGENT_AUTH_FILE to a credential file",
        ),
    ],
)
def test_kind_without_any_credential_names_the_fixes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: HarnessKind,
    name: str,
    api_keys: tuple[str, ...],
    login: str,
    fixes: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for variable in api_keys:
        monkeypatch.delenv(variable, raising=False)
    manager = _credential_scope(tmp_path, SandboxConfig(env_passthrough={kind: api_keys}))
    monkeypatch.setattr(manager, "_docker_client", _unreachable_docker)

    with pytest.raises(DomainError) as excinfo:
        manager._ensure_container(kind, "control")

    error = excinfo.value
    assert error.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert error.details["reason"] == "credential_missing"
    expected = tmp_path / login
    public = public_message(error.code, details=error.details)
    assert public == (
        f"no {name} credentials on the TalkToHarnesses host: "
        f"log in so that ~/{login} exists, {fixes}"
    )
    # Clients never learn the host's paths; the logged message adds the full one.
    assert str(tmp_path) not in public
    assert error.message == f"{public} ({expected})"


def test_a_claude_login_file_needs_a_gateway_that_keeps_only_the_claude_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    login = tmp_path / ".credentials.json"
    login.write_text('{"claudeAiOauth": {"accessToken": "claude"}, "mcpOAuth": {}}')
    manager = _credential_scope(
        tmp_path,
        SandboxConfig(
            auth_files={HarnessKind.CLAUDE: str(login)},
            env_passthrough={HarnessKind.CLAUDE: ("ANTHROPIC_API_KEY",)},
        ),
    )
    client: Any = Mock()
    monkeypatch.setattr(manager, "_docker_client", _returning(client))
    earlier = f"{LOCAL_SERVICES_FEATURE},{DENIED_PATHS_FEATURE},kind-antigravity"

    # A gateway built before the vault left the other entries out refuses the
    # whole file on every request: the start says to rebuild it instead.
    client.images.get.return_value.attrs = {"Config": {"Labels": {GATEWAY_FEATURES_LABEL: earlier}}}
    with pytest.raises(DomainError) as outdated:
        manager._ensure_container(HarnessKind.CLAUDE, "control")
    assert outdated.value.details == {"kind": "claude", "reason": "gateway_outdated"}
    assert CLAUDE_LOGIN_ENTRY_FEATURE in str(outdated.value)
    # Without a login file that gateway reads nothing it would refuse.
    manager._ensure_gateway_image(client, HarnessKind.CLAUDE)
    manager._ensure_gateway_image(client, HarnessKind.CODEX, str(login))

    login.write_text('{"mcpOAuth": {"slack": {"serverName": "slack", "accessToken": "real"}}}')
    # The file holds no Claude Code login: the fix is to sign in, as for a
    # host without the file, and no container was started for it.
    client.images.get.return_value.attrs = {
        "Config": {"Labels": {GATEWAY_FEATURES_LABEL: f"{earlier},{CLAUDE_LOGIN_ENTRY_FEATURE}"}}
    }
    with pytest.raises(DomainError) as missing:
        manager._ensure_container(HarnessKind.CLAUDE, "control")
    error = missing.value
    assert error.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert error.details["reason"] == "credential_missing"
    public = public_message(error.code, details=error.details)
    assert public.startswith("no Claude credentials on the TalkToHarnesses host: log in")
    assert public.endswith("or set ANTHROPIC_API_KEY")
    # The host log names the file that was read; clients never see its path.
    assert error.message == f"{public} ({login})"
    assert isinstance(error.__cause__, MissingLogin)
    client.containers.run.assert_not_called()


def test_api_key_alone_is_enough() -> None:
    config = SandboxConfig(
        env_passthrough={HarnessKind.CLAUDE: ("ANTHROPIC_API_KEY", "TTH_SPLIT_ADAPTER_FACTORY")}
    )
    environ = {"ANTHROPIC_API_KEY": "real-key", "TTH_SPLIT_ADAPTER_FACTORY": "tests.fake:factory"}

    credentials = config.host_credentials(HarnessKind.CLAUDE, environ)

    assert credentials.problem() is None
    assert credentials.auth_file is None
    assert credentials.api_keys == {"ANTHROPIC_API_KEY": "real-key"}
    assert config.split_adapter_factory(HarnessKind.CLAUDE, environ) == "tests.fake:factory"
    # The adapter override alone is not a credential.
    del environ["ANTHROPIC_API_KEY"]
    problem = config.host_credentials(HarnessKind.CLAUDE, environ).problem()
    assert problem is not None and problem.details["api_key_variables"] == ["ANTHROPIC_API_KEY"]


def test_a_kind_specific_adapter_factory_overrides_the_shared_one() -> None:
    config = SandboxConfig(
        env_passthrough={
            HarnessKind.CLAUDE: ("TTH_SPLIT_ADAPTER_FACTORY",),
            HarnessKind.OPENCODE: ("TTH_SPLIT_ADAPTER_FACTORY",),
        }
    )
    environ = {
        "TTH_SPLIT_ADAPTER_FACTORY": "tests.fake:factory",
        "TTH_SPLIT_ADAPTER_FACTORY_OPENCODE": "tests.fake:opencode",
    }

    assert config.split_adapter_factory(HarnessKind.CLAUDE, environ) == "tests.fake:factory"
    assert config.split_adapter_factory(HarnessKind.OPENCODE, environ) == "tests.fake:opencode"
    # Without the passthrough the override is ignored like the shared variable.
    assert config.split_adapter_factory(HarnessKind.CODEX, environ) is None


def test_an_empty_api_key_is_no_credential(tmp_path: Path) -> None:
    auth_file = tmp_path / ".claude" / ".credentials.json"
    auth_file.parent.mkdir()
    auth_file.write_text("{}")
    names = ("ANTHROPIC_API_KEY",)
    environ = {"ANTHROPIC_API_KEY": " ", "HOME": str(tmp_path / "elsewhere")}
    with_login = SandboxConfig(
        env_passthrough={HarnessKind.CLAUDE: names},
        auth_files={HarnessKind.CLAUDE: str(auth_file)},
    ).host_credentials(HarnessKind.CLAUDE, environ)

    # The host login is used alone, not displaced by the blank key.
    assert with_login.problem() is None
    assert (with_login.auth_file, with_login.api_keys) == (str(auth_file), {})
    without_login = SandboxConfig(env_passthrough={HarnessKind.CLAUDE: names}).host_credentials(
        HarnessKind.CLAUDE, environ
    )
    problem = without_login.problem()
    assert problem is not None and problem.details["reason"] == "credential_missing"


def test_credentialed_kinds_follow_the_proxy_environment(tmp_path: Path) -> None:
    claude_login = tmp_path / ".claude" / ".credentials.json"
    claude_login.parent.mkdir()
    claude_login.write_text("{}")
    environ = {
        "HOME": str(tmp_path),
        "OPENAI_API_KEY": "sk-test",
        # Blank, so no credential.
        "XAI_API_KEY": " ",
        # A configured login that is gone is not usable, even with an API key.
        "TTH_SANDBOX_CURSOR_AUTH_FILE": str(tmp_path / "gone.json"),
        "CURSOR_API_KEY": "cursor-key",
        # Passthrough overrides count: Muse reads its key from another variable.
        "TTH_SANDBOX_ENV_MUSE": "MY_META_KEY",
        "MY_META_KEY": "meta-key",
    }

    assert credentialed_kinds(environ) == [
        HarnessKind.CODEX,
        HarnessKind.CLAUDE,
        # Optional by default.
        HarnessKind.OPENCODE,
        HarnessKind.MUSE,
        HarnessKind.HARNESS,
    ]
    with pytest.raises(ValueError):
        credentialed_kinds({**environ, "TTH_SPLIT_PORT_CLAUDE": "not-a-port"})


def test_configured_auth_file_that_is_gone_fails_clearly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = str(tmp_path / "gone" / "auth.json")
    manager = _credential_scope(tmp_path, SandboxConfig(auth_files={HarnessKind.CODEX: missing}))
    monkeypatch.setattr(manager, "_docker_client", _unreachable_docker)

    with pytest.raises(DomainError) as excinfo:
        manager._ensure_container(HarnessKind.CODEX, "control")

    error = excinfo.value
    assert error.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert error.details == {
        "kind": "codex",
        "reason": "auth_file_missing",
        "path": missing,
        "variable": "TTH_SANDBOX_CODEX_AUTH_FILE",
    }
    public = public_message(error.code, details=error.details)
    assert public == (
        "the Codex credential file that TTH_SANDBOX_CODEX_AUTH_FILE names was not found on "
        "the TalkToHarnesses host; log in there or set TTH_SANDBOX_CODEX_AUTH_FILE to an "
        "existing credential file"
    )
    assert error.message == f"{public} ({missing})"


@pytest.mark.parametrize(
    "details",
    [
        {"reason": "credential_missing", "kind": "codex", "auth_file_variable": "bad name"},
        {
            "reason": "credential_missing",
            "kind": "codex",
            "auth_file_variable": "TTH_SANDBOX_CODEX_AUTH_FILE",
            "login": "../relative/path",
        },
        {
            "reason": "credential_missing",
            "kind": "codex",
            "auth_file_variable": "TTH_SANDBOX_CODEX_AUTH_FILE",
            "login": "/home/relative/.codex/auth.json",
        },
        {
            "reason": "credential_missing",
            "kind": "codex",
            "auth_file_variable": "TTH_SANDBOX_CODEX_AUTH_FILE",
            "api_key_variables": ["OPENAI_API_KEY\nINJECTED"],
        },
        {"reason": "auth_file_missing", "kind": "codex", "path": "/x", "variable": "V\nW"},
        {"reason": "auth_file_missing", "kind": "Codex!", "path": "/x", "variable": "V"},
    ],
)
def test_credential_messages_fall_back_to_fixed_wording(details: dict[str, object]) -> None:
    message = public_message(ErrorCode.SANDBOX_UNAVAILABLE, details=details)
    assert "\n" not in message and "INJECTED" not in message and "relative" not in message
    assert message.endswith("on the TalkToHarnesses host")


def test_missing_gateway_network_is_reported(tmp_path: Path) -> None:
    manager = _credential_scope(tmp_path, SandboxConfig(gateway_network="tth-absent"))
    client: Any = Mock()
    client.networks.get.side_effect = NotFound("tth-absent")

    with pytest.raises(DomainError) as excinfo:
        manager._gateway_placement(client, HarnessKind.CODEX)

    assert excinfo.value.details == {"kind": "codex", "reason": "gateway_network_missing"}
    assert "TTH_GATEWAY_NETWORK" in public_message(
        excinfo.value.code, details=excinfo.value.details
    )


@pytest.mark.parametrize("problem", ["credential_missing", "gateway_network_missing"])
async def test_prerequisites_fail_before_any_image_build_or_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    """A missing image would otherwise be built first, for up to the build timeout."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    auth = tmp_path / "auth.json"
    auth.write_text('{"tokens":{"access_token":"real-secret"}}')
    missing_credential = problem == "credential_missing"
    manager = _credential_scope(
        tmp_path,
        SandboxConfig(
            env_passthrough={HarnessKind.CODEX: ("OPENAI_API_KEY",)},
            auth_files={} if missing_credential else {HarnessKind.CODEX: str(auth)},
            gateway_network=None if missing_credential else "tth-absent",
        ),
    )
    client: Any = Mock()
    client.networks.get.side_effect = NotFound("tth-absent")
    monkeypatch.setattr(manager, "_docker_client", _returning(client))

    def no_build(kind: HarnessKind) -> None:
        raise AssertionError(f"no image build for {kind} before the prerequisites hold")

    monkeypatch.setattr(manager, "_ensure_image", no_build)

    with pytest.raises(DomainError) as excinfo:
        await manager._start_container(HarnessKind.CODEX, "control")

    assert excinfo.value.details["reason"] == problem
    client.containers.run.assert_not_called()
    client.containers.create.assert_not_called()
    client.networks.create.assert_not_called()


def test_a_login_created_after_startup_is_found(tmp_path: Path) -> None:
    """The credential_missing message says to log in; that must work without a restart."""
    environ = {"HOME": str(tmp_path)}
    config = SandboxConfig.from_env(environ)
    assert config.host_credentials(HarnessKind.CLAUDE, environ).problem() is not None
    login = tmp_path / ".claude" / ".credentials.json"
    login.parent.mkdir()
    login.write_text("{}")

    credentials = config.host_credentials(HarnessKind.CLAUDE, environ)

    assert credentials.problem() is None and credentials.auth_file == str(login)
    assert config.current_auth_files(environ) == [str(login)]
    # Setting the kind's variable, even blank, still rules the default out.
    blank = {**environ, "TTH_SANDBOX_CLAUDE_AUTH_FILE": ""}
    assert config.host_credentials(HarnessKind.CLAUDE, blank).auth_file is None


def test_a_default_login_deleted_after_startup_falls_back_to_the_api_key(
    tmp_path: Path,
) -> None:
    """Startup must not freeze a default login: after a logout the key is used,
    as credentialed_kinds reports."""
    login = tmp_path / ".claude" / ".credentials.json"
    login.parent.mkdir()
    login.write_text("{}")
    environ = {"HOME": str(tmp_path)}
    config = SandboxConfig.from_env(environ)
    login.unlink()
    with_key = {**environ, "ANTHROPIC_API_KEY": "sk-test"}

    credentials = config.host_credentials(HarnessKind.CLAUDE, with_key)

    assert credentials.auth_file is None and credentials.problem() is None
    assert HarnessKind.CLAUDE in credentialed_kinds(with_key)
    reason = config.host_credentials(HarnessKind.CLAUDE, environ).problem()
    assert reason is not None and reason.details["reason"] == "credential_missing"


def test_optional_credential_kinds_start_without_one(tmp_path: Path) -> None:
    environ = {"HOME": str(tmp_path), "TTH_SANDBOX_CREDENTIAL_OPTIONAL": " opencode , muse,"}
    config = SandboxConfig.from_env(environ)

    assert config.credential_optional == {HarnessKind.OPENCODE, HarnessKind.MUSE}
    assert config.host_credentials(HarnessKind.OPENCODE, environ).problem() is None
    assert config.host_credentials(HarnessKind.CLAUDE, environ).problem() is not None
    assert credentialed_kinds(environ) == [
        kind
        for kind in HarnessKind
        if kind in {HarnessKind.OPENCODE, HarnessKind.MUSE, HarnessKind.HARNESS}
    ]
    # A configured login that is gone still fails rather than starting without it.
    gone = {**environ, "TTH_SANDBOX_OPENCODE_AUTH_FILE": str(tmp_path / "gone.json")}
    problem = SandboxConfig.from_env(gone).host_credentials(HarnessKind.OPENCODE, gone).problem()
    assert problem is not None and problem.details["reason"] == "auth_file_missing"
    with pytest.raises(ValueError, match="unknown harness 'gpt'"):
        SandboxConfig.from_env({"TTH_SANDBOX_CREDENTIAL_OPTIONAL": "gpt"})


def test_optional_credential_kinds_accept_the_credential_table_slugs() -> None:
    """Installers build the list from credential_table, which prints image slugs."""
    config = SandboxConfig.from_env({"TTH_SANDBOX_CREDENTIAL_OPTIONAL": "prime-agent,prime_agent"})

    assert config.credential_optional == {HarnessKind.PRIME_AGENT}


def test_opencode_starts_without_a_credential_unless_the_operator_says_otherwise(
    tmp_path: Path,
) -> None:
    """OpenCode's free models need no credential, so upgrades keep them working."""
    environ = {"HOME": str(tmp_path)}

    assert SandboxConfig.from_env(environ).credential_optional == {HarnessKind.OPENCODE}
    assert credentialed_kinds(environ) == [HarnessKind.OPENCODE, HarnessKind.HARNESS]
    blank = {**environ, "TTH_SANDBOX_CREDENTIAL_OPTIONAL": ""}
    assert SandboxConfig.from_env(blank).credential_optional == frozenset()
    assert credentialed_kinds(blank) == [HarnessKind.HARNESS]


@pytest.mark.parametrize("network", [None, "tth"])
async def test_an_endpoint_recorded_under_another_gateway_network_is_not_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, network: str | None
) -> None:
    """A proxy moved into a container cannot reach the loopback port it recorded."""
    manager = _scope(tmp_path)
    manager.config = manager.config.model_copy(update={"gateway_network": network})

    def running(name: str) -> bool:
        return True

    monkeypatch.setattr(manager, "_container_running", running)
    loopback = SplitEndpoint(base_url="http://127.0.0.1:19234/split", token="t")
    by_name = SplitEndpoint(base_url="http://scope-gateway:8080/split", token="t")

    manager._endpoints[HarnessKind.CODEX] = loopback
    assert (await manager.running_endpoint(HarnessKind.CODEX)) == (
        loopback if not network else None
    )
    manager._endpoints[HarnessKind.CODEX] = by_name
    assert (await manager.running_endpoint(HarnessKind.CODEX)) == (by_name if network else None)


async def test_reattaching_to_a_running_sandbox_serves_its_local_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restarted proxy reattaches without preparing; the gateway still needs its relay.

    Reattaching does not wait for the scope lock: a preparation holding the
    scope starts the relay itself, and a removal ends the gateway.
    """
    manager = _scope(tmp_path)
    manager.state.mkdir(parents=True)
    started: list[tuple[Path, SandboxPolicyRevision]] = []

    def service_relay(state: Path, revision: SandboxPolicyRevision) -> None:
        started.append((state, revision))

    monkeypatch.setattr(
        "talktoharnesses.remote.isolated_sandbox.ensure_service_relay", service_relay
    )
    mcp_relays: list[Path] = []
    monkeypatch.setattr(
        "talktoharnesses.remote.isolated_sandbox.ensure_mcp_relay", mcp_relays.append
    )
    containers = {"scope": True, "scope-gateway": False}
    monkeypatch.setattr(manager, "_container_running", containers.__getitem__)
    manager._endpoints[HarnessKind.CODEX] = SplitEndpoint(
        base_url="http://127.0.0.1:19234/split", token="t"
    )
    assert await manager.running_endpoint(HarnessKind.CODEX) is None
    assert started == []
    containers["scope-gateway"] = True
    with manager.layout.locked():
        assert await manager.running_endpoint(HarnessKind.CODEX) is not None
    assert started == []
    assert await manager.running_endpoint(HarnessKind.CODEX) is not None
    assert started == [(manager.state, manager.revision)]
    # Only a sandbox whose sessions were given MCP servers has routes to serve.
    assert mcp_relays == []
    (manager.state / "mcp-routes.json").write_text("{}")
    assert await manager.running_endpoint(HarnessKind.CODEX) is not None
    # The turn reattached to still calls its MCP servers through the gateway,
    # and no preparation may follow to start the relay: an outdated sandbox
    # is not prepared while that turn runs.
    assert mcp_relays == [manager.state]


async def test_a_gateway_recording_denials_otherwise_than_configured_is_still_reattached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TTH_GATEWAY_LOG_DENIED_PATHS is diagnostics: only the next preparation applies it."""
    manager = _scope(tmp_path)

    def running(name: str) -> bool:
        return True

    monkeypatch.setattr(manager, "_container_running", running)
    endpoint = SplitEndpoint(base_url="http://127.0.0.1:19234/split", token="t")
    manager._endpoints[HarnessKind.CODEX] = endpoint
    manager.layout.config_file.parent.mkdir(parents=True)
    manager.layout.config_file.write_text("{}")
    manager.config = manager.config.model_copy(update={"log_denied_paths": True})
    assert await manager.running_endpoint(HarnessKind.CODEX) == endpoint


@pytest.mark.parametrize("unbindable", ["project", "dependency"])
async def test_unbindable_roots_fail_before_any_image_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unbindable: str
) -> None:
    """Project and read-only roots are checked with the other prerequisites."""
    root = tmp_path / "project"
    root.mkdir()
    dependency = tmp_path / "dependency"
    dependency.mkdir()
    auth = tmp_path / "auth.json"
    auth.write_text('{"tokens":{"access_token":"real-secret"}}')
    manager = IsolatedSandbox(
        SandboxConfig(auth_files={HarnessKind.CODEX: str(auth)}),
        store=None,
        revision=SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=uuid4(), revision=1),
            policy=SandboxPolicy(project_root=str(root), read_only_roots=(str(dependency),)),
        ),
        name="scope",
        mount_plan=MountPlan.for_roots((str(root),), (str(dependency),)),
        state_root=tmp_path / "private",
        host_paths=HostPaths(
            HostPathMap.from_mapping(
                {str(tmp_path): "/vm/bind"}, volumes=(str(tmp_path / unbindable),)
            ),
            client_factory=Mock(),
        ),
    )
    client: Any = Mock()
    monkeypatch.setattr(manager, "_docker_client", _returning(client))

    def no_build(kind: HarnessKind) -> None:
        raise AssertionError(f"no image build for {kind} before the prerequisites hold")

    monkeypatch.setattr(manager, "_ensure_image", no_build)

    with pytest.raises(DomainError) as excinfo:
        await manager._start_container(HarnessKind.CODEX, "control")

    assert excinfo.value.details["reason"] == "path_on_volume"
    assert excinfo.value.details["path"] == str(tmp_path / unbindable)
    client.containers.run.assert_not_called()


async def test_prerequisites_are_checked_once_per_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _scope(tmp_path)
    monkeypatch.setattr(manager, "_docker_client", _returning(Mock()))
    monkeypatch.setattr(manager, "_ensure_image", _image_present)
    placements: list[HarnessKind] = []
    containers: list[HarnessKind] = []

    def placement(client: Any, kind: HarnessKind) -> tuple[str, dict[str, tuple[str, None]]]:
        placements.append(kind)
        return "bridge", {}

    def ensure_container(kind: HarnessKind, token: str) -> None:
        checked = manager._checked_prerequisites(kind)
        assert checked.gateway_network == "bridge"
        containers.append(kind)

    monkeypatch.setattr(manager, "_gateway_placement", placement)
    monkeypatch.setattr(manager, "_ensure_container", ensure_container)

    await manager._start_container(HarnessKind.CODEX, "control")

    assert placements == [HarnessKind.CODEX] and containers == [HarnessKind.CODEX]


def test_the_gateway_image_offers_the_feature_of_every_kind() -> None:
    """A kind added later must be labelled, or its policies would need a rebuild forever."""
    dockerfile = (Path(__file__).resolve().parents[3] / "deploy" / "gateway.Dockerfile").read_text()
    (label,) = [line for line in dockerfile.splitlines() if GATEWAY_FEATURES_LABEL in line]
    offered = label.partition("=")[2].strip('"').split(",")
    assert kind_feature(HarnessKind.CODEX) is None
    for kind in HarnessKind:
        feature = kind_feature(kind)
        assert feature is None or feature in offered, kind
    assert CLAUDE_LOGIN_ENTRY_FEATURE in offered


async def test_workspace_setup_runs_only_where_the_scope_binds_writable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A read-only dependency is never provisioned: its setup could not write there."""
    project = tmp_path / "project"
    dependency = tmp_path / "dependency"
    for directory in (project, dependency):
        (directory / ".tth").mkdir(parents=True)
        (directory / ".tth" / "setup.sh").write_text("")
    manager = IsolatedSandbox(
        SandboxConfig(),
        store=None,
        revision=SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=uuid4(), revision=1),
            policy=SandboxPolicy(project_root=str(project), read_only_roots=(str(dependency),)),
        ),
        name="scope",
        mount_plan=MountPlan.for_roots((str(project),), (str(dependency),)),
        state_root=tmp_path / "private",
    )
    ran_in: list[str] = []

    def run(kind: HarnessKind, working_directory: str, **kwargs: Any) -> WorkspaceSetupOutcome:
        ran_in.append(working_directory)
        return WorkspaceSetupOutcome(status="succeeded", working_directory=working_directory)

    monkeypatch.setattr(manager, "_run_workspace_setup", run)

    assert await manager.prepare_workspace(HarnessKind.CODEX, str(dependency)) is None
    outcome = await manager.prepare_workspace(HarnessKind.CODEX, str(project))

    assert outcome is not None and outcome.status == "succeeded"
    assert ran_in == [str(project)]


def test_isolated_sandbox_uses_configured_memory_limit_and_detects_drift(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    state_root = tmp_path / "private"
    manager = IsolatedSandbox(
        SandboxConfig(memory_limit=8 * 1024**3),
        store=None,
        revision=SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=uuid4(), revision=1),
            policy=SandboxPolicy(project_root=str(project)),
        ),
        name="scope",
        mount_plan=MountPlan.for_roots((str(project),), ()),
        state_root=state_root,
    )
    manager.state.mkdir(parents=True, exist_ok=True)
    (manager.state / "ca-public.pem").write_text("cert")

    runs: list[dict[str, Any]] = []
    created: list[Any] = []

    class Containers:
        def run(self, image: str, **kwargs: Any) -> Any:
            runs.append({"image": image, **kwargs})
            container = SimpleNamespace(
                id="cid-1",
                image=SimpleNamespace(tags=[image]),
                reload=lambda: None,
                attrs={
                    "Config": {
                        "Env": [f"{key}={value}" for key, value in kwargs["environment"].items()],
                        "Labels": dict(kwargs.get("labels", {})),
                    },
                    "Mounts": [
                        {
                            "Destination": mount["target"],
                            "Source": mount["source"],
                            "Type": mount["type"],
                            "RW": not mount.get("read_only", False),
                            "Name": mount["source"],
                        }
                        for mount in kwargs["mounts"]
                    ],
                    "NetworkSettings": {"Networks": {manager.layout.network: {}}},
                    "HostConfig": {
                        "CapDrop": kwargs["cap_drop"],
                        "SecurityOpt": kwargs["security_opt"],
                        "PidsLimit": kwargs["pids_limit"],
                        "Memory": kwargs["mem_limit"],
                        "Dns": kwargs["dns"],
                    },
                },
            )
            created.append(container)
            return container

    def mount_type(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    env = {"TTH_SPLIT_TOKEN": "tok"}
    manager._create_container(
        SimpleNamespace(containers=Containers()),
        mount_type,
        kind=HarnessKind.CLAUDE,
        name="scope",
        image="tth-claude:latest",
        environment=env,
    )

    assert runs[0]["mem_limit"] == 8 * 1024**3
    assert manager._container_matches(
        created[0],
        HarnessKind.CLAUDE,
        image="tth-claude:latest",
        name="scope",
        environment=env,
    )
    created[0].attrs["HostConfig"]["Memory"] = 4 * 1024**3
    assert not manager._container_matches(
        created[0],
        HarnessKind.CLAUDE,
        image="tth-claude:latest",
        name="scope",
        environment=env,
    )


def test_container_spec_enforces_cap_drop_volume_type_and_labels_unconditionally() -> None:
    from talktoharnesses.remote.container_spec import (
        AttachedNetwork,
        BindMountSpec,
        ContainerSpec,
        DisabledNetwork,
    )

    def make_container(*, cap_drop: list[str], vol_type: str, labels: dict[str, str]) -> Any:
        return SimpleNamespace(
            image=SimpleNamespace(tags=["tth-codex:latest"]),
            attrs={
                "Config": {"Env": ["A=1"], "Labels": labels},
                "HostConfig": {
                    "CapDrop": cap_drop,
                    "SecurityOpt": ["no-new-privileges:true"],
                    "PidsLimit": 2048,
                    "Memory": 1024,
                    "ExtraHosts": [],
                    "NetworkMode": "none",
                    "Dns": ["127.0.0.1"],
                },
                "NetworkSettings": {"Networks": {"scope-net": {}}},
                "Mounts": [
                    {"Destination": "/home/agent", "Name": "v-home", "Type": vol_type},
                    {"Destination": "/ws", "Type": "bind", "RW": True},
                ],
            },
        )

    disabled_spec = ContainerSpec(
        image="tth-codex:latest",
        name="s",
        environment={"A": "1"},
        volumes={"/home/agent": "v-home"},
        binds=(BindMountSpec(target="/ws", source="/ws"),),
        security_opts=("no-new-privileges:true",),
        pids_limit=2048,
        memory_limit=1024,
        network=DisabledNetwork(),
    )
    assert disabled_spec.matches(make_container(cap_drop=["ALL"], vol_type="volume", labels={}))
    assert not disabled_spec.matches(make_container(cap_drop=[], vol_type="volume", labels={}))

    exact_spec = ContainerSpec(
        image="tth-codex:latest",
        name="s",
        environment={"A": "1"},
        volumes={"/home/agent": "v-home"},
        binds=(BindMountSpec(target="/ws", source="/ws"),),
        security_opts=("no-new-privileges:true",),
        pids_limit=2048,
        memory_limit=1024,
        network=AttachedNetwork(name="scope-net", dns=("127.0.0.1",)),
        labels={"tth.scope": "s"},
        exact_mounts=True,
        check_bind_rw=True,
    )
    assert exact_spec.matches(
        make_container(cap_drop=["ALL"], vol_type="volume", labels={"tth.scope": "s"})
    )
    assert not exact_spec.matches(
        make_container(cap_drop=["ALL"], vol_type="bind", labels={"tth.scope": "s"})
    )
    assert not exact_spec.matches(
        make_container(cap_drop=["ALL"], vol_type="volume", labels={"tth.scope": "other"})
    )
    assert not exact_spec.matches(make_container(cap_drop=["ALL"], vol_type="volume", labels={}))


def test_container_spec_matches_handles_docker_null_attrs() -> None:
    """Docker JSON null values in HostConfig, NetworkSettings, or Mounts yield False, not crash."""
    from types import SimpleNamespace

    from talktoharnesses.remote.container_spec import (
        AttachedNetwork,
        BindMountSpec,
        ContainerSpec,
        DisabledNetwork,
    )

    def make_container(
        *,
        host_config: object = ...,
        network_settings: object = ...,
        mounts: object = ...,
        cap_drop: object = ["ALL"],
        security_opt: object = ["no-new-privileges:true"],
        port_bindings: object = {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "9000"}]},
        networks: object = ...,
    ) -> SimpleNamespace:
        hc = (
            {
                "CapDrop": cap_drop,
                "SecurityOpt": security_opt,
                "PidsLimit": 2048,
                "Memory": 1024,
                "ExtraHosts": None,
                "NetworkMode": "none",
                "PortBindings": port_bindings,
                "Dns": ["127.0.0.1"],
            }
            if host_config is ...
            else host_config
        )
        default_networks: dict[str, dict[str, object]] = {"scope-net": {}}
        ns = (
            {"Networks": default_networks if networks is ... else networks}
            if network_settings is ...
            else network_settings
        )
        ms = (
            [
                {"Destination": "/home/agent", "Name": "v-home", "Type": "volume"},
                {"Destination": "/ws", "Type": "bind", "RW": True},
            ]
            if mounts is ...
            else mounts
        )
        return SimpleNamespace(
            image=SimpleNamespace(tags=["tth-codex:latest"]),
            attrs={
                "Config": {"Env": ["A=1"], "Labels": {"tth.scope": "s"}},
                "HostConfig": hc,
                "NetworkSettings": ns,
                "Mounts": ms,
            },
        )

    disabled_spec = ContainerSpec(
        image="tth-codex:latest",
        name="s",
        environment={"A": "1"},
        volumes={"/home/agent": "v-home"},
        binds=(BindMountSpec(target="/ws", source="/ws"),),
        security_opts=("no-new-privileges:true",),
        pids_limit=2048,
        memory_limit=1024,
        ports={"8080/tcp": ("127.0.0.1", 9000)},
        network=DisabledNetwork(),
    )
    attached_spec = ContainerSpec(
        image="tth-codex:latest",
        name="s",
        environment={"A": "1"},
        volumes={"/home/agent": "v-home"},
        binds=(BindMountSpec(target="/ws", source="/ws"),),
        security_opts=("no-new-privileges:true",),
        pids_limit=2048,
        memory_limit=1024,
        ports={"8080/tcp": ("127.0.0.1", 9000)},
        network=AttachedNetwork(name="scope-net", dns=("127.0.0.1",)),
        labels={"tth.scope": "s"},
        exact_mounts=True,
        check_bind_rw=True,
    )

    assert disabled_spec.matches(make_container())
    assert attached_spec.matches(make_container())

    for spec in (disabled_spec, attached_spec):
        assert not spec.matches(make_container(host_config=None))
        assert not spec.matches(make_container(cap_drop=None))
        assert not spec.matches(make_container(security_opt=None))
        assert not spec.matches(make_container(port_bindings=None))
        assert not spec.matches(make_container(mounts=None))

    assert not attached_spec.matches(make_container(network_settings=None))
    assert not attached_spec.matches(make_container(networks=None))
    # Missing NetworkSettings key entirely must also return False, not KeyError.
    missing_ns = make_container()
    del missing_ns.attrs["NetworkSettings"]
    assert not attached_spec.matches(missing_ns)
