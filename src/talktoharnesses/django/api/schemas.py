"""Request-only models for the Django-Ninja surface (not shared wire projections)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from tth_types.harness import (
    ISOLATION_KEY_DESCRIPTION,
    IsolationKey,
    require_isolation_policy,
)
from tth_types.sandbox import SandboxPolicyRef

from talktoharnesses.domain.enums import ApprovalDecision, ApprovalRuleDecision, HarnessKind
from talktoharnesses.domain.models import (
    ApprovalRuleInput,
    HarnessConfiguration,
    HarnessMcpHeader,
    HarnessMcpServer,
)
from talktoharnesses.domain.turn_summaries import TurnSummaryQuery

# Request models are non-strict so JSON strings coerce to enums.
_REQUEST = ConfigDict(extra="forbid", strict=False)

_CURSOR_MODEL_SELECTOR_DESCRIPTION = (
    "For Cursor, this existing string field accepts either a model ID or "
    "`model[key=value,...]`, for example `composer-2.5[fast=false]`. "
    "Parameter names and values are model-specific and must be advertised by Cursor."
)


class HarnessMcpHeaderBody(HarnessMcpHeader):
    model_config = _REQUEST


class HarnessMcpServerBody(HarnessMcpServer):
    """Wire request shape for one streamable HTTP MCP server.

    Subclasses the domain model so the name/header patterns and the http(s)
    URL rule live in one place; only the request config and the coercing
    header type differ.
    """

    model_config = _REQUEST

    # Narrows the element type to the coercing body model; the tuple stays
    # covariant with the domain field.
    headers: tuple[HarnessMcpHeaderBody, ...] = ()  # pyrefly: ignore[bad-override-mutable-attribute]


class HarnessConfigurationBody(BaseModel):
    """Wire request shape for harness configuration (coerces JSON enums)."""

    model_config = _REQUEST

    kind: HarnessKind
    sandbox_policy: SandboxPolicyRef | None = None
    model: str | None = Field(
        default=None,
        description=(
            "Provider model selector used as the session baseline. "
            f"{_CURSOR_MODEL_SELECTOR_DESCRIPTION}"
        ),
    )
    mode: str | None = None
    effort: str | None = Field(
        default=None,
        description=(
            "Provider-native reasoning, thinking, or listening effort used as "
            "the fixed conversation baseline. Values must be advertised by the "
            "selected provider and model."
        ),
    )
    service_tier: str | None = Field(
        default=None,
        description=(
            "Provider service tier the conversation runs on, such as Codex's "
            "`priority` (shown as Fast). Values must be advertised by the "
            "selected model's `service_tiers`; omit it (or send an empty "
            "string) for the model's `default_service_tier`, else the "
            "provider's standard tier."
        ),
    )
    yolo: bool = Field(
        default=False,
        description=(
            "When true, harness approval prompts are suppressed through "
            "provider-native mechanisms. No approval interaction or audit is "
            "published, and package allow/deny rules do not participate. "
            "Structured questions remain interactive. Yolo does not change model, "
            "workflow mode, workspace roots, sandbox selection, or provider hard "
            "denials. It is fixed at harness creation and applies to new and "
            "resumed sessions."
        ),
    )
    working_directory: str
    workspace_roots: tuple[str, ...] = ()
    mcp_servers: tuple[HarnessMcpServerBody, ...] = Field(
        default=(),
        description=(
            "Streamable HTTP MCP servers the harness attaches to every new and "
            "resumed session. Only kinds whose probe advertises "
            "`supports_mcp_servers` accept a non-empty list; others fail with "
            "`provider_incompatible`. Loopback URLs are rewritten to the sandbox "
            "host gateway for proxy-managed splits."
        ),
    )
    isolation_key: IsolationKey | None = Field(default=None, description=ISOLATION_KEY_DESCRIPTION)

    @model_validator(mode="after")
    def _isolate_only_policy_sandboxes(self) -> Self:
        # The domain rule, applied to the body so a key without a policy is a
        # validation error, not a failure building the domain configuration.
        require_isolation_policy(self.isolation_key, self.sandbox_policy)
        return self

    def to_domain(self) -> HarnessConfiguration:
        return HarnessConfiguration(
            kind=self.kind,
            sandbox_policy=self.sandbox_policy,
            model=self.model,
            mode=self.mode,
            effort=self.effort,
            service_tier=self.service_tier,
            yolo=self.yolo,
            working_directory=self.working_directory,
            workspace_roots=self.workspace_roots,
            mcp_servers=self.mcp_servers,
            isolation_key=self.isolation_key,
        )


class CreateHarnessBody(BaseModel):
    model_config = _REQUEST

    name: str = Field(min_length=1)
    configuration: HarnessConfigurationBody


class CreateConversationBody(BaseModel):
    model_config = _REQUEST

    harness_id: UUID
    title: str | None = None
    # Whose standing approval rules apply here (``SubjectRuleScope``).
    approval_subject: str | None = Field(default=None, min_length=1, max_length=255)


class ImportTranscriptBody(BaseModel):
    model_config = _REQUEST

    harness_id: UUID
    document: dict[str, Any]


class ForkConversationBody(BaseModel):
    model_config = _REQUEST

    # The harness the fork runs on.
    harness_id: UUID
    # Whose standing approval rules apply in the fork (``SubjectRuleScope``).
    approval_subject: str | None = Field(default=None, min_length=1, max_length=255)


class SnoozeBody(BaseModel):
    model_config = _REQUEST

    until: datetime


class RetentionPolicyBody(BaseModel):
    model_config = _REQUEST

    months: int = Field(ge=1, le=120)


class RetentionExemptionBody(BaseModel):
    model_config = _REQUEST

    exempt: bool


class SubmitTurnBody(BaseModel):
    model_config = _REQUEST

    prompt: str = Field(min_length=1)
    model: str | None = Field(
        default=None,
        description=(
            "Optional one-turn provider model override. "
            f"{_CURSOR_MODEL_SELECTOR_DESCRIPTION} "
            "For Cursor, the session baseline is restored before the next turn without an override."
        ),
    )


class TurnSummaryQueryBody(TurnSummaryQuery):
    """``POST /turns/query``: the domain query with JSON coercion."""

    model_config = _REQUEST


class EditQueuedPromptBody(BaseModel):
    model_config = _REQUEST

    prompt: str = Field(min_length=1)


class SteerBody(BaseModel):
    model_config = _REQUEST

    prompt: str = Field(min_length=1)


class SwitchHarnessBody(BaseModel):
    model_config = _REQUEST

    harness_id: UUID


class InteractionDraftBody(BaseModel):
    model_config = _REQUEST

    draft: dict[str, Any] = Field(default_factory=dict)


class ApprovalRuleBody(ApprovalRuleInput):
    """Create/replace rule payload using the public discriminated unions."""

    model_config = _REQUEST


class ResolveInteractionBody(BaseModel):
    model_config = _REQUEST

    decision: ApprovalDecision | None = None
    answers: dict[str, Any] | None = None
    create_rule: ApprovalRuleBody | None = None

    @model_validator(mode="after")
    def _validate_resolution_variant(self) -> ResolveInteractionBody:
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
