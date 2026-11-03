"""Opt-in policy gateway gates using real Docker networking and synthetic credentials.

TALKTOHARNESSES_SANDBOX_DOCKER=1 enables the tests. Images are selected by
TTH_SANDBOX_IMAGE_TAG. No provider inference request is made.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from tth_types.harness import HarnessConfiguration
from tth_types.sandbox import (
    LocalService,
    SandboxPolicy,
    SandboxPolicyRef,
    SandboxPolicyRevision,
    SaveSandboxPolicy,
)

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.gateway.routes import GATEWAY_HOST, MCP_RELAY_PORT
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.mount_plan import MountPlan
from talktoharnesses.remote.sandbox import SandboxConfig
from talktoharnesses.remote.scope_layout import ScopeLayout
from talktoharnesses.remote.scoped_sandboxes import ScopedSandboxManager
from talktoharnesses.sandbox_policies import ResolvedSandboxPolicy

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_SANDBOX_DOCKER") != "1",
    reason="set TALKTOHARNESSES_SANDBOX_DOCKER=1 (requires Docker and built images)",
)


async def test_gateway_boot_reuse_network_denials_and_command_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import docker
    from docker.errors import NotFound
    from docker.models.containers import Container

    root = tmp_path / "workspace"
    root.mkdir()
    auth = tmp_path / "original-login" / "auth.json"
    auth.parent.mkdir()
    auth.write_text('{"tokens":{"access_token":"test-only-original-token"}}')
    revision = SandboxPolicyRevision(
        ref=SandboxPolicyRef(id=uuid4(), revision=1),
        policy=SandboxPolicy(project_root=str(root)),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-provider-key")
    config = SandboxConfig.from_env({}).model_copy(
        update={
            "image_tag": os.environ.get("TTH_SANDBOX_IMAGE_TAG", "latest"),
            "mount_roots": (str(root),),
            "auth_files": {HarnessKind.CODEX: str(auth)},
            "workspace_setup_enabled": False,
        }
    )
    name = "tth-policy-test-" + uuid4().hex[:12]
    manager = IsolatedSandbox(
        config,
        store=None,
        revision=revision,
        name=name,
        mount_plan=MountPlan.for_roots((str(root),), revision.policy.read_only_roots),
        state_root=tmp_path / "private",
    )
    client = docker.from_env()
    try:
        endpoint = await manager.endpoint(HarnessKind.CODEX, (str(root),))
        assert await manager.endpoint(HarnessKind.CODEX) == endpoint
        async with httpx.AsyncClient(base_url=endpoint.base_url, timeout=10) as http:
            health = await http.get("/v1/health")
            assert health.status_code == 200 and health.json()["kind"] == "codex"
            denied_control = await http.post(
                "/v1/sessions", headers={"X-TTH-Split-Token": "wrong"}, json={}
            )
            assert denied_control.status_code == 403
        container = client.containers.get(name)
        token = endpoint.token
        assert token is not None

        async def prepare() -> None:
            # Retry the blocking step of preparation. A recreated gateway is
            # published on a new host port, so from here on it is reached
            # through the manager's base URL, never `endpoint.base_url`.
            await asyncio.to_thread(manager._ensure_container, HarnessKind.CODEX, token)
            await manager._wait_healthy(HarnessKind.CODEX, manager._base_url(HarnessKind.CODEX))

        def private_aliases(target: Container) -> list[str]:
            attachment = target.attrs["NetworkSettings"]["Networks"].get(name + "-network")
            if attachment is None:
                return []
            # Docker reports null aliases for an endpoint without any.
            return attachment.get("Aliases") or []

        # Reconcile a gateway left without its private attachment. Retrying
        # preparation must repair an existing container, not only fresh ones.
        gateway = client.containers.get(name + "-gateway")
        network = client.networks.get(name + "-network")
        network.disconnect(gateway)
        await prepare()
        gateway.reload()
        assert GATEWAY_HOST in private_aliases(gateway)
        assert client.containers.get(name).id == container.id
        # A stopped gateway is recreated rather than restarted, since a Docker
        # Desktop restart can leave its bind-mount sources invalid.
        gateway.stop()
        await prepare()
        with pytest.raises(NotFound):
            gateway.reload()
        gateway = client.containers.get(name + "-gateway")
        assert gateway.status == "running"
        assert GATEWAY_HOST in private_aliases(gateway)
        assert client.containers.get(name).id == container.id
        original_gateway_id = gateway.id
        replacement = tmp_path / "replacement-login" / auth.name
        replacement.parent.mkdir()
        replacement.write_text('{"tokens":{"access_token":"test-only-replacement-token"}}')
        manager.config = manager.config.model_copy(
            update={"auth_files": {HarnessKind.CODEX: str(replacement)}}
        )
        await prepare()
        gateway = client.containers.get(name + "-gateway")
        assert gateway.id != original_gateway_id
        assert client.containers.get(name).id == container.id
        credential = gateway.exec_run(
            [
                "python",
                "-c",
                "import json; "
                "print(json.load(open('/credentials/auth.json'))['tokens']['access_token'])",
            ]
        )
        assert credential.exit_code == 0
        assert isinstance(credential.output, bytes)
        assert credential.output.strip() == b"test-only-replacement-token"
        assert "test-only-provider-key" not in json.dumps(container.attrs)
        allowed = container.exec_run(
            ["curl", "-fsS", "--max-time", "20", "-o", "/dev/null", "https://pypi.org/simple/pip/"]
        )
        assert allowed.exit_code == 0, allowed.output
        # One curl sends these through one keep-alive tunnel, as npm does per
        # pooled socket. The sixth request once stalled in the gateway.
        reused = container.exec_run(
            ["curl", "-fsS", "--max-time", "20"]
            + ["-o", "/dev/null", "https://pypi.org/simple/pip/"] * 8
        )
        assert reused.exit_code == 0, reused.output
        denied = container.exec_run(
            ["curl", "-sS", "--max-time", "5", "https://unapproved.example/"]
        )
        assert denied.exit_code != 0 and b"403" in denied.output
        direct = container.exec_run(
            ["curl", "-sS", "--noproxy", "*", "--max-time", "3", "https://1.1.1.1/"]
        )
        assert direct.exit_code != 0
        command = container.exec_run(
            [
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "-H",
                "Content-Type: application/json",
                "-d",
                json.dumps({"command": "git push", "cwd": str(root)}),
                "http://tth-gateway.invalid:8080/__tth/command-check",
            ]
        )
        assert command.exit_code == 0
        assert isinstance(command.output, bytes)
        assert json.loads(command.output)["allowed"] is False
    finally:
        ScopeLayout(name, tmp_path / "private").remove(client, purge=True)
        client.close()


async def test_local_service_reaches_the_host_loopback_by_name_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A policy's local service on the host's loopback is the split's only way to the host."""
    import docker

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Echo until the client half-closes, as a database answers its queries.
        while chunk := await reader.read(65536):
            writer.write(b"echo:" + chunk)
            await writer.drain()
        writer.close()

    service = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = service.sockets[0].getsockname()[1]
    other = await asyncio.start_server(answer, "127.0.0.1", 0)
    unlisted = other.sockets[0].getsockname()[1]
    root = tmp_path / "workspace"
    root.mkdir()
    revision = SandboxPolicyRevision(
        ref=SandboxPolicyRef(id=uuid4(), revision=1),
        policy=SandboxPolicy(
            project_root=str(root),
            local_services=(LocalService(name="echo-db", host="127.0.0.1", port=port),),
        ),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-provider-key")
    config = SandboxConfig.from_env({}).model_copy(
        update={
            "image_tag": os.environ.get("TTH_SANDBOX_IMAGE_TAG", "latest"),
            "mount_roots": (str(root),),
            "workspace_setup_enabled": False,
        }
    )
    name = "tth-policy-test-" + uuid4().hex[:12]
    manager = IsolatedSandbox(
        config,
        store=None,
        revision=revision,
        name=name,
        mount_plan=MountPlan.for_roots((str(root),), revision.policy.read_only_roots),
        state_root=tmp_path / "private",
    )
    client = docker.from_env()

    def connect(host: str, target: int) -> tuple[int | None, bytes]:
        script = (
            "import socket, sys\n"
            "s = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)\n"
            "s.sendall(b'SELECT 1')\n"
            "s.shutdown(socket.SHUT_WR)\n"
            "sys.stdout.write(s.recv(100).decode())\n"
        )
        result = client.containers.get(name).exec_run(
            ["/opt/tth/venv/bin/python", "-c", script, host, str(target)]
        )
        assert isinstance(result.output, bytes)
        return result.exit_code, result.output

    try:
        async with service, other:
            await manager.endpoint(HarnessKind.CODEX, (str(root),))
            # exec_run blocks; the echo servers answer on this loop meanwhile.
            exit_code, output = await asyncio.to_thread(connect, "echo-db", port)
            assert exit_code == 0 and output == b"echo:SELECT 1", output
            # The gateway answers to the name at no other port, and the host's
            # other loopback services stay out of reach.
            exit_code, _ = await asyncio.to_thread(connect, "echo-db", unlisted)
            assert exit_code != 0
            exit_code, _ = await asyncio.to_thread(connect, "host.docker.internal", unlisted)
            assert exit_code != 0
            # The MCP bridge listens on the gateway's loopback only.
            exit_code, _ = await asyncio.to_thread(connect, GATEWAY_HOST, MCP_RELAY_PORT)
            assert exit_code != 0
    finally:
        ScopeLayout(name, tmp_path / "private").remove(client, purge=True)
        client.close()


class _OnePolicy:
    def __init__(self, revision: SandboxPolicyRevision) -> None:
        self.revision = revision

    async def get(
        self, owner_id: str, policy_id: UUID, revision: int | None = None
    ) -> SandboxPolicyRevision:
        assert policy_id == self.revision.ref.id
        assert revision is None or revision == self.revision.ref.revision
        return self.revision

    async def save(
        self, owner_id: str, policy_id: UUID, request: SaveSandboxPolicy
    ) -> SandboxPolicyRevision:
        raise NotImplementedError("The live gate uses a fixed policy revision")

    async def resolve(self, policy_id: UUID, revision: int) -> ResolvedSandboxPolicy:
        assert (policy_id, revision) == (self.revision.ref.id, self.revision.ref.revision)
        return ResolvedSandboxPolicy(self.revision, MappingProxyType({}))


async def test_isolation_keys_put_harnesses_in_separate_containers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Harnesses with different isolation keys never share a container; one key shares it."""
    import docker

    root = tmp_path / "workspace"
    root.mkdir()
    revision = SandboxPolicyRevision(
        ref=SandboxPolicyRef(id=uuid4(), revision=1),
        policy=SandboxPolicy(project_root=str(root)),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-provider-key")
    config = SandboxConfig.from_env({}).model_copy(
        update={
            "image_tag": os.environ.get("TTH_SANDBOX_IMAGE_TAG", "latest"),
            "mount_roots": (str(root),),
            "workspace_setup_enabled": False,
            # Keeps the gate's scopes apart from any proxy's on this daemon.
            "scope_namespace": "gate-" + uuid4().hex[:12],
        }
    )
    manager = ScopedSandboxManager(
        config,
        store=cast(Any, None),
        policies=_OnePolicy(revision),
        state_root=tmp_path / "private",
    )

    def keyed(key: str) -> HarnessConfiguration:
        return HarnessConfiguration(
            kind=HarnessKind.CODEX,
            working_directory=str(root),
            sandbox_policy=revision.ref,
            isolation_key=key,
        )

    client = docker.from_env()
    names: list[str] = []

    def run(name: str, command: str) -> tuple[int | None, bytes]:
        result = client.containers.get(name).exec_run(["sh", "-c", command])
        assert isinstance(result.output, bytes)
        return result.exit_code, result.output

    try:
        first = await manager.for_configuration(keyed("person-1"))
        names.append(first.name)
        second = await manager.for_configuration(keyed("person-2"))
        names.append(second.name)
        for scope in (first, second):
            await scope.endpoint(HarnessKind.CODEX, (str(root),))

        assert first.name != second.name
        gateways = {client.containers.get(name + "-gateway").id for name in names}
        assert len(gateways) == 2
        # Separate containers alone would not keep sessions apart: each scope
        # mounts its own home and data volumes and keeps its own state.
        mounted = [
            {
                mount["Name"]
                for mount in client.containers.get(scope.name).attrs["Mounts"]
                if mount["Type"] == "volume"
            }
            for scope in (first, second)
        ]
        for scope, volumes in zip((first, second), mounted, strict=True):
            assert {scope.layout.home_volume, scope.layout.data_volume} <= volumes
        assert not mounted[0] & mounted[1]
        assert first.state != second.state
        assert first.state.is_dir() and second.state.is_dir()
        # The home volume is where a harness keeps its sessions and credentials.
        exit_code, _ = await asyncio.to_thread(run, first.name, 'echo first > "$HOME/isolation"')
        assert exit_code == 0
        exit_code, _ = await asyncio.to_thread(run, second.name, 'test -e "$HOME/isolation"')
        assert exit_code != 0
        # Another harness with the same key and scope runs in the same container.
        same = await manager.for_configuration(
            keyed("person-1").model_copy(update={"model": "gpt-5"})
        )
        assert same is first
        await same.endpoint(HarnessKind.CODEX, (str(root),))
        exit_code, output = await asyncio.to_thread(run, same.name, 'cat "$HOME/isolation"')
        assert exit_code == 0 and output == b"first\n", output
    finally:
        for name in names:
            ScopeLayout(name, tmp_path / "private").remove(client, purge=True)
        client.close()
