"""Public sandbox policy contracts. Policies contain references, never credentials."""

from __future__ import annotations

import ipaddress
import re
from pathlib import PurePath, PurePosixPath, PureWindowsPath
from typing import Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from tth_types.enums import HarnessKind
from tth_types.image_instructions import parse_image_instructions


class PolicyModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class EgressRule(PolicyModel):
    """An exact public HTTPS host and a path subtree; no unrestricted tunnels."""

    host: str
    path: str = "/"
    methods: tuple[Literal["GET", "HEAD", "POST"], ...] = ("GET", "HEAD")

    @field_validator("host")
    @classmethod
    def public_hostname(cls, value: str) -> str:
        value = value.lower().rstrip(".")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", value):
            raise ValueError("Use an exact hostname, without wildcards, ports, or URLs.")
        if "." not in value or any(not part or len(part) > 63 for part in value.split(".")):
            raise ValueError("Use a public fully qualified hostname.")
        try:
            ipaddress.ip_address(value)
        except ValueError:
            pass
        else:
            raise ValueError("IP literals are not permitted in egress rules.")
        if value.endswith((".localhost", ".local", ".internal", ".invalid")):
            raise ValueError("Local hostnames are not permitted in egress rules.")
        return value

    @field_validator("path")
    @classmethod
    def absolute_path(cls, value: str) -> str:
        parts = urlsplit(value)
        if (
            not value.startswith("/")
            or value.startswith("//")
            or parts.query
            or parts.fragment
            or "%" in value
            or "\\" in value
            or ".." in value.split("/")
        ):
            raise ValueError("Use an absolute URL path without encoding, query, or traversal.")
        return value

    @field_validator("methods")
    @classmethod
    def nonempty_methods(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or len(set(value)) != len(value):
            raise ValueError("Choose at least one method, without duplicates.")
        return value


class CommandRule(PolicyModel):
    """Deny a command's literal argument prefix after shell parsing."""

    argv: tuple[str, ...] = Field(min_length=1)

    @field_validator("argv")
    @classmethod
    def literal_arguments(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not arg or "\0" in arg for arg in value):
            raise ValueError("Command arguments must be nonempty and contain no NUL.")
        return value


IMAGE_DOCKERFILE_MAX_CHARS = 16_384

_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# Names a sandbox already resolves, or must keep for TalkToHarnesses: its own
# loopback and the other names Docker writes to its /etc/hosts (read before
# DNS), the gateway's host label (tth-gateway.invalid) and the scope's
# container names (tth-scope-<hash>, tth-scope-<hash>-gateway).
_RESERVED_SERVICE_NAMES = frozenset(
    {
        "localhost",
        "ip6-localhost",
        "ip6-loopback",
        "ip6-localnet",
        "ip6-mcastprefix",
        "ip6-allnodes",
        "ip6-allrouters",
        "tth-gateway",
    }
)
_RESERVED_SERVICE_PREFIX = "tth-scope-"
# The gateway's own listeners: GATEWAY_PORT, MCP_RELAY_PORT and PROVIDER_RELAY_PORT.
_RESERVED_SERVICE_PORTS = frozenset({8080, 8081, 8082})
# Only the proxy resolves the upstream host, so Compose-style underscores pass.
_HOST_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"


class LocalService(PolicyModel):
    """A TCP service the proxy host reaches, forwarded into the policy's sandboxes."""

    # One lowercase DNS label, no dots; the sandbox's hostname for the service.
    name: str
    # Hostname or IP literal the TTH proxy connects to; loopback allowed.
    host: str
    # The sandbox connects to name:port, the proxy to host:port.
    port: int = Field(ge=1, le=65535)

    @field_validator("name")
    @classmethod
    def service_label(cls, value: str) -> str:
        if not re.fullmatch(_DNS_LABEL, value):
            raise ValueError(
                "Use one lowercase DNS label: letters, digits and inner hyphens, at most 63."
            )
        # Resolvers read an all-digit or 0x-prefixed name as an IPv4 number
        # ("5432" is 0.0.21.56), so such a name would never reach the gateway.
        if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", value):
            raise ValueError("A service name must not read as an IP address.")
        if value in _RESERVED_SERVICE_NAMES or value.startswith(_RESERVED_SERVICE_PREFIX):
            raise ValueError(f"The service name {value!r} is reserved.")
        return value

    @field_validator("host")
    @classmethod
    def upstream_host(cls, value: str) -> str:
        value = value.lower()
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            pass
        value = value.removesuffix(".")
        if len(value) > 253 or not re.fullmatch(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})*", value):
            raise ValueError("Use a hostname or an IP address, without a port, scheme or path.")
        return value

    @field_validator("port")
    @classmethod
    def free_port(cls, value: int) -> int:
        if value in _RESERVED_SERVICE_PORTS:
            raise ValueError(f"Port {value} is the sandbox gateway's own.")
        return value


