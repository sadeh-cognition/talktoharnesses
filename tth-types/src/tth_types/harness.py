"""Harness-facing wire models shared by the proxy and split services."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from tth_types.base import FROZEN, UtcDateTime
from tth_types.enums import ApprovalDecision, FileOperation, HarnessKind, ToolOutcome
from tth_types.sandbox import CommandGuardCoverage, SandboxPolicyRef

# ---------------------------------------------------------------------------
# Harness configuration / capabilities
# ---------------------------------------------------------------------------


class HarnessEffortInfo(BaseModel):
    model_config = FROZEN

    id: str
    label: str | None = None


class HarnessServiceTierInfo(BaseModel):
    """A provider service tier a session can run on, such as Codex's ``priority`` (Fast).

    Not choosing one leaves the provider on its own default tier.
    """

    model_config = FROZEN

    id: str = Field(min_length=1)
    label: str | None = None
    description: str | None = None


class HarnessProviderInfo(BaseModel):
    """A provider a harness routes its models to, such as OpenCode's ``opencode-go``."""

    model_config = FROZEN

    id: str = Field(min_length=1)
    label: str | None = None


class HarnessModelInfo(BaseModel):
    model_config = FROZEN

    id: str
    label: str | None = None
    # None inherits provider-wide efforts; an empty tuple means unsupported.
    efforts: tuple[HarnessEffortInfo, ...] | None = None
    # None inherits provider-wide service tiers; an empty tuple means none.
    service_tiers: tuple[HarnessServiceTierInfo, ...] | None = None
    # The tier the model runs on when a configuration names none, where that
    # is not the provider's standard tier (Codex's catalog default).
    default_service_tier: str | None = None
    # The id of the provider in ``HarnessCapabilities.providers`` serving the
    # model; None where the harness offers no choice of provider.
    provider: str | None = Field(default=None, min_length=1)


class HarnessModeInfo(BaseModel):
    model_config = FROZEN

    id: str
    label: str | None = None


class HarnessMcpHeader(BaseModel):
    """One HTTP header a harness sends to a configured MCP server."""

    model_config = FROZEN

    name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
    value: str


class HarnessMcpServer(BaseModel):
    """A streamable HTTP MCP server the harness connects to for every session.

    Only HTTP transports are accepted: splits run in sandboxes, so a command
    on the proxy host would not be reachable from the harness process.
    """

    model_config = FROZEN

    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    url: str
    headers: tuple[HarnessMcpHeader, ...] = ()

    @field_validator("url")
    @classmethod
    def _require_http_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            msg = "mcp server url must be an absolute http(s) URL"
            raise ValueError(msg)
        return value


# Harnesses with different keys never share a sandbox scope.
IsolationKey = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")]
ISOLATION_KEY_DESCRIPTION = (
    "Harnesses with different keys never share a sandbox: their sessions "
    "run in separate containers, gateways and MCP routes. Harnesses with "
    "the same key, or none, share one when their policy revision, kind "
    "and roots match. Needs a sandbox policy. Fixed at harness creation."
)


def require_isolation_policy(
    isolation_key: str | None, sandbox_policy: SandboxPolicyRef | None
) -> None:
    """Refuse an isolation key without a sandbox policy: without one every
    harness of a kind shares one sandbox, so the key could not isolate it."""
    if isolation_key is not None and sandbox_policy is None:
        msg = "an isolation key needs a sandbox policy"
        raise ValueError(msg)


class HarnessConfiguration(BaseModel):
    model_config = FROZEN

    kind: HarnessKind
    model: str | None = None
    mode: str | None = None
    effort: str | None = None
    # A service tier the selected model advertises; None runs on the
    # model's default tier (``HarnessModelInfo.default_service_tier``, else
    # the provider's standard one).
    service_tier: str | None = None
    yolo: bool = False
    sandbox_policy: SandboxPolicyRef | None = None
    working_directory: str
    workspace_roots: tuple[str, ...] = ()
    mcp_servers: tuple[HarnessMcpServer, ...] = ()
    isolation_key: IsolationKey | None = Field(default=None, description=ISOLATION_KEY_DESCRIPTION)

    @field_validator("mcp_servers")
    @classmethod
    def _require_unique_mcp_names(
        cls, value: tuple[HarnessMcpServer, ...]
    ) -> tuple[HarnessMcpServer, ...]:
        names = [server.name for server in value]
        if len(set(names)) != len(names):
            msg = "mcp server names must be unique"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _isolate_only_policy_sandboxes(self) -> Self:
        require_isolation_policy(self.isolation_key, self.sandbox_policy)
        return self


