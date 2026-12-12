"""Django-backed interaction resolution persistence extracted from DjangoPersistence."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, cast
from uuid import UUID, uuid4

from django.db import models, transaction
from pydantic import BaseModel, TypeAdapter

from talktoharnesses.application.persistence_types import (
    AutomaticPolicyEvaluation,
    CancelInteractionResolution,
    CommittedInteractionResolution,
    InteractionResolutionCommand,
    ManualInteractionResolution,
    WorkerFence,
)
from talktoharnesses.django.materialize import InteractionProjectionMeta
from talktoharnesses.django.models import (
    ApprovalRuleRecord,
    ConversationAggregate,
    InteractionAnswerRecord,
    InteractionAuditRecord,
    InteractionRecord,
)
from talktoharnesses.django.projections import not_found
from talktoharnesses.django.sandbox_policies import approval_is_blocked
from talktoharnesses.domain.approval_matching import (
    InteractionMatchContext,
    rule_matches_request,
    select_matching_rule,
)
from talktoharnesses.domain.enums import (
    ApprovalDecision,
    ApprovalRuleDecision,
    ErrorCode,
    InteractionKind,
)
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.models import (
    ApprovalAction,
    ApprovalMatcher,
    ApprovalRequestPayload,
    ApprovalRule,
    ApprovalRuleScope,
    InteractionAnswer,
    InteractionAuditProjection,
    PendingInteraction,
)
from talktoharnesses.domain.transitions import ConversationState, submit_interaction_answer

if TYPE_CHECKING:
    from typing import TypeVar

    _ModelT = TypeVar("_ModelT", bound=BaseModel)

_SCOPE_ADAPTER: TypeAdapter[ApprovalRuleScope] = TypeAdapter(ApprovalRuleScope)
_MATCHER_ADAPTER: TypeAdapter[ApprovalMatcher] = TypeAdapter(ApprovalMatcher)


def _json(model: BaseModel) -> dict[str, object]:
    return model.model_dump(mode="json")


def _load(model: type[_ModelT], value: object) -> _ModelT:
    return model.model_validate(value, strict=False)


def _conflict(expected: int, actual: int) -> DomainError:
    return DomainError(
        ErrorCode.OPTIMISTIC_CONFLICT,
        "optimistic concurrency conflict",
        details={"expected": expected, "actual": actual},
    )


def rule_domain_from_row(row: ApprovalRuleRecord) -> ApprovalRule:
    scope = cast(ApprovalRuleScope, _SCOPE_ADAPTER.validate_python(row.scope, strict=False))
    matcher = cast(ApprovalMatcher, _MATCHER_ADAPTER.validate_python(row.matcher, strict=False))
    return ApprovalRule(
        id=row.rule_id,
        principal_id=row.principal_id,
        decision=ApprovalRuleDecision(row.decision),
        scope=scope,
        matcher=matcher,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def request_action(interaction: object) -> ApprovalAction | None:
    if not isinstance(interaction, PendingInteraction):
        return None
    if isinstance(interaction.request, ApprovalRequestPayload):
        return interaction.request.action
    return None


def request_tool_name(interaction: object) -> str | None:
    """The tool an approval asks to call, which an MCP server's rule matches."""
    if isinstance(interaction, PendingInteraction) and isinstance(
        interaction.request, ApprovalRequestPayload
    ):
        return interaction.request.tool_name
    return None


def build_interaction_answer_and_audit(
    *,
    conversation_id: UUID,
    owner_id: str,
    state: ConversationState,
    interaction_id: UUID,
    answer: InteractionAnswer,
    raw_correlation: Mapping[object, object] | None,
    automatic: bool,
    live_rule: ApprovalRule | None,
    resolution_event_sequence: int,
    suppress_answer_command: bool,
) -> tuple[InteractionAnswerRecord, InteractionAuditRecord, InteractionAuditProjection]:
    interaction = state.interactions.get(interaction_id)
    correlation = {str(key): str(value) for key, value in (raw_correlation or {}).items()}
    resolved_provider_kind = state.binding.kind if state.binding is not None else None
    audit = InteractionAuditProjection(
        id=uuid4(),
        principal_id=owner_id,
        interaction_id=interaction_id,
        conversation_id=conversation_id,
        turn_id=interaction.turn_id if interaction else uuid4(),
        kind=interaction.kind if interaction else InteractionKind.APPROVAL,
        decision=answer.decision,
        answers=answer.answers,
        automatic=automatic,
        created_at=answer.submitted_at or state.conversation.updated_at,
        provider_kind=resolved_provider_kind,
        provider_request_ids=correlation,
        deciding_rule_id=live_rule.id if live_rule else None,
        rule_decision=live_rule.decision if live_rule else None,
        rule_scope=live_rule.scope if live_rule else None,
        rule_matcher=live_rule.matcher if live_rule else None,
        request_action=request_action(interaction),
    )
    answer_row = InteractionAnswerRecord(
        interaction_id=interaction_id,
        conversation_id=conversation_id,
        data=_json(answer),
        submitted_at=answer.submitted_at,
        resolution_event_sequence=resolution_event_sequence,
        released_at=None,
        answer_command_suppressed=suppress_answer_command,
    )
    audit_row = InteractionAuditRecord(
        audit_id=audit.id,
        principal_id=audit.principal_id,
        interaction_id=audit.interaction_id,
        conversation_id=audit.conversation_id,
        turn_id=audit.turn_id,
        kind=audit.kind.value,
        decision=audit.decision.value if audit.decision else None,
        answers=audit.answers,
        automatic=audit.automatic,
        created_at=audit.created_at,
        provider_kind=audit.provider_kind.value if audit.provider_kind else None,
        provider_request_ids=audit.provider_request_ids,
        deciding_rule_id=live_rule.id if live_rule else None,
        deciding_rule_id_copy=live_rule.id if live_rule else None,
        rule_decision=live_rule.decision.value if live_rule else None,
        rule_scope=_json(live_rule.scope) if live_rule else None,
        rule_matcher=_json(live_rule.matcher) if live_rule else None,
        request_action=_json(audit.request_action) if audit.request_action else None,
    )
    return answer_row, audit_row, audit


