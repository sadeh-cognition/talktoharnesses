"""Persistent approval rules, matchers, scopes, audits, and interaction resolution input."""

from __future__ import annotations

from typing import Annotated, Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, TypeAdapter, field_validator, model_validator
from tth_types.harness import ApprovalAction

from talktoharnesses.domain._base import FROZEN, UtcDateTime
from talktoharnesses.domain.enums import (
    ApprovalDecision,
    ApprovalRuleDecision,
    FileOperation,
    HarnessKind,
    InteractionKind,
)


class ConversationRuleScope(BaseModel):
    model_config = FROZEN

    kind: Literal["conversation"] = "conversation"
    conversation_id: UUID


class HarnessInstanceRuleScope(BaseModel):
    model_config = FROZEN

    kind: Literal["harness_instance"] = "harness_instance"
    harness_instance_id: UUID


class ExecutableRuleScope(BaseModel):
    model_config = FROZEN

    kind: Literal["executable"] = "executable"
    resolved_executable: str = Field(min_length=1)


class SubjectRuleScope(BaseModel):
    """Every conversation created with this ``approval_subject``: a client's
    own name for whom the rule speaks, such as one of its users."""

    model_config = FROZEN

    kind: Literal["subject"] = "subject"
    subject: str = Field(min_length=1)


class UserRuleScope(BaseModel):
    model_config = FROZEN

    kind: Literal["user"] = "user"
    user_id: str = Field(min_length=1)


class PrincipalGlobalRuleScope(BaseModel):
    model_config = FROZEN

    kind: Literal["principal_global"] = "principal_global"


ApprovalRuleScope = Annotated[
    ConversationRuleScope
    | HarnessInstanceRuleScope
    | ExecutableRuleScope
    | SubjectRuleScope
    | UserRuleScope
    | PrincipalGlobalRuleScope,
    Field(discriminator="kind"),
]

_SCOPE_TYPES = (
    ConversationRuleScope,
    HarnessInstanceRuleScope,
    ExecutableRuleScope,
    SubjectRuleScope,
    UserRuleScope,
    PrincipalGlobalRuleScope,
)

SCOPE_ADAPTER: TypeAdapter[ApprovalRuleScope] = TypeAdapter(ApprovalRuleScope)


class ExactArgvMatcher(BaseModel):
    model_config = FROZEN

    kind: Literal["exact_argv"] = "exact_argv"
    argv: tuple[str, ...] = Field(min_length=1)


class ExactPathMatcher(BaseModel):
    model_config = FROZEN

    kind: Literal["exact_path"] = "exact_path"
    path: str = Field(min_length=1)
    operation: FileOperation


class RecursiveDirectoryMatcher(BaseModel):
    model_config = FROZEN

    kind: Literal["recursive_directory"] = "recursive_directory"
    directory: str = Field(min_length=1)
    operation: FileOperation


class CommandPrefixMatcher(BaseModel):
    """Every command whose words start with ``prefix``. A command using shell
    control syntax (a pipe, list, substitution or redirection) never
    matches: its later commands are not the prefix's."""

    model_config = FROZEN

    kind: Literal["command_prefix"] = "command_prefix"
    prefix: tuple[str, ...] = Field(min_length=1)


class AnyActionMatcher(BaseModel):
    """Every approval request, whatever it asks for."""

    model_config = FROZEN

    kind: Literal["any"] = "any"


class BlanketNetworkMatcher(BaseModel):
    model_config = FROZEN

    kind: Literal["blanket_network"] = "blanket_network"


class McpServerMatcher(BaseModel):
    """Every tool of one MCP server, by the name harnesses give its tools:
    ``mcp__<server>__<tool>``."""

    model_config = FROZEN

    kind: Literal["mcp_server"] = "mcp_server"
    server: str = Field(min_length=1)


ApprovalMatcher = Annotated[
    ExactArgvMatcher
    | ExactPathMatcher
    | RecursiveDirectoryMatcher
    | CommandPrefixMatcher
    | AnyActionMatcher
    | BlanketNetworkMatcher
    | McpServerMatcher,
    Field(discriminator="kind"),
]