class HarnessCapabilities(BaseModel):
    model_config = FROZEN

    kind: HarnessKind
    command_guard: CommandGuardCoverage = "unavailable"
    version: str
    supports_steer: bool = False
    supports_resume: bool = False
    supports_interrupt: bool = True
    supports_multi_interaction: bool = False
    supports_nested_activity: bool = False
    supports_mcp_servers: bool = False
    models: tuple[HarnessModelInfo, ...] = ()
    modes: tuple[HarnessModeInfo, ...] = ()
    efforts: tuple[HarnessEffortInfo, ...] = ()
    service_tiers: tuple[HarnessServiceTierInfo, ...] = ()
    # The providers the models name, in the harness's order.
    providers: tuple[HarnessProviderInfo, ...] = ()

    @model_validator(mode="after")
    def _require_listed_providers(self) -> HarnessCapabilities:
        _check_providers(self)
        return self

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        """Copy like pydantic, which skips validators, then check the providers again."""
        copied = super().model_copy(update=update, deep=deep)
        _check_providers(copied)
        return copied


def _check_providers(capabilities: HarnessCapabilities) -> None:
    ids = [provider.id for provider in capabilities.providers]
    if len(set(ids)) != len(ids):
        msg = "provider ids must be unique"
        raise ValueError(msg)
    named = {model.provider for model in capabilities.models if model.provider is not None}
    if not named <= set(ids):
        msg = "every model's provider must be listed in providers"
        raise ValueError(msg)


class VersionAdvisory(BaseModel):
    """How the probed identity compares to the packaged floor and last live proof."""

    model_config = FROZEN

    status: Literal["verified", "behind_verified", "ahead_of_verified", "unknown"]
    probed_version: str
    floor_version: str
    latest_verified: str | None = None


class WorkspaceGrant(BaseModel):
    """What a sandbox policy lets one session do in the harness's own sandbox:
    the paths it may write, and whether it may open network connections.

    The proxy derives the paths from the scope's mount plan alone. A split applies it
    as given and never widens it from what it finds in the workspace: a
    session can rewrite a worktree's Git files, so what Git reports there may
    name any repository. What the scope binds read-only within a granted
    directory, such as a companion repository's hooks and configuration,
    stays read-only.
    """

    model_config = FROZEN

    # The session's workspace paths, the working directory first, that the
    # scope mounts writable.
    writable: tuple[str, ...] = ()
    # The Git directories of those paths' checkouts that the scope mounts
    # writable: a repository's common Git directory and a linked worktree's
    # own. Only for a kind whose sandbox needs them (Codex).
    git_directories: tuple[str, ...] = ()
    # Whether the harness's own sandbox may open network connections. Only a
    # scope whose gateway decides what leaves the sandbox sets it: without
    # one the sandbox's network is open, so a harness keeps its own denial.
    network: bool = False


class LaunchSnapshot(BaseModel):
    model_config = FROZEN

    resolved_executable: str | None = None
    sandbox_policy: SandboxPolicyRef | None = None
    harness_version: str
    working_directory: str
    workspace_roots: tuple[str, ...] = ()
    model: str | None = None
    mode: str | None = None
    effort: str | None = None
    adapter_version: str
    capabilities: HarnessCapabilities


# ---------------------------------------------------------------------------
# Plans and tool output limits
# ---------------------------------------------------------------------------


class PlanItem(BaseModel):
    model_config = FROZEN

    id: str
    title: str
    status: str | None = None
    detail: str | None = None


CANONICAL_TOOL_TAIL_BYTES = 2048


def limit_tool_output_tail(value: str) -> str:
    """Retain the newest canonical 2 KiB at a valid UTF-8 boundary."""
    encoded = value.encode("utf-8")
    if len(encoded) <= CANONICAL_TOOL_TAIL_BYTES:
        return value
    truncated = encoded[-CANONICAL_TOOL_TAIL_BYTES:]
    while truncated:
        try:
            return truncated.decode("utf-8")
        except UnicodeDecodeError:
            truncated = truncated[1:]
    return ""