class SandboxPolicy(PolicyModel):
    """The editable rules for one project. Hard isolation cannot be disabled."""

    project_root: str
    read_only_roots: tuple[str, ...] = ()
    egress: tuple[EgressRule, ...] = (
        EgressRule(host="pypi.org"),
        EgressRule(host="files.pythonhosted.org"),
        EgressRule(host="registry.npmjs.org"),
    )
    providers: tuple[HarnessKind, ...] = tuple(HarnessKind)
    command_rules: tuple[CommandRule, ...] = ()
    # Dockerfile instructions, without FROM, applied to every harness image
    # this policy's sandboxes run. None runs the harness images unchanged.
    image_dockerfile: str | None = Field(default=None, max_length=IMAGE_DOCKERFILE_MAX_CHARS)
    # Whether a session may also work in a run directory: a directory beside
    # project_root, named after it with a "-" suffix, that no Git repository
    # contains. Off, such a sibling is never mounted, whatever its name.
    run_directories: bool = False
    # TCP services of the proxy host the policy's sandboxes reach by name,
    # through their gateway; nothing else on the host or its networks is.
    local_services: tuple[LocalService, ...] = ()
    # Other Git repositories, by the directory of their main checkout. Each
    # listed checkout is mounted read-only, and a session may name its linked
    # worktrees in its workspace roots: such a worktree is mounted writable
    # together with the repository's common Git directory (<checkout>/.git,
    # bound after the checkout that contains it).
    companion_repositories: tuple[str, ...] = ()

    @field_validator("project_root")
    @classmethod
    def workspace_path(cls, value: str) -> str:
        # A Windows host's path too: a client there describes its projects with
        # this type even where nothing enforces a policy. Sandboxes, which are
        # Linux containers, only ever mount directories below their mount roots.
        path: PurePath = PurePosixPath(value) if value.startswith("/") else PureWindowsPath(value)
        if not path.is_absolute() or str(path) == path.anchor or ".." in path.parts:
            raise ValueError("Project root must be an absolute directory below root.")
        return str(path)

    @field_validator("read_only_roots")
    @classmethod
    def dependency_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(cls.workspace_path(path) for path in value)

    @field_validator("companion_repositories")
    @classmethod
    def companion_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        paths = tuple(cls.workspace_path(path) for path in value)
        if len(set(paths)) != len(paths):
            raise ValueError("Companion repositories must be unique.")
        return paths

    @field_validator("image_dockerfile", mode="before")
    @classmethod
    def normalized_dockerfile(cls, value: object) -> object:
        # Line endings and surrounding blank lines never change the image, so
        # they must not change its content hash either.
        if not isinstance(value, str):
            return value
        text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
        return text or None

    @field_validator("image_dockerfile")
    @classmethod
    def permitted_dockerfile(cls, value: str | None) -> str | None:
        if value is not None:
            parse_image_instructions(value)
        return value

    @field_validator("local_services")
    @classmethod
    def distinct_services(cls, value: tuple[LocalService, ...]) -> tuple[LocalService, ...]:
        # One gateway address serves every service, so ports must differ too.
        if len({service.name for service in value}) != len(value):
            raise ValueError("Local service names must be unique.")
        if len({service.port for service in value}) != len(value):
            raise ValueError("Local service ports must be unique.")
        return value

    @model_serializer(mode="wrap")
    def omit_unset_options(self, handler: SerializerFunctionWrapHandler):
        # Left out at their defaults, so readers built before the fields existed
        # (extra="forbid") still accept every policy that does not use them. No
        # return annotation: pydantic then documents the serialized policy with
        # the model's own JSON schema, where the fields are optional, instead of
        # a free-form object.
        data: dict[str, object] = handler(self)
        if self.image_dockerfile is None:
            data.pop("image_dockerfile", None)
        if not self.run_directories:
            data.pop("run_directories", None)
        if not self.local_services:
            data.pop("local_services", None)
        if not self.companion_repositories:
            data.pop("companion_repositories", None)
        return data


class SandboxPolicyRef(PolicyModel):
    id: UUID
    revision: int = Field(ge=1)


class SandboxPolicyRevision(PolicyModel):
    ref: SandboxPolicyRef
    policy: SandboxPolicy
    repository_directory: str | None = None


class SaveSandboxPolicy(PolicyModel):
    policy: SandboxPolicy
    expected_revision: int = Field(ge=0)


class CommandCheck(PolicyModel):
    command: str = Field(max_length=131072)
    cwd: str


class CommandDecision(PolicyModel):
    allowed: bool
    reason: str | None = None

    @model_validator(mode="after")
    def denial_has_reason(self) -> Self:
        if self.allowed == (self.reason is not None):
            raise ValueError("Only a denied command has a reason.")
        return self


class SandboxStatus(PolicyModel):
    """A harness's sandbox as the proxy serving the request sees it.

    ``unsandboxed`` without policy sandboxes; ``stopped`` when none runs,
    which its next use prepares; ``preparing`` while its image is built or it
    starts; ``ready``; ``failed`` when its latest preparation failed or it
    cannot be prepared, with ``error`` saying why.
    """

    state: Literal["unsandboxed", "stopped", "preparing", "ready", "failed"]
    error: str | None = None

    @model_validator(mode="after")
    def failure_has_error(self) -> Self:
        if (self.state == "failed") != (self.error is not None):
            raise ValueError("Only a failed sandbox has an error.")
        return self


CommandGuardCoverage = Literal["pre_execution", "approval_only", "unavailable"]


def command_guard_coverage(
    kind: HarnessKind, *, yolo: bool, policy: SandboxPolicyRef | None
) -> CommandGuardCoverage:
    if policy is None:
        return "unavailable"
    # Claude Code's split and Grok's sandbox hook ask the guard before every
    # shell command runs, in yolo too; other kinds' guards see approvals only.
    # The kind alone decides because no policy session runs Grok without the
    # hook: the proxy's policy sandbox refuses a Grok image whose label does not
    # declare it (an image built before the hook), and the split refuses a
    # policy session when the hook is not registered or the check URL is unset.
    if kind in {HarnessKind.CLAUDE, HarnessKind.GROK, HarnessKind.HARNESS}:
        return "pre_execution"
    return "unavailable" if yolo else "approval_only"