@dataclass(frozen=True, slots=True)
class _LockedInteraction:
    row: ConversationAggregate
    state: ConversationState
    interaction_row: InteractionRecord


class _InteractionBatchHost(Protocol):
    def _require_owner_on_row(
        self,
        row: ConversationAggregate,
        worker_id: str | None,
        fence: int | None,
    ) -> None: ...

    def _commit_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        worker_id: str | None = None,
        fence: int | None = None,
        locked_row: ConversationAggregate | None = None,
        interaction_meta: InteractionProjectionMeta | None = None,
    ) -> Sequence[ConversationEvent]: ...


class DjangoInteractionStore:
    """Atomic first-write-wins interaction resolution over Django ORM tables."""

    def __init__(
        self,
        host: _InteractionBatchHost,
        *,
        locked_aggregates: Callable[[], models.QuerySet[ConversationAggregate]],
        commit_columns: tuple[str, ...],
    ) -> None:
        self._host = host
        self._locked_aggregates = locked_aggregates
        self._commit_columns = commit_columns

    @transaction.atomic
    def resolve_interaction_command(
        self,
        conversation_id: UUID,
        owner_id: str,
        command: InteractionResolutionCommand,
    ) -> CommittedInteractionResolution:
        match command:
            case AutomaticPolicyEvaluation():
                return self._resolve_automatic_policy(
                    conversation_id=conversation_id,
                    owner_id=owner_id,
                    command=command,
                )
            case CancelInteractionResolution() | ManualInteractionResolution():
                return self._commit_explicit_interaction_resolution(
                    conversation_id=conversation_id,
                    owner_id=owner_id,
                    command=command,
                )

    def _lock_interaction_for_resolution(
        self,
        *,
        conversation_id: UUID,
        owner_id: str,
        interaction_id: UUID,
        lease: WorkerFence | None,
    ) -> _LockedInteraction | CommittedInteractionResolution:
        row = (
            self._locked_aggregates()
            .filter(conversation_id=conversation_id, owner_id=owner_id)
            .only(*self._commit_columns, "state")
            .first()
        )
        if row is None:
            raise not_found("conversation")
        self._host._require_owner_on_row(
            row,
            lease.worker_id if lease is not None else None,
            lease.fence if lease is not None else None,
        )
        existing_data = (
            InteractionAnswerRecord.objects.filter(interaction_id=interaction_id)
            .values_list("data", flat=True)
            .first()
        )
        if existing_data is not None:
            stored = _load(InteractionAnswer, existing_data)
            return CommittedInteractionResolution(
                answer=stored,
                command=None,
                was_first_write=False,
                audit=None,
            )
        current_state = _load(ConversationState, row.state)
        interaction_row = (
            InteractionRecord.objects.select_for_update()
            .filter(interaction_id=interaction_id)
            .only("interaction_id", "provider_correlation", "policy_evaluated_at")
            .first()
        )
        if interaction_row is None:
            raise not_found("interaction")
        return _LockedInteraction(row=row, state=current_state, interaction_row=interaction_row)

    def _resolve_automatic_policy(
        self,
        *,
        conversation_id: UUID,
        owner_id: str,
        command: AutomaticPolicyEvaluation,
    ) -> CommittedInteractionResolution:
        locked = self._lock_interaction_for_resolution(
            conversation_id=conversation_id,
            owner_id=owner_id,
            interaction_id=command.interaction_id,
            lease=command.lease,
        )
        if isinstance(locked, CommittedInteractionResolution):
            return locked

        current_state = locked.state
        interaction_id = command.interaction_id
        blocked = approval_is_blocked(current_state, interaction_id)
        interaction = current_state.interactions.get(interaction_id)
        if blocked:
            matched_rule, matched_decision = None, None
        else:
            matched_rule, matched_decision = self._match_and_lock_automatic_rule(
                owner_id=owner_id,
                conversation_id=conversation_id,
                state=current_state,
                interaction=interaction,
            )
        immediate: ApprovalDecision | None = None
        if blocked:
            immediate = ApprovalDecision.DENY
        elif matched_decision is ApprovalRuleDecision.ALLOW:
            immediate = ApprovalDecision.ALLOW_ONCE
        elif matched_decision is ApprovalRuleDecision.DENY:
            immediate = ApprovalDecision.DENY
        available = (
            interaction.request.available_decisions
            if interaction is not None and isinstance(interaction.request, ApprovalRequestPayload)
            else ()
        )
        if (
            immediate is None
            or immediate not in available
            or (matched_rule is None and not blocked)
        ):
            locked.interaction_row.policy_evaluated_at = current_state.conversation.updated_at
            locked.interaction_row.save(update_fields=("policy_evaluated_at",))
            return CommittedInteractionResolution(
                answer=InteractionAnswer(
                    interaction_id=interaction_id,
                    submitted_at=command.evaluated_at,
                ),
                command=None,
                was_first_write=False,
                audit=None,
            )

        automatic_result = submit_interaction_answer(
            current_state,
            InteractionAnswer(interaction_id=interaction_id, decision=immediate),
            now=command.evaluated_at,
            automatic=True,
        )
        state = automatic_result.state
        events = automatic_result.events
        answer = state.answers[interaction_id]
        resolution_event_sequence = events[-1].sequence
        expected_version = current_state.conversation.version
        if locked.row.version != expected_version:
            raise _conflict(expected_version, locked.row.version)

        lease = command.lease
        self._host._commit_batch(
            conversation_id,
            expected_version,
            state,
            events,
            worker_id=lease.worker_id if lease is not None else None,
            fence=lease.fence if lease is not None else None,
            locked_row=locked.row,
            interaction_meta=InteractionProjectionMeta(
                interaction_id=interaction_id,
                policy_evaluated_at=answer.submitted_at or state.conversation.updated_at,
            ),
        )
        audit = self._persist_interaction_answer(
            conversation_id=conversation_id,
            owner_id=owner_id,
            state=state,
            interaction_id=interaction_id,
            answer=answer,
            interaction_row=locked.interaction_row,
            automatic=True,
            live_rule=matched_rule,
            resolution_event_sequence=resolution_event_sequence,
            suppress_answer_command=False,
        )
        return CommittedInteractionResolution(
            answer=answer,
            command=None,
            was_first_write=True,
            audit=audit,
            committed_state=state,
            committed_events=tuple(events),
        )

    def _commit_explicit_interaction_resolution(
        self,
        *,
        conversation_id: UUID,
        owner_id: str,
        command: ManualInteractionResolution | CancelInteractionResolution,
    ) -> CommittedInteractionResolution:
        iid = command.answer.interaction_id
        locked = self._lock_interaction_for_resolution(
            conversation_id=conversation_id,
            owner_id=owner_id,
            interaction_id=iid,
            lease=command.lease,
        )
        if isinstance(locked, CommittedInteractionResolution):
            return locked

        blocked = approval_is_blocked(locked.state, iid)
        if blocked and command.answer.decision not in {
            None,
            ApprovalDecision.DENY,
            ApprovalDecision.CANCEL,
        }:
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED, "The project command guard denied this command."
            )
        if locked.row.version != command.expected_version:
            raise _conflict(command.expected_version, locked.row.version)

        live_rule: ApprovalRule | None = None
        if isinstance(command, ManualInteractionResolution):
            if command.create_rule is not None:
                locked_interaction = command.state.interactions.get(iid)
                ctx = self._match_context(owner_id, conversation_id, command.state)
                if (
                    command.create_rule.decision is not ApprovalRuleDecision.ALLOW
                    or command.answer.decision is not ApprovalDecision.ALLOW_ONCE
                    or not rule_matches_request(
                        command.create_rule,
                        action=request_action(locked_interaction),
                        tool_name=request_tool_name(locked_interaction),
                        ctx=ctx,
                    )
                ):
                    raise DomainError(
                        ErrorCode.INVALID_STATE,
                        "create-and-allow rule does not match the locked interaction",
                    )
                ApprovalRuleRecord.objects.create(
                    rule_id=command.create_rule.id,
                    principal_id=command.create_rule.principal_id,
                    decision=command.create_rule.decision.value,
                    scope_kind=command.create_rule.scope.kind,
                    scope=_json(command.create_rule.scope),
                    matcher_kind=command.create_rule.matcher.kind,
                    matcher=_json(command.create_rule.matcher),
                    created_at=command.create_rule.created_at,
                    updated_at=command.create_rule.updated_at,
                )
                live_rule = command.create_rule
            elif command.deciding_rule is not None:
                rule_row = (
                    ApprovalRuleRecord.objects.select_for_update()
                    .filter(rule_id=command.deciding_rule.id, principal_id=owner_id)
                    .first()
                )
                if rule_row is None:
                    raise not_found("approval rule")
                live_rule = rule_domain_from_row(rule_row)

        lease = command.lease
        if command.events:
            self._host._commit_batch(
                conversation_id,
                command.expected_version,
                command.state,
                command.events,
                worker_id=lease.worker_id if lease is not None else None,
                fence=lease.fence if lease is not None else None,
                locked_row=locked.row,
            )

        audit = self._persist_interaction_answer(
            conversation_id=conversation_id,
            owner_id=owner_id,
            state=command.state,
            interaction_id=iid,
            answer=command.answer,
            interaction_row=locked.interaction_row,
            automatic=False,
            live_rule=live_rule,
            resolution_event_sequence=command.resolution_event_sequence,
            suppress_answer_command=isinstance(command, CancelInteractionResolution),
        )
        return CommittedInteractionResolution(
            answer=command.answer,
            command=None,
            was_first_write=True,
            audit=audit,
            committed_state=command.state,
            committed_events=tuple(command.events),
        )

    @staticmethod
    def _match_context(
        owner_id: str,
        conversation_id: UUID,
        state: ConversationState,
    ) -> InteractionMatchContext:
        working_directory = (
            state.binding.launch_snapshot.working_directory
            if state.binding and state.binding.launch_snapshot
            else None
        )
        return InteractionMatchContext(
            principal_id=owner_id,
            conversation_id=conversation_id,
            owner_id=owner_id,
            binding=state.binding,
            working_directory=working_directory,
            approval_subject=state.conversation.approval_subject,
        )

    @classmethod
    def _match_and_lock_automatic_rule(
        cls,
        *,
        owner_id: str,
        conversation_id: UUID,
        state: ConversationState,
        interaction: PendingInteraction | None,
    ) -> tuple[ApprovalRule | None, ApprovalRuleDecision | None]:
        """Match principal rules unlocked, then lock and verify the winner.

        Locking only the winning rule keeps concurrent approvals across
        conversations from serializing on every rule of the principal. If the
        winning rule was concurrently edited (decision, scope, or matcher) or
        deleted before we locked it, fall back to locking the principal's rules
        and re-evaluating so precedence, audited rule, and decision always agree.
        """
        action = request_action(interaction)
        tool_name = request_tool_name(interaction)
        ctx = cls._match_context(owner_id, conversation_id, state)
        rules = [
            rule_domain_from_row(rule_row)
            for rule_row in ApprovalRuleRecord.objects.filter(principal_id=owner_id)
        ]
        match = select_matching_rule(rules, action=action, tool_name=tool_name, ctx=ctx)
        if match.rule is None:
            return None, match.decision
        rule_row = (
            ApprovalRuleRecord.objects.select_for_update()
            .filter(rule_id=match.rule.id, principal_id=owner_id)
            .first()
        )
        if rule_row is not None:
            locked = rule_domain_from_row(rule_row)
            if (locked.decision, locked.scope, locked.matcher) == (
                match.rule.decision,
                match.rule.scope,
                match.rule.matcher,
            ):
                return locked, match.decision
        locked_rules = [
            rule_domain_from_row(row)
            for row in ApprovalRuleRecord.objects.select_for_update().filter(principal_id=owner_id)
        ]
        rechecked = select_matching_rule(locked_rules, action=action, tool_name=tool_name, ctx=ctx)
        return rechecked.rule, rechecked.decision

    @staticmethod
    def _persist_interaction_answer(
        *,
        conversation_id: UUID,
        owner_id: str,
        state: ConversationState,
        interaction_id: UUID,
        answer: InteractionAnswer,
        interaction_row: InteractionRecord,
        automatic: bool,
        live_rule: ApprovalRule | None,
        resolution_event_sequence: int,
        suppress_answer_command: bool,
    ) -> InteractionAuditProjection:
        answer_row, audit_row, audit = build_interaction_answer_and_audit(
            conversation_id=conversation_id,
            owner_id=owner_id,
            state=state,
            interaction_id=interaction_id,
            answer=answer,
            raw_correlation=interaction_row.provider_correlation,
            automatic=automatic,
            live_rule=live_rule,
            resolution_event_sequence=resolution_event_sequence,
            suppress_answer_command=suppress_answer_command,
        )
        answer_row.save(force_insert=True)
        audit_row.save(force_insert=True)
        return audit