# Tool names are stored in 255-character columns.
MAX_TOOL_NAME_CHARS = 255


def limit_tool_name(value: str) -> str:
    """Shorten a tool name to ``MAX_TOOL_NAME_CHARS``, marking the cut.

    Cursor titles a shell call with its whole command; the command itself
    stays in the tool's arguments.
    """
    if len(value) <= MAX_TOOL_NAME_CHARS:
        return value
    return value[: MAX_TOOL_NAME_CHARS - 1] + "…"


ToolName = Annotated[str, AfterValidator(limit_tool_name)]


class CanonicalToolResult(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    turn_id: UUID
    tool_name: ToolName
    arguments: dict[str, Any] = Field(default_factory=dict)
    outcome: ToolOutcome = ToolOutcome.UNKNOWN
    exit_status: int | None = None
    paths: tuple[str, ...] = ()
    output_tail: str = ""
    full_output: str | None = None

    @field_validator("output_tail")
    @classmethod
    def _limit_tail(cls, value: str) -> str:
        return limit_tool_output_tail(value)


# ---------------------------------------------------------------------------
# Interaction request/answer payloads
# ---------------------------------------------------------------------------


class CommandApprovalAction(BaseModel):
    model_config = FROZEN

    kind: Literal["command"] = "command"
    argv: tuple[str, ...] = Field(min_length=1)
    # Whether ``argv`` is a tokenized exec vector or a single raw shell line.
    # ``None`` preserves wire compatibility with legacy persisted records and
    # older split images that omit this marker.
    command_form: Literal["argv", "shell"] | None = None

    @model_validator(mode="after")
    def _shell_form_is_single_string(self) -> CommandApprovalAction:
        if self.command_form == "shell" and len(self.argv) != 1:
            raise ValueError("shell command_form requires a single-element argv")
        return self

    @classmethod
    def from_argv(cls, argv: tuple[str, ...]) -> CommandApprovalAction:
        return cls(argv=argv, command_form="argv")

    @classmethod
    def from_shell_line(cls, command: str) -> CommandApprovalAction:
        return cls(argv=(command,), command_form="shell")


class FileApprovalAction(BaseModel):
    model_config = FROZEN

    kind: Literal["file"] = "file"
    path: str = Field(min_length=1)
    operation: FileOperation


class NetworkApprovalAction(BaseModel):
    model_config = FROZEN

    kind: Literal["network"] = "network"


ApprovalAction = Annotated[
    CommandApprovalAction | FileApprovalAction | NetworkApprovalAction,
    Field(discriminator="kind"),
]


class ApprovalRequestPayload(BaseModel):
    model_config = FROZEN

    kind: Literal["approval"] = "approval"
    tool_name: str | None = None
    command_args: tuple[str, ...] | None = None
    path: str | None = None
    operation: FileOperation | None = None
    summary: str | None = None
    # Normalized action for automatic rule matching. Absent → manual-only.
    action: ApprovalAction | None = None
    available_decisions: tuple[ApprovalDecision, ...] = ()


class CanonicalQuestionOption(BaseModel):
    model_config = FROZEN

    label: str = Field(min_length=1)
    value: str = Field(min_length=1)
    description: str | None = None


class CanonicalQuestion(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        strict=True,
        populate_by_name=True,
        serialize_by_alias=True,
    )

    id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    options: tuple[CanonicalQuestionOption, ...] = ()
    multi_select: bool = Field(default=False, alias="multiSelect")
    header: str | None = None
    allow_other: bool = Field(default=False, alias="allowOther")
    is_secret: bool = Field(default=False, alias="isSecret")


class StructuredQuestionPayload(BaseModel):
    model_config = FROZEN

    kind: Literal["structured_question"] = "structured_question"
    questions: tuple[CanonicalQuestion, ...] = Field(min_length=1)


InteractionRequestPayload = Annotated[
    ApprovalRequestPayload | StructuredQuestionPayload,
    Field(discriminator="kind"),
]


class InteractionAnswer(BaseModel):
    model_config = FROZEN

    interaction_id: UUID
    decision: ApprovalDecision | None = None
    answers: dict[str, Any] | None = None
    is_draft: bool = False
    submitted_at: UtcDateTime | None = None