_MATCHER_TYPES = (
    ExactArgvMatcher,
    ExactPathMatcher,
    RecursiveDirectoryMatcher,
    CommandPrefixMatcher,
    AnyActionMatcher,
    BlanketNetworkMatcher,
    McpServerMatcher,
)

MATCHER_ADAPTER: TypeAdapter[ApprovalMatcher] = TypeAdapter(ApprovalMatcher)


class ApprovalRuleInput(BaseModel):
    """Shared create/replace approval-rule body (no server-owned identity fields)."""

    model_config = FROZEN

    decision: ApprovalRuleDecision
    scope: ApprovalRuleScope
    matcher: ApprovalMatcher

    @field_validator("scope", mode="before")
    @classmethod
    def _scope(cls, value: object) -> ApprovalRuleScope:
        if isinstance(value, _SCOPE_TYPES):
            return value
        if isinstance(value, BaseModel):
            value = value.model_dump()
        return cast(
            ApprovalRuleScope,
            SCOPE_ADAPTER.validate_python(value, strict=False),
        )

    @field_validator("matcher", mode="before")
    @classmethod
    def _matcher(cls, value: object) -> ApprovalMatcher:
        if isinstance(value, _MATCHER_TYPES):
            return value
        if isinstance(value, BaseModel):
            value = value.model_dump()
        return cast(
            ApprovalMatcher,
            MATCHER_ADAPTER.validate_python(value, strict=False),
        )


class InteractionResolutionInput(BaseModel):
    """Canonical interaction resolution payload shared by client and HTTP API."""

    model_config = FROZEN

    decision: ApprovalDecision | None = None
    answers: dict[str, Any] | None = None
    create_rule: ApprovalRuleInput | None = None

    @model_validator(mode="after")
    def _validate_resolution_variant(self) -> InteractionResolutionInput:
        if self.decision is not None and self.answers is not None:
            raise ValueError("decision and answers are mutually exclusive")
        if self.decision is None and self.answers is None:
            raise ValueError("either decision or answers must be provided")
        if self.create_rule is not None:
            if self.decision is None:
                raise ValueError("create_rule is only valid with an approval decision")
            if self.decision is not ApprovalDecision.ALLOW_ONCE:
                raise ValueError("create_rule requires decision='allow_once'")
            if self.create_rule.decision is not ApprovalRuleDecision.ALLOW:
                raise ValueError("create_rule must be an allow rule")
        return self


class ApprovalRule(BaseModel):
    model_config = FROZEN

    id: UUID = Field(default_factory=uuid4)
    principal_id: str
    decision: ApprovalRuleDecision
    scope: ApprovalRuleScope
    matcher: ApprovalMatcher
    created_at: UtcDateTime
    updated_at: UtcDateTime


class ApprovalRuleProjection(BaseModel):
    model_config = FROZEN

    id: UUID
    principal_id: str
    decision: ApprovalRuleDecision
    scope: ApprovalRuleScope
    matcher: ApprovalMatcher
    created_at: UtcDateTime
    updated_at: UtcDateTime


class InteractionAuditProjection(BaseModel):
    """Immutable outcome snapshot for approvals and structured questions."""

    model_config = FROZEN

    id: UUID
    principal_id: str
    interaction_id: UUID
    conversation_id: UUID
    turn_id: UUID
    kind: InteractionKind
    decision: ApprovalDecision | None = None
    answers: dict[str, Any] | None = None
    automatic: bool = False
    created_at: UtcDateTime
    provider_kind: HarnessKind | None = None
    provider_request_ids: dict[str, str] = Field(default_factory=dict)
    deciding_rule_id: UUID | None = None
    rule_decision: ApprovalRuleDecision | None = None
    rule_scope: ApprovalRuleScope | None = None
    rule_matcher: ApprovalMatcher | None = None
    request_action: ApprovalAction | None = None
