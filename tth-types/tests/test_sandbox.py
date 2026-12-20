"""Sandbox policy contracts: command guard coverage and local services."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from tth_types.enums import HarnessKind
from tth_types.sandbox import (
    LocalService,
    SandboxPolicy,
    SandboxPolicyRef,
    SandboxPolicyRevision,
    command_guard_coverage,
)

POLICY = SandboxPolicyRef(id=uuid4(), revision=1)


@pytest.mark.parametrize("kind", list(HarnessKind))
@pytest.mark.parametrize("yolo", [False, True])
def test_no_policy_means_no_guard(kind: HarnessKind, yolo: bool) -> None:
    assert command_guard_coverage(kind, yolo=yolo, policy=None) == "unavailable"


@pytest.mark.parametrize("kind", [HarnessKind.CLAUDE, HarnessKind.GROK, HarnessKind.HARNESS])
@pytest.mark.parametrize("yolo", [False, True])
def test_hook_kinds_guard_before_execution_in_yolo_too(kind: HarnessKind, yolo: bool) -> None:
    assert command_guard_coverage(kind, yolo=yolo, policy=POLICY) == "pre_execution"


@pytest.mark.parametrize(
    "kind",
    sorted(set(HarnessKind) - {HarnessKind.CLAUDE, HarnessKind.GROK, HarnessKind.HARNESS}, key=str),
)
def test_other_kinds_guard_approvals_and_nothing_in_yolo(kind: HarnessKind) -> None:
    assert command_guard_coverage(kind, yolo=False, policy=POLICY) == "approval_only"
    assert command_guard_coverage(kind, yolo=True, policy=POLICY) == "unavailable"


def _service(**fields: object) -> dict[str, object]:
    return {"name": "pg", "host": "localhost", "port": 5433, **fields}


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "Pg"},
        {"name": "pg.local"},
        {"name": "-pg"},
        {"name": "pg-"},
        {"name": "p" * 64},
        {"name": ""},
        # Resolvers read these as IPv4 numbers, never asking the network's DNS.
        {"name": "5432"},
        {"name": "0x1f"},
        {"name": "localhost"},
        # Docker's /etc/hosts answers these before the network's DNS.
        {"name": "ip6-localhost"},
        {"name": "ip6-allrouters"},
        {"name": "tth-gateway"},
        {"name": "tth-scope-0123456789abcdef01234567"},
        {"host": ""},
        {"host": "db:5432"},
        {"host": "postgres://db"},
        {"host": "db/path"},
        {"host": "[::1]"},
        {"host": "a" * 64 + ".example"},
        {"port": 0},
        {"port": 65536},
        # The gateway's own listeners.
        {"port": 8080},
        {"port": 8081},
        {"port": 8082},
    ],
)
def test_local_service_rejects(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        LocalService.model_validate(_service(**fields))


def test_local_service_accepts_loopback_hosts_and_normalizes_them() -> None:
    assert LocalService.model_validate(_service(host="LocalHost.")).host == "localhost"
    assert LocalService.model_validate(_service(host="::0001")).host == "::1"
    assert LocalService.model_validate(_service(host="127.0.0.1")).host == "127.0.0.1"
    assert LocalService.model_validate(_service(host="my_db.internal")).host == "my_db.internal"
    assert LocalService.model_validate(_service(name="pg-1", port=1)).name == "pg-1"
    with pytest.raises(ValidationError):
        LocalService.model_validate({**_service(), "user": "reader"})


@pytest.mark.parametrize(
    "services",
    [
        [_service(), _service(port=5434)],
        [_service(), _service(name="pg2")],
    ],
    ids=["name", "port"],
)
def test_policy_services_need_distinct_names_and_ports(services: list[dict[str, object]]) -> None:
    with pytest.raises(ValidationError, match="must be unique"):
        SandboxPolicy.model_validate({"project_root": "/project", "local_services": services})


def test_policy_without_local_services_serializes_as_before() -> None:
    """Gateways built before the field existed forbid unknown fields."""
    revision = SandboxPolicyRevision(
        ref=SandboxPolicyRef(id=UUID(int=1), revision=2),
        policy=SandboxPolicy(project_root="/project"),
    )
    # The serialized revision of a policy that predates local services.
    assert revision.model_dump_json() == (
        '{"ref":{"id":"00000000-0000-0000-0000-000000000001","revision":2},'
        '"policy":{"project_root":"/project","read_only_roots":[],"egress":['
        '{"host":"pypi.org","path":"/","methods":["GET","HEAD"]},'
        '{"host":"files.pythonhosted.org","path":"/","methods":["GET","HEAD"]},'
        '{"host":"registry.npmjs.org","path":"/","methods":["GET","HEAD"]}],'
        '"providers":["grok","cursor","codex","claude","opencode","prime_agent","muse","antigravity","harness"],'
        '"command_rules":[]},"repository_directory":null}'
    )
    served = SandboxPolicy(
        project_root="/project", local_services=(LocalService.model_validate(_service()),)
    )
    dumped = served.model_dump(mode="json")
    assert dumped["local_services"] == [{"name": "pg", "host": "localhost", "port": 5433}]
    assert SandboxPolicy.model_validate(dumped) == served
    schema = SandboxPolicy.model_json_schema(mode="serialization")
    assert "local_services" in schema["properties"]
    assert "local_services" not in schema["required"]


def test_policy_companion_repositories_are_optional_and_unique() -> None:
    plain = SandboxPolicy(project_root="/project").model_dump(mode="json")
    assert "companion_repositories" not in plain
    served = SandboxPolicy(project_root="/project", companion_repositories=("/sdk",))
    dumped = served.model_dump(mode="json")
    assert dumped["companion_repositories"] == ["/sdk"]
    assert SandboxPolicy.model_validate(dumped) == served
    with pytest.raises(ValidationError, match="must be unique"):
        SandboxPolicy(project_root="/project", companion_repositories=("/sdk", "/sdk"))
    with pytest.raises(ValidationError, match="absolute directory"):
        SandboxPolicy(project_root="/project", companion_repositories=("sdk",))
