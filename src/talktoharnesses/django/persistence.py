"""Django ORM implementation of the asynchronous persistence boundary."""

from __future__ import annotations

import functools
from collections.abc import Callable, Collection, Coroutine, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar, cast, overload
from uuid import UUID, uuid4

from asgiref.sync import sync_to_async
from django.db import connection, models, transaction
from django.db.models.functions import Coalesce, Now, StrIndex, Substr
from django.utils.dateparse import parse_datetime
from pydantic import BaseModel
from tth_types.model_calls import ModelCallSections, TurnModelCalls, TurnModelCallsReport

from talktoharnesses.application.cursors import (
    clamp_page_limit,
    decode_search_cursor,
    encode_cursor,
    encode_search_cursor,
)
from talktoharnesses.application.handoff import (
    HandoffDocument,
    HandoffMark,
    HandoffMessage,
    HandoffTool,
    handoff_sort_key,
)
from talktoharnesses.application.persistence import (
    ClaimedCommand,
    ConversationOwnership,
    LostLease,
    PruneResult,
    RecoveryAttempt,
    SwitchPreparation,
    merge_command_progress,
)
from talktoharnesses.application.search_query import (
    BODY_PHRASE_CAP,
    BODY_PHRASE_POINTS,
    BODY_TERM_CAP,
    BODY_TERM_POINTS,
    TITLE_CLAUSE_POINTS,
    TITLE_TERM_CAP,
    TITLE_TERM_POINTS,
    SearchQuery,
    build_snippet,
    escape_fts5_token,
    parse_search_query,
)
from talktoharnesses.application.usage_totals import (
    TOKEN_FIELDS,
    summarize_conversation_usage,
)
from talktoharnesses.domain.approval_matching import (
    InteractionMatchContext,
    rule_matches_request,
    select_matching_rule,
)
from talktoharnesses.domain.enums import (
    TERMINAL_TURN_STATUSES,
    ApprovalDecision,
    ApprovalRuleDecision,
    CommandStatus,
    ConversationStatus,
    ErrorCode,
    HarnessKind,
    InteractionKind,
    InteractionStatus,
    MessageRole,
    ObservedDeliveryPhase,
    ProcessStatus,
    RecoveryAction,
    RecoveryReasonCode,
    RecoveryResultCode,
    RecoveryTrigger,
    ToolOutcome,
    TurnStatus,
)
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import ConversationEvent, event_turn_id
from talktoharnesses.domain.models import (
    ActivityProjection,
    ApprovalAction,
    ApprovalMatcher,
    ApprovalRequestPayload,
    ApprovalRule,
    ApprovalRuleProjection,
    ApprovalRuleScope,
    CanonicalToolResult,
    Command,
    CommandProjection,
    ConversationDetail,
    ConversationSearchHit,
    ConversationShell,
    ConversationSnapshot,
    HarnessCapabilities,
    HarnessInstance,
    HarnessProbeProjection,
    HarnessProjection,
    InteractionAnswer,
    InteractionAuditProjection,
    InteractionProjection,
    InteractionResolutionResult,
    LaunchSnapshot,
    MessageProjection,
    Page,
    PlanProjection,
    ProcessRecord,
    RetentionPolicyProjection,
    RetentionPreviewProjection,
    ToolProjection,
    TurnProjection,
    TurnUsageProjection,
)
from talktoharnesses.domain.transitions import (
    ConversationState,
    interrupt_turn,
    mark_requires_recreation,
    rotate_session,
    submit_interaction_answer,
)
from talktoharnesses.domain.turn_summaries import (
    TURN_SUMMARY_PROMPT_CHARS,
    ConversationUsage,
    TurnSummaries,
    TurnSummaryQuery,
)

from . import model_call_store
from .models import (
    ActivityRecord,
    ApprovalRuleRecord,
    CommandRecord,
    ConversationAggregate,
    ConversationBindingRecord,
    ConversationEventRecord,
    HarnessRecord,
    InteractionAnswerRecord,
    InteractionAuditRecord,
    InteractionRecord,
    LaunchHistory,
    MessageRecord,
    PlanRecord,
    RecoveryAttemptRecord,
    RetentionPolicyRecord,
    RuntimeProcess,
    SearchDocument,
    ToolRecord,
    TurnRecord,
    UsageRecordRow,
    WorkerLeaseRecord,
)
from .projections import (
    activity_from_row,
    apply_asc_datetime_cursor,
    apply_desc_datetime_cursor,
    apply_desc_int_cursor,
    harness_from_row,
    interaction_from_row,
    message_from_row,
    not_found,
    plan_from_row,
    probe_from_row,
    shell_from_row,
    tool_from_row,
    turn_from_row,
    turn_summary_from_row,
    usage_from_row,
)

# Chunk size for bulk-inserting copied turns/messages/tools on import or fork.
# Stays well below PostgreSQL's 65,535 bind-parameter limit per statement.
_IMPORT_BULK_BATCH_SIZE = 500
_SQLITE_SUPERVISOR_SLOT = "sqlite-supervisor"
_ACTIVE_RECOVERY_STATUSES = (
    ConversationStatus.RUNNING.value,
    ConversationStatus.WAITING.value,
    ConversationStatus.BACKGROUND_ACTIVE.value,
)
_RENEWABLE_COMMAND_STATUSES = (
    CommandStatus.CLAIMED.value,
    CommandStatus.DELIVERY_STARTED.value,
    CommandStatus.DELIVERED.value,
)
# A delivery that reached the harness, or may have: its turn may still run.
_IN_FLIGHT_COMMAND_STATUSES = (
    CommandStatus.DELIVERY_STARTED.value,
    CommandStatus.DELIVERED.value,
)
# The command row's columns that follow its data (all but the key).
_SETTLED_COMMAND_FIELDS = (
    "status",
    "worker_id",
    "lease_expires_at",
    "target_turn_id",
    "recovery_attempt_id",
    "data",
)


_AsyncMethodT = TypeVar("_AsyncMethodT", bound=Callable[..., Coroutine[Any, Any, Any]])


@overload
def _db_thread(target: _AsyncMethodT, /) -> _AsyncMethodT: ...


@overload
def _db_thread(target: str, /) -> Callable[[_AsyncMethodT], _AsyncMethodT]: ...


def _db_thread(
    target: _AsyncMethodT | str, /
) -> _AsyncMethodT | Callable[[_AsyncMethodT], _AsyncMethodT]:
    """Run the decorated coroutine's synchronous twin on the DB thread.

    The decorated ``async def`` is a typed signature only (body ``...``); calls are
    forwarded unchanged to ``self.<twin>`` via ``sync_to_async``. The twin defaults
    to ``_<name>``; pass a string to name it explicitly.
    """

    def decorate(method: _AsyncMethodT, twin: str) -> _AsyncMethodT:
        @functools.wraps(method)
        async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            sync_twin: Callable[..., Any] = getattr(self, twin)
            return await sync_to_async(sync_twin, thread_sensitive=True)(*args, **kwargs)

        return cast(_AsyncMethodT, wrapper)

    if isinstance(target, str):
        return lambda method: decorate(method, target)
    return decorate(target, "_" + target.__name__)


def _json(model: BaseModel) -> dict[str, object]:
    return model.model_dump(mode="json")


_SNAPSHOT_READ_ATTEMPTS = 3


ModelT = TypeVar("ModelT", bound=BaseModel)


def _load(model: type[ModelT], value: object) -> ModelT:
    # Rows hold ``model_dump(mode="json")`` output. Domain models are strict, so
    # validate in lax mode to accept the serialized UUID/enum/datetime forms
    # without re-encoding the row to JSON text first.
    return model.model_validate(value, strict=False)


def _insert_events(
    conversation_id: UUID,
    events: Sequence[ConversationEvent],
    state: ConversationState,
) -> None:
    """Insert committed event rows with their turn link for turn-owned deletion."""
    interaction_turn_ids = {
        interaction_id: interaction.turn_id
        for interaction_id, interaction in state.interactions.items()
    }
    ConversationEventRecord.objects.bulk_create(
        [
            ConversationEventRecord(
                event_id=event.event_id,
                conversation_id=conversation_id,
                sequence=event.sequence,
                timestamp=event.timestamp,
                type=event.type,
                payload=_json(event),
                turn_id=event_turn_id(event, interaction_turn_ids),
            )
            for event in events
        ]
    )


def _sql_occurrences(column: str, value: str, params: list[Any]) -> str:
    """Compile the shared complete-token occurrence definition."""
    target = f" {value} "
    params.extend((target, target))
    padded = f"(' ' || COALESCE({column}, '') || ' ')"
    return f"((LENGTH({padded}) - LENGTH(REPLACE({padded}, %s, ''))) / LENGTH(%s))"


def _sql_rank(query: SearchQuery, params: list[Any]) -> str:
    """Compile the fixed public rank formula from its shared constants."""
    cap = "LEAST" if connection.vendor == "postgresql" else "MIN"
    terms: list[str] = []
    for clause in query.positive:
        title_clause = _sql_occurrences("d.search_title", clause.normalized, params)
        terms.append(f"CASE WHEN {title_clause} > 0 THEN {TITLE_CLAUSE_POINTS} ELSE 0 END")
        for token in clause.tokens:
            title_term = _sql_occurrences("d.search_title", token, params)
            terms.append(f"{TITLE_TERM_POINTS} * {cap}({TITLE_TERM_CAP}, {title_term})")
            body_term = _sql_occurrences("d.search_body", token, params)
            terms.append(f"{BODY_TERM_POINTS} * {cap}({BODY_TERM_CAP}, {body_term})")
        if clause.is_phrase:
            body_phrase = _sql_occurrences("d.search_body", clause.normalized, params)
            terms.append(f"{BODY_PHRASE_POINTS} * {cap}({BODY_PHRASE_CAP}, {body_phrase})")
    return " + ".join(terms)


def _conflict(expected: int, actual: int) -> DomainError:
    return DomainError(
        ErrorCode.OPTIMISTIC_CONFLICT,
        "optimistic concurrency conflict",
        details={"expected": expected, "actual": actual},
    )


def _db_now() -> datetime:
    """Read the database clock used by all lease comparisons and expiries."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT statement_timestamp()"
            if connection.vendor == "postgresql"
            else "SELECT STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW')"
        )
        value = cursor.fetchone()[0]
    return _db_datetime(value)


def _db_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    parsed = parse_datetime(str(value))
    if parsed is None:
        raise RuntimeError("database returned an invalid timestamp")
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _locked_aggregates() -> models.QuerySet[ConversationAggregate]:
    """Aggregate rows locked for update, each read with the database clock.

    ``db_now`` lets the owner check compare leases without a second query.
    """
    return ConversationAggregate.objects.select_for_update().annotate(db_now=Now())


_LEASE_COLUMNS = (
    "conversation_id",
    "runtime_worker_id",
    "runtime_fence",
    "runtime_lease_expires_at",
)

_COMMIT_COLUMNS = (
    *_LEASE_COLUMNS,
    "version",
    "next_event_sequence",
    "deleted_at",
)


def _holds_expired_history(cutoff: datetime) -> models.Exists:
    """Whether a conversation row holds a turn retention would prune at ``cutoff``.

    An ended turn completed at or before it (``is_terminal_turn_expired``),
    or a waiting turn begun at or before it (``is_waiting_turn_expired``):
    the active turn's row carries its status. Callers still classify the
    state, which may block the prune.
    """
    return models.Exists(
        TurnRecord.objects.filter(conversation_id=models.OuterRef("conversation_id"))
        .annotate(began=Coalesce("started_at", "created_at"))
        .filter(
            models.Q(
                status__in=[status.value for status in TERMINAL_TURN_STATUSES],
                completed_at__lte=cutoff,
            )
            | models.Q(status=TurnStatus.WAITING.value, began__lte=cutoff)
        )
    )


def _locked_leases() -> models.QuerySet[ConversationAggregate]:
    """Locked aggregate rows with only their lease columns, for owner checks
    and lease writes: the state blob stays in the database."""
    return _locked_aggregates().only(*_LEASE_COLUMNS)


def _locked_for_commit() -> models.QuerySet[ConversationAggregate]:
    """Locked aggregate rows with only the columns commit checks need:
    neither the state blob nor unused shell columns are read."""
    return _locked_aggregates().only(*_COMMIT_COLUMNS)


def _upsert_command_rows(conversation_id: UUID, commands: Sequence[Command]) -> None:
    """Insert or overwrite command rows by id in one statement."""
    if not commands:
        return
    CommandRecord.objects.bulk_create(
        [
            CommandRecord(
                conversation_id=conversation_id,
                idempotency_key=command.idempotency_key,
                **DjangoPersistence._command_values(command),
            )
            for command in commands
        ],
        update_conflicts=True,
        unique_fields=("command_id",),
        update_fields=(
            "conversation",
            "idempotency_key",
            "status",
            "worker_id",
            "lease_expires_at",
            "target_turn_id",
            "recovery_attempt_id",
            "data",
        ),
    )


def _stale_owner(*, conversation_id: UUID | None = None) -> DomainError:
    details: dict[str, object] = {}
    if conversation_id is not None:
        details["conversation_id"] = str(conversation_id)
    return DomainError(ErrorCode.STALE_OWNER, "stale conversation owner", details=details)


def mark_processes_orphaned(conversation_ids: UUID | Collection[UUID], *, now: datetime) -> None:
    """Mark starting/running process incarnations orphaned on takeover."""
    ids = (conversation_ids,) if isinstance(conversation_ids, UUID) else conversation_ids
    RuntimeProcess.objects.filter(
        conversation_id__in=ids,
        status__in=(ProcessStatus.STARTING.value, ProcessStatus.RUNNING.value),
    ).update(status=ProcessStatus.ORPHANED.value, orphaned_at=now)


def _rule_projection(rule: ApprovalRule) -> ApprovalRuleProjection:
    return ApprovalRuleProjection(
        id=rule.id,
        principal_id=rule.principal_id,
        decision=rule.decision,
        scope=rule.scope,
        matcher=rule.matcher,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


def _rule_from_row(row: ApprovalRuleRecord) -> ApprovalRuleProjection:
    return _rule_projection(_rule_domain_from_row(row))


def _rule_domain_from_row(row: ApprovalRuleRecord) -> ApprovalRule:
    from pydantic import TypeAdapter

    scope = cast(
        ApprovalRuleScope,
        TypeAdapter(ApprovalRuleScope).validate_python(row.scope, strict=False),
    )
    matcher = cast(
        ApprovalMatcher,
        TypeAdapter(ApprovalMatcher).validate_python(row.matcher, strict=False),
    )
    return ApprovalRule(
        id=row.rule_id,
        principal_id=row.principal_id,
        decision=ApprovalRuleDecision(row.decision),
        scope=scope,
        matcher=matcher,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _audit_from_row(row: InteractionAuditRecord) -> InteractionAuditProjection:
    from pydantic import TypeAdapter

    scope = (
        cast(
            ApprovalRuleScope,
            TypeAdapter(ApprovalRuleScope).validate_python(row.rule_scope, strict=False),
        )
        if row.rule_scope is not None
        else None
    )
    matcher = (
        cast(
            ApprovalMatcher,
            TypeAdapter(ApprovalMatcher).validate_python(row.rule_matcher, strict=False),
        )
        if row.rule_matcher is not None
        else None
    )
    action = (
        cast(
            ApprovalAction,
            TypeAdapter(ApprovalAction).validate_python(row.request_action, strict=False),
        )
        if row.request_action is not None
        else None
    )
    return InteractionAuditProjection(
        id=row.audit_id,
        principal_id=row.principal_id,
        interaction_id=row.interaction_id,
        conversation_id=row.conversation_id,
        turn_id=row.turn_id,
        kind=InteractionKind(row.kind),
        decision=ApprovalDecision(row.decision) if row.decision else None,
        answers=row.answers,
        automatic=row.automatic,
        created_at=row.created_at,
        provider_kind=HarnessKind(row.provider_kind) if row.provider_kind else None,
        provider_request_ids={str(k): str(v) for k, v in (row.provider_request_ids or {}).items()},
        deciding_rule_id=row.deciding_rule_id_copy,
        rule_decision=ApprovalRuleDecision(row.rule_decision) if row.rule_decision else None,
        rule_scope=scope,
        rule_matcher=matcher,
        request_action=action,
    )


def _request_action(interaction: object) -> ApprovalAction | None:
    from talktoharnesses.domain.models import ApprovalRequestPayload, PendingInteraction

    if not isinstance(interaction, PendingInteraction):
        return None
    if isinstance(interaction.request, ApprovalRequestPayload):
        return interaction.request.action
    return None


def _request_tool_name(interaction: object) -> str | None:
    """The tool an approval asks to call, which an MCP server's rule matches."""
    from talktoharnesses.domain.models import ApprovalRequestPayload, PendingInteraction

    if isinstance(interaction, PendingInteraction) and isinstance(
        interaction.request, ApprovalRequestPayload
    ):
        return interaction.request.tool_name
    return None


class DjangoPersistence:
    """Production repository for SQLite and PostgreSQL.

    Synchronous transaction bodies run through asgiref's thread-sensitive
    bridge so Django connections and atomic blocks stay on one worker thread.
    """

    @_db_thread
    async def get_snapshot(self, conversation_id: UUID, owner_id: str) -> ConversationState: ...

    def _get_snapshot(self, conversation_id: UUID, owner_id: str) -> ConversationState:
        try:
            row = ConversationAggregate.objects.get(
                conversation_id=conversation_id,
                owner_id=owner_id,
                deleted_at__isnull=True,
            )
        except ConversationAggregate.DoesNotExist as exc:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "conversation not found",
                details={"conversation_id": str(conversation_id)},
            ) from exc
        return _load(ConversationState, row.state)

    @_db_thread
    async def get_worker_snapshot(self, conversation_id: UUID) -> ConversationState: ...

    def _get_worker_snapshot(self, conversation_id: UUID) -> ConversationState:
        try:
            row = ConversationAggregate.objects.get(conversation_id=conversation_id)
        except ConversationAggregate.DoesNotExist as exc:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "conversation not found",
                details={"conversation_id": str(conversation_id)},
            ) from exc
        state = _load(ConversationState, row.state)
        # The aggregate blob's command copies go stale the moment a worker
        # writes delivery progress through update_command; overlay the rows so
        # delivery guards and recovery classification see the durable truth.
        if state.commands:
            records = CommandRecord.objects.filter(command_id__in=list(state.commands))
            overlay = {record.command_id: _load(Command, record.data) for record in records}
            if overlay:
                state = state.model_copy(update={"commands": {**state.commands, **overlay}})
        return state

    @_db_thread
    async def save_snapshot(self, state: ConversationState) -> ConversationState: ...

    @transaction.atomic
    def _save_snapshot(self, state: ConversationState) -> ConversationState:
        from talktoharnesses.django.materialize import materialize_projections

        cid = state.conversation.id
        row = ConversationAggregate.objects.select_for_update().filter(conversation_id=cid).first()
        if row is None:
            ConversationAggregate.objects.create(**self._aggregate_values(state))
            materialize_projections(state, ())
            return state
        expected = state.conversation.version - 1
        if row.version != expected:
            if row.version == state.conversation.version and row.state == _json(state):
                return state
            raise _conflict(expected, row.version)
        self._store_aggregate(row, state)
        materialize_projections(state, ())
        return state

    @_db_thread
    async def accept_command(self, command: Command) -> Command: ...

    @transaction.atomic
    def _accept_command(self, command: Command) -> Command:
        row, created = CommandRecord.objects.get_or_create(
            conversation_id=command.conversation_id,
            idempotency_key=command.idempotency_key,
            defaults=self._command_values(command),
        )
        return command if created else _load(Command, row.data)

    @_db_thread
    async def claim_commands(
        self,
        worker_id: str,
        limit: int,
        *,
        lease_duration: float,
    ) -> Sequence[ClaimedCommand]: ...

    @transaction.atomic
    def _claim_commands(
        self,
        worker_id: str,
        limit: int,
        lease_duration: float,
    ) -> tuple[ClaimedCommand, ...]:
        # The poll reads the database clock with its candidates, so an idle
        # poll is this one query; the claim index serves both status terms.
        query = (
            CommandRecord.objects.filter(
                models.Q(status=CommandStatus.ACCEPTED.value)
                | models.Q(
                    status=CommandStatus.CLAIMED.value,
                    lease_expires_at__lt=Now(),
                    data__delivery_started_at=None,
                )
            )
            .annotate(db_now=Now())
            .order_by("command_id")
        )
        if connection.vendor == "postgresql":
            query = query.select_for_update(skip_locked=True)
        else:
            query = query.select_for_update()
        rows = list(query[:limit])
        if not rows:
            return ()
        now = _db_datetime(getattr(rows[0], "db_now", None))
        lease_expires = now + timedelta(seconds=lease_duration)
        claimed: list[ClaimedCommand] = []
        claimed_rows: list[CommandRecord] = []
        # Commands of one conversation share its ownership: it is settled
        # once per batch (a second claim would only renew the same lease).
        fences: dict[UUID, int | None] = {}
        for row in rows:
            if row.conversation_id not in fences:
                fences[row.conversation_id] = self._acquire_conversation_owner(
                    row.conversation_id,
                    worker_id,
                    lease_duration=lease_duration,
                    now=now,
                )
            fence = fences[row.conversation_id]
            if fence is None:
                continue
            stored = _load(Command, row.data)
            command = stored.model_copy(
                update={
                    "status": CommandStatus.CLAIMED,
                    "worker_id": worker_id,
                    "attempts": stored.attempts + 1,
                    "lease_expires_at": lease_expires,
                }
            )
            row.status = command.status.value
            row.worker_id = worker_id
            row.lease_expires_at = lease_expires
            row.data = _json(command)
            claimed_rows.append(row)
            claimed.append(ClaimedCommand(command=command, fence=fence))
        if claimed_rows:
            CommandRecord.objects.bulk_update(
                claimed_rows, ("status", "worker_id", "lease_expires_at", "data")
            )
        return tuple(claimed)

    async def renew_command_lease(
        self,
        command_id: UUID,
        worker_id: str,
        *,
        lease_duration: float,
        fence: int | None = None,
    ) -> None:
        await sync_to_async(self._renew_command_lease, thread_sensitive=True)(
            command_id, worker_id, lease_duration, fence
        )

    @transaction.atomic
    def _renew_command_lease(
        self,
        command_id: UUID,
        worker_id: str,
        lease_duration: float,
        fence: int | None,
    ) -> None:
        expires_at = _db_now() + timedelta(seconds=lease_duration)
        row = CommandRecord.objects.filter(
            command_id=command_id,
            worker_id=worker_id,
            status__in=_RENEWABLE_COMMAND_STATUSES,
        ).first()
        if row is None:
            raise DomainError(ErrorCode.INVALID_STATE, "command lease not found for worker")
        if fence is not None:
            self._require_conversation_owner(row.conversation_id, worker_id, fence)
        command = _load(Command, row.data).model_copy(update={"lease_expires_at": expires_at})
        row.lease_expires_at = expires_at
        row.data = _json(command)
        row.save(update_fields=("lease_expires_at", "data"))

    @_db_thread
    async def update_command(
        self,
        command: Command,
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Command: ...

    @transaction.atomic
    def _update_command(
        self,
        command: Command,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Command:
        if worker_id is not None or fence is not None:
            self._require_conversation_owner(command.conversation_id, worker_id, fence)
        row = CommandRecord.objects.select_for_update().filter(command_id=command.id).first()
        if row is None:
            raise DomainError(ErrorCode.INVALID_STATE, "command not found")
        merged = merge_command_progress(_load(Command, row.data), command)
        CommandRecord.objects.filter(command_id=command.id).update(**self._command_values(merged))
        return merged

    async def commit_event_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        return await self.commit_turn_batch(
            conversation_id,
            expected_version,
            state,
            events,
            (),
            worker_id=worker_id,
            fence=fence,
        )

    @_db_thread
    async def commit_turn_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command] = (),
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]: ...

    @transaction.atomic
    def _commit_turn_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command] = (),
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        committed = self._commit_batch(
            conversation_id, expected_version, state, events, worker_id=worker_id, fence=fence
        )
        self._settle_commands(commands)
        return committed

    @_db_thread
    async def commit_runtime_lifecycle(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        process: ProcessRecord | None,
        launch_history_entry: LaunchSnapshot | None,
        events: Sequence[ConversationEvent],
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]: ...

    @transaction.atomic
    def _commit_runtime_lifecycle(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        process: ProcessRecord | None,
        launch_history_entry: LaunchSnapshot | None,
        events: Sequence[ConversationEvent],
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        return self._commit_batch(
            conversation_id,
            expected_version,
            state,
            events,
            process=process,
            launch_history_entry=launch_history_entry,
            worker_id=worker_id,
            fence=fence,
        )

    def _lock_aggregate_for_commit(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        worker_id: str | None,
        fence: int | None,
        locked_row: ConversationAggregate | None = None,
    ) -> ConversationAggregate:
        """Lock the aggregate row and run every optimistic-concurrency check.

        ``locked_row`` is the row when the caller holds its lock already in
        this transaction; it is checked without being read again.
        """
        row = (
            locked_row
            if locked_row is not None
            else _locked_for_commit().filter(conversation_id=conversation_id).first()
        )
        if row is None:
            raise DomainError(ErrorCode.INVALID_STATE, "conversation not found")
        self._require_owner_on_row(row, worker_id, fence)
        if row.version != expected_version:
            raise _conflict(expected_version, row.version)
        if state.conversation.id != conversation_id:
            raise DomainError(ErrorCode.INVALID_STATE, "aggregate belongs to another conversation")
        expected_sequence = row.next_event_sequence
        for event in events:
            if event.conversation_id != conversation_id or event.sequence != expected_sequence:
                raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "event sequence conflict")
            expected_sequence += 1
        if state.conversation.next_event_sequence != expected_sequence:
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "aggregate sequence conflict")
        return row

    def _commit_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        commands: Sequence[Command] = (),
        process: ProcessRecord | None = None,
        launch_history_entry: LaunchSnapshot | None = None,
        worker_id: str | None = None,
        fence: int | None = None,
        locked_row: ConversationAggregate | None = None,
    ) -> Sequence[ConversationEvent]:
        """Shared commit body: OCC checks, aggregate, process/launch, events, projections.

        Must run inside a transaction. ``commands`` are upserted as-is; callers
        that need progress merging settle them separately via ``_settle_command``.
        ``locked_row`` is the aggregate row when the caller locked it already.
        """
        row = self._lock_aggregate_for_commit(
            conversation_id, expected_version, state, events, worker_id, fence, locked_row
        )
        self._store_aggregate(row, state)
        if process is not None:
            process_row, _ = RuntimeProcess.objects.update_or_create(
                process_id=process.id,
                defaults={
                    "conversation_id": process.conversation_id,
                    "binding_id": process.binding_id,
                    "status": process.status.value,
                    "pid": process.pid,
                    "started_at": process.started_at,
                    "exited_at": process.exited_at,
                    "orphaned_at": process.orphaned_at,
                    "exit_code": process.exit_code,
                    "redacted_stderr_tail": process.redacted_stderr_tail,
                },
            )
            if launch_history_entry is not None:
                launch_json = _json(launch_history_entry)
                launch, created = LaunchHistory.objects.get_or_create(
                    process=process_row,
                    defaults={
                        "conversation_id": conversation_id,
                        "launch": launch_json,
                    },
                )
                if not created and launch.launch != launch_json:
                    raise DomainError(ErrorCode.INVALID_STATE, "launch history is immutable")
        elif launch_history_entry is not None:
            raise DomainError(ErrorCode.INVALID_STATE, "launch history requires a process")

        _insert_events(conversation_id, events, state)
        _upsert_command_rows(conversation_id, commands)
        from talktoharnesses.django.materialize import materialize_projections

        materialize_projections(state, events)
        return events

    @_db_thread
    async def replay(
        self,
        conversation_id: UUID,
        after_sequence: int,
        event_count_limit: int,
        byte_limit: int,
    ) -> Sequence[ConversationEvent]: ...

    def _replay(
        self,
        conversation_id: UUID,
        after_sequence: int,
        event_count_limit: int,
        byte_limit: int,
    ) -> Sequence[ConversationEvent]:
        rows = ConversationEventRecord.objects.filter(
            conversation_id=conversation_id,
            sequence__gt=after_sequence,
        ).order_by("sequence")[:event_count_limit]
        events: list[ConversationEvent] = []
        size = 0
        for row in rows:
            event = _load(ConversationEvent, row.payload)
            encoded_size = len(event.model_dump_json().encode("utf-8"))
            if events and size + encoded_size > byte_limit:
                break
            if encoded_size > byte_limit:
                break
            events.append(event)
            size += encoded_size
        return tuple(events)

    @_db_thread
    async def commit_interaction_request(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        interaction_id: UUID,
        provider_correlation: dict[str, str] | None = None,
        request_event_sequence: int,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]: ...

    @transaction.atomic
    def _commit_interaction_request(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        interaction_id: UUID,
        provider_correlation: dict[str, str] | None = None,
        request_event_sequence: int,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        committed = self._commit_batch(
            conversation_id,
            expected_version,
            state,
            events,
            worker_id=worker_id,
            fence=fence,
        )
        InteractionRecord.objects.filter(interaction_id=interaction_id).update(
            provider_correlation=provider_correlation or {},
            request_event_sequence=request_event_sequence,
        )
        return committed

    @_db_thread
    async def commit_interaction_resolution(
        self,
        conversation_id: UUID,
        owner_id: str,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        answer: InteractionAnswer,
        *,
        automatic: bool = False,
        create_rule: ApprovalRule | None = None,
        deciding_rule: ApprovalRule | None = None,
        provider_kind: str | None = None,
        provider_request_ids: dict[str, str] | None = None,
        resolution_event_sequence: int,
        mark_policy_evaluated: bool = False,
        interaction_id: UUID | None = None,
        suppress_answer_command: bool = False,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> InteractionResolutionResult: ...

    @transaction.atomic
    def _commit_interaction_resolution(
        self,
        conversation_id: UUID,
        owner_id: str,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        answer: InteractionAnswer,
        *,
        automatic: bool = False,
        create_rule: ApprovalRule | None = None,
        deciding_rule: ApprovalRule | None = None,
        provider_kind: str | None = None,
        provider_request_ids: dict[str, str] | None = None,
        resolution_event_sequence: int,
        mark_policy_evaluated: bool = False,
        interaction_id: UUID | None = None,
        suppress_answer_command: bool = False,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> InteractionResolutionResult:
        iid = interaction_id or answer.interaction_id
        existing = InteractionAnswerRecord.objects.filter(interaction_id=iid).first()
        if existing is not None:
            stored = _load(InteractionAnswer, existing.data)
            return InteractionResolutionResult(
                answer=stored,
                command=None,
                was_first_write=False,
                audit=None,
            )

        row = (
            _locked_aggregates().filter(conversation_id=conversation_id, owner_id=owner_id).first()
        )
        if row is None:
            raise not_found("conversation")
        self._require_owner_on_row(row, worker_id, fence)
        existing = InteractionAnswerRecord.objects.filter(interaction_id=iid).first()
        if existing is not None:
            stored = _load(InteractionAnswer, existing.data)
            return InteractionResolutionResult(
                answer=stored,
                command=None,
                was_first_write=False,
                audit=None,
            )

        current_state = _load(ConversationState, row.state)
        interaction_row = (
            InteractionRecord.objects.select_for_update().filter(interaction_id=iid).first()
        )
        if interaction_row is None:
            raise not_found("interaction")

        from talktoharnesses.django.sandbox_policies import approval_is_blocked

        blocked = approval_is_blocked(current_state, iid)
        if (
            blocked
            and not automatic
            and answer.decision
            not in {
                None,
                ApprovalDecision.DENY,
                ApprovalDecision.CANCEL,
            }
        ):
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED, "The project command guard denied this command."
            )
        if automatic:
            interaction = current_state.interactions.get(iid)
            action = _request_action(interaction)
            rules = [
                _rule_domain_from_row(rule_row)
                for rule_row in ApprovalRuleRecord.objects.select_for_update().filter(
                    principal_id=owner_id
                )
            ]
            working_directory = (
                current_state.binding.launch_snapshot.working_directory
                if current_state.binding and current_state.binding.launch_snapshot
                else None
            )
            match = select_matching_rule(
                rules,
                action=action,
                tool_name=_request_tool_name(interaction),
                ctx=InteractionMatchContext(
                    principal_id=owner_id,
                    conversation_id=conversation_id,
                    owner_id=owner_id,
                    binding=current_state.binding,
                    working_directory=working_directory,
                    approval_subject=current_state.conversation.approval_subject,
                ),
            )
            immediate = None
            if blocked:
                immediate = ApprovalDecision.DENY
            elif match.decision is ApprovalRuleDecision.ALLOW:
                immediate = ApprovalDecision.ALLOW_ONCE
            elif match.decision is ApprovalRuleDecision.DENY:
                immediate = ApprovalDecision.DENY
            available = (
                interaction.request.available_decisions
                if interaction is not None
                and isinstance(interaction.request, ApprovalRequestPayload)
                else ()
            )
            if (
                immediate is None
                or immediate not in available
                or (match.rule is None and not blocked)
            ):
                interaction_row.policy_evaluated_at = current_state.conversation.updated_at
                interaction_row.save(update_fields=("policy_evaluated_at",))
                return InteractionResolutionResult(
                    answer=answer,
                    command=None,
                    was_first_write=False,
                    audit=None,
                )
            automatic_result = submit_interaction_answer(
                current_state,
                InteractionAnswer(interaction_id=iid, decision=immediate),
                now=answer.submitted_at or state.conversation.updated_at,
                automatic=True,
            )
            state = automatic_result.state
            events = automatic_result.events
            answer = state.answers[iid]
            resolution_event_sequence = events[-1].sequence
            deciding_rule = None if blocked else match.rule
            expected_version = current_state.conversation.version

        if row.version != expected_version:
            raise _conflict(expected_version, row.version)

        live_rule: ApprovalRule | None = deciding_rule
        if create_rule is not None:
            ApprovalRuleRecord.objects.create(
                rule_id=create_rule.id,
                principal_id=create_rule.principal_id,
                decision=create_rule.decision.value,
                scope_kind=create_rule.scope.kind,
                scope=_json(create_rule.scope),
                matcher_kind=create_rule.matcher.kind,
                matcher=_json(create_rule.matcher),
                created_at=create_rule.created_at,
                updated_at=create_rule.updated_at,
            )
            live_rule = create_rule
        elif deciding_rule is not None:
            rule_row = (
                ApprovalRuleRecord.objects.select_for_update()
                .filter(rule_id=deciding_rule.id, principal_id=owner_id)
                .first()
            )
            if rule_row is None:
                raise not_found("approval rule")
            live_rule = _rule_domain_from_row(rule_row)

        locked_interaction = state.interactions.get(iid)
        if create_rule is not None:
            ctx = InteractionMatchContext(
                principal_id=owner_id,
                conversation_id=conversation_id,
                owner_id=owner_id,
                binding=state.binding,
                working_directory=(
                    state.binding.launch_snapshot.working_directory
                    if state.binding and state.binding.launch_snapshot
                    else None
                ),
                approval_subject=state.conversation.approval_subject,
            )
            if (
                create_rule.decision is not ApprovalRuleDecision.ALLOW
                or answer.decision is not ApprovalDecision.ALLOW_ONCE
                or not rule_matches_request(
                    create_rule,
                    action=_request_action(locked_interaction),
                    tool_name=_request_tool_name(locked_interaction),
                    ctx=ctx,
                )
            ):
                raise DomainError(
                    ErrorCode.INVALID_STATE,
                    "create-and-allow rule does not match the locked interaction",
                )

        if events:
            self._commit_batch(
                conversation_id,
                expected_version,
                state,
                events,
                worker_id=worker_id,
                fence=fence,
                locked_row=row,
            )
        elif mark_policy_evaluated:
            InteractionRecord.objects.filter(interaction_id=iid).update(
                policy_evaluated_at=state.conversation.updated_at
            )
            return InteractionResolutionResult(
                answer=answer,
                command=None,
                was_first_write=False,
                audit=None,
            )

        audit = self._persist_interaction_answer(
            conversation_id=conversation_id,
            owner_id=owner_id,
            state=state,
            interaction_id=iid,
            answer=answer,
            interaction_row=interaction_row,
            automatic=automatic,
            live_rule=live_rule,
            provider_kind=provider_kind,
            provider_request_ids=provider_request_ids,
            resolution_event_sequence=resolution_event_sequence,
            suppress_answer_command=suppress_answer_command,
        )
        if mark_policy_evaluated or automatic:
            InteractionRecord.objects.filter(interaction_id=iid).update(
                policy_evaluated_at=answer.submitted_at or state.conversation.updated_at
            )
        return InteractionResolutionResult(
            answer=answer,
            command=None,
            was_first_write=True,
            audit=audit,
        )

    def _persist_interaction_answer(
        self,
        *,
        conversation_id: UUID,
        owner_id: str,
        state: ConversationState,
        interaction_id: UUID,
        answer: InteractionAnswer,
        interaction_row: InteractionRecord,
        automatic: bool,
        live_rule: ApprovalRule | None,
        provider_kind: str | None,
        provider_request_ids: dict[str, str] | None,
        resolution_event_sequence: int,
        suppress_answer_command: bool,
    ) -> InteractionAuditProjection:
        interaction = state.interactions.get(interaction_id)
        correlation = {
            str(key): str(value)
            for key, value in (interaction_row.provider_correlation or {}).items()
        }
        if provider_request_ids:
            correlation.update(provider_request_ids)
        resolved_provider_kind = provider_kind
        if resolved_provider_kind is None and state.binding is not None:
            resolved_provider_kind = state.binding.kind.value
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
            provider_kind=(HarnessKind(resolved_provider_kind) if resolved_provider_kind else None),
            provider_request_ids=correlation,
            deciding_rule_id=live_rule.id if live_rule else None,
            rule_decision=live_rule.decision if live_rule else None,
            rule_scope=live_rule.scope if live_rule else None,
            rule_matcher=live_rule.matcher if live_rule else None,
            request_action=_request_action(interaction),
        )
        InteractionAnswerRecord.objects.create(
            interaction_id=interaction_id,
            conversation_id=conversation_id,
            data=_json(answer),
            submitted_at=answer.submitted_at,
            resolution_event_sequence=resolution_event_sequence,
            released_at=None,
            answer_command_suppressed=suppress_answer_command,
        )
        InteractionAuditRecord.objects.create(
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
        return audit

    @_db_thread
    async def release_interaction_answer(
        self,
        conversation_id: UUID,
        owner_id: str,
        interaction_id: UUID,
        command: Command,
        *,
        expected_version: int,
        state: ConversationState,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Command: ...

    @transaction.atomic
    def _release_interaction_answer(
        self,
        conversation_id: UUID,
        owner_id: str,
        interaction_id: UUID,
        command: Command,
        expected_version: int,
        state: ConversationState,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Command:
        answer_row = (
            InteractionAnswerRecord.objects.select_for_update()
            .filter(interaction_id=interaction_id)
            .first()
        )
        if answer_row is None:
            raise DomainError(ErrorCode.INVALID_STATE, "interaction answer missing for release")
        if answer_row.command is not None:
            return _load(Command, answer_row.command.data)
        row = (
            _locked_aggregates().filter(conversation_id=conversation_id, owner_id=owner_id).first()
        )
        if row is None:
            raise not_found("conversation")
        self._require_owner_on_row(row, worker_id, fence)
        current_state = _load(ConversationState, row.state)
        command_row, _ = CommandRecord.objects.update_or_create(
            command_id=command.id,
            defaults={
                "conversation_id": conversation_id,
                "idempotency_key": command.idempotency_key,
                **self._command_values(command),
            },
        )
        answer_row.command = command_row
        answer_row.released_at = command.created_at
        answer_row.save(update_fields=["command", "released_at"])
        commands = dict(current_state.commands)
        commands[command.id] = command
        self._store_aggregate(row, current_state.model_copy(update={"commands": commands}))
        return command

    @_db_thread
    async def get_interaction_resolution_event(
        self,
        conversation_id: UUID,
        interaction_id: UUID,
    ) -> ConversationEvent: ...

    def _get_interaction_resolution_event(
        self,
        conversation_id: UUID,
        interaction_id: UUID,
    ) -> ConversationEvent:
        # The answer's recorded sequence picks the event in the same query.
        row = ConversationEventRecord.objects.filter(
            conversation_id=conversation_id,
            sequence=models.Subquery(
                InteractionAnswerRecord.objects.filter(
                    interaction_id=interaction_id,
                    conversation_id=conversation_id,
                ).values("resolution_event_sequence")[:1]
            ),
        ).first()
        if row is None:
            raise DomainError(ErrorCode.INVALID_STATE, "interaction resolution event missing")
        event = _load(ConversationEvent, row.payload)
        if (
            event.type != "interaction_resolved"
            or getattr(event.payload, "interaction_id", None) != interaction_id
        ):
            raise DomainError(ErrorCode.INVALID_STATE, "recorded resolution event mismatch")
        return event

    @_db_thread
    async def get_interaction_request_event(
        self,
        conversation_id: UUID,
        interaction_id: UUID,
    ) -> ConversationEvent: ...

    def _get_interaction_request_event(
        self,
        conversation_id: UUID,
        interaction_id: UUID,
    ) -> ConversationEvent:
        # The interaction's recorded sequence picks the event in the same query.
        row = ConversationEventRecord.objects.filter(
            conversation_id=conversation_id,
            sequence=models.Subquery(
                InteractionRecord.objects.filter(
                    interaction_id=interaction_id,
                    conversation_id=conversation_id,
                ).values("request_event_sequence")[:1]
            ),
        ).first()
        if row is None:
            raise DomainError(ErrorCode.INVALID_STATE, "interaction request event missing")
        event = _load(ConversationEvent, row.payload)
        if (
            event.type != "interaction_requested"
            or getattr(event.payload, "interaction_id", None) != interaction_id
        ):
            raise DomainError(ErrorCode.INVALID_STATE, "recorded request event mismatch")
        return event

    @_db_thread
    async def complete_suppressed_interaction_resolution(
        self,
        interaction_id: UUID,
        published_at: datetime,
    ) -> bool: ...

    @transaction.atomic
    def _complete_suppressed_interaction_resolution(
        self,
        interaction_id: UUID,
        published_at: datetime,
    ) -> bool:
        row = (
            InteractionAnswerRecord.objects.select_for_update()
            .filter(interaction_id=interaction_id)
            .first()
        )
        if row is None:
            raise DomainError(ErrorCode.INVALID_STATE, "interaction answer missing")
        if not row.answer_command_suppressed:
            return False
        if row.released_at is None:
            row.released_at = published_at
            row.save(update_fields=("released_at",))
        return True

    async def mark_interaction_policy_evaluated(
        self,
        interaction_id: UUID,
        evaluated_at: datetime,
    ) -> None:
        await sync_to_async(self._mark_policy_evaluated, thread_sensitive=True)(
            interaction_id, evaluated_at
        )

    def _mark_policy_evaluated(self, interaction_id: UUID, evaluated_at: datetime) -> None:
        InteractionRecord.objects.filter(interaction_id=interaction_id).update(
            policy_evaluated_at=evaluated_at
        )

    @_db_thread("_list_unevaluated")
    async def list_unevaluated_open_interactions(self) -> Sequence[tuple[UUID, UUID]]: ...

    def _list_unevaluated(self) -> tuple[tuple[UUID, UUID], ...]:
        rows = InteractionRecord.objects.filter(
            status__in=[InteractionStatus.PENDING.value, InteractionStatus.DRAFT.value],
            policy_evaluated_at__isnull=True,
        ).values_list("conversation_id", "interaction_id")
        return tuple((cid, iid) for cid, iid in rows)

    @_db_thread("_list_unreleased")
    async def list_unreleased_resolutions(self) -> Sequence[tuple[UUID, UUID]]: ...

    def _list_unreleased(self) -> tuple[tuple[UUID, UUID], ...]:
        rows = InteractionAnswerRecord.objects.filter(released_at__isnull=True).values_list(
            "conversation_id", "interaction_id"
        )
        return tuple((cid, iid) for cid, iid in rows if cid is not None)

    @_db_thread("_create_rule")
    async def create_approval_rule(self, rule: ApprovalRule) -> ApprovalRuleProjection: ...

    def _create_rule(self, rule: ApprovalRule) -> ApprovalRuleProjection:
        ApprovalRuleRecord.objects.create(
            rule_id=rule.id,
            principal_id=rule.principal_id,
            decision=rule.decision.value,
            scope_kind=rule.scope.kind,
            scope=_json(rule.scope),
            matcher_kind=rule.matcher.kind,
            matcher=_json(rule.matcher),
            created_at=rule.created_at,
            updated_at=rule.updated_at,
        )
        return _rule_projection(rule)

    @_db_thread("_get_rule")
    async def get_approval_rule(
        self, rule_id: UUID, principal_id: str
    ) -> ApprovalRuleProjection: ...

    def _get_rule(self, rule_id: UUID, principal_id: str) -> ApprovalRuleProjection:
        row = ApprovalRuleRecord.objects.filter(rule_id=rule_id, principal_id=principal_id).first()
        if row is None:
            raise not_found("approval rule")
        return _rule_from_row(row)

    @_db_thread("_replace_rule")
    async def replace_approval_rule(self, rule: ApprovalRule) -> ApprovalRuleProjection: ...

    def _replace_rule(self, rule: ApprovalRule) -> ApprovalRuleProjection:
        updated = ApprovalRuleRecord.objects.filter(
            rule_id=rule.id, principal_id=rule.principal_id
        ).update(
            decision=rule.decision.value,
            scope_kind=rule.scope.kind,
            scope=_json(rule.scope),
            matcher_kind=rule.matcher.kind,
            matcher=_json(rule.matcher),
            updated_at=rule.updated_at,
        )
        if not updated:
            raise not_found("approval rule")
        return _rule_projection(rule)

    async def delete_approval_rule(self, rule_id: UUID, principal_id: str) -> None:
        await sync_to_async(self._delete_rule, thread_sensitive=True)(rule_id, principal_id)

    def _delete_rule(self, rule_id: UUID, principal_id: str) -> None:
        deleted, _ = ApprovalRuleRecord.objects.filter(
            rule_id=rule_id, principal_id=principal_id
        ).delete()
        if not deleted:
            raise not_found("approval rule")

    @_db_thread("_page_rules")
    async def page_approval_rules(
        self,
        principal_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ApprovalRuleProjection]: ...

    def _page_rules(
        self, principal_id: str, cursor: str | None = None, limit: int = 50
    ) -> Page[ApprovalRuleProjection]:
        limit = clamp_page_limit(limit)
        qs = ApprovalRuleRecord.objects.filter(principal_id=principal_id).order_by(
            "-created_at", "-rule_id"
        )
        qs = apply_desc_datetime_cursor(qs, cursor, "created_at", "rule_id")
        rows = list(qs[: limit + 1])
        items = [_rule_from_row(r) for r in rows[:limit]]
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = encode_cursor(sort=last.created_at.isoformat(), id=last.rule_id)
        return Page(items=tuple(items), next_cursor=next_cursor)

    @_db_thread("_list_rules")
    async def list_applicable_approval_rules(self, principal_id: str) -> Sequence[ApprovalRule]: ...

    def _list_rules(self, principal_id: str) -> tuple[ApprovalRule, ...]:
        rows = ApprovalRuleRecord.objects.filter(principal_id=principal_id)
        return tuple(_rule_domain_from_row(r) for r in rows)

    @_db_thread("_get_audit")
    async def get_interaction_audit(
        self, audit_id: UUID, principal_id: str
    ) -> InteractionAuditProjection: ...

    def _get_audit(self, audit_id: UUID, principal_id: str) -> InteractionAuditProjection:
        row = InteractionAuditRecord.objects.filter(
            audit_id=audit_id, principal_id=principal_id
        ).first()
        if row is None:
            raise not_found("interaction audit")
        return _audit_from_row(row)

    @_db_thread("_page_audits")
    async def page_interaction_audits(
        self,
        principal_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[InteractionAuditProjection]: ...

    def _page_audits(
        self, principal_id: str, cursor: str | None = None, limit: int = 50
    ) -> Page[InteractionAuditProjection]:
        limit = clamp_page_limit(limit)
        qs = InteractionAuditRecord.objects.filter(principal_id=principal_id).order_by(
            "-created_at", "-audit_id"
        )
        qs = apply_desc_datetime_cursor(qs, cursor, "created_at", "audit_id")
        rows = list(qs[: limit + 1])
        items = [_audit_from_row(r) for r in rows[:limit]]
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = encode_cursor(sort=last.created_at.isoformat(), id=last.audit_id)
        return Page(items=tuple(items), next_cursor=next_cursor)

    @_db_thread
    async def read_retained_handoff(
        self,
        conversation_id: UUID,
        *,
        owner_id: str | None = None,
        ended_only: bool = False,
    ) -> HandoffDocument: ...

    def _lock_owned_aggregate(self, conversation_id: UUID, owner_id: str) -> ConversationAggregate:
        row = (
            ConversationAggregate.objects.select_for_update()
            .filter(
                conversation_id=conversation_id,
                owner_id=owner_id,
                deleted_at__isnull=True,
            )
            .first()
        )
        if row is None:
            raise not_found("conversation")
        return row

    def _read_retained_handoff(
        self,
        conversation_id: UUID,
        owner_id: str | None = None,
        ended_only: bool = False,
    ) -> HandoffDocument:
        if owner_id is not None:
            with transaction.atomic():
                # Lock so every row read belongs to one committed version.
                self._lock_owned_aggregate(conversation_id, owner_id)
                return self._read_retained_handoff(conversation_id, None, ended_only=ended_only)
        # A fork copies the turns that have ended, and nothing of the others.
        rows: dict[str, Any] = {"conversation_id": conversation_id}
        if ended_only:
            rows["turn__status__in"] = [status.value for status in TERMINAL_TURN_STATUSES]
        entries: list[HandoffMessage | HandoffTool] = []
        for message in MessageRecord.objects.filter(**rows).select_related("turn"):
            entries.append(
                HandoffMessage(
                    id=message.message_id,
                    turn_id=message.turn.turn_id,
                    role=MessageRole(message.role),
                    text=message.text,
                    interrupted=message.interrupted,
                    turn_order_index=message.turn.order_index,
                    order_index=message.order_index,
                )
            )
        for tool in ToolRecord.objects.filter(**rows).select_related("turn").defer("full_output"):
            # CanonicalToolResult owns the UTF-8-safe 2 KiB tail rule; full
            # output is dropped rather than handed to another harness.
            canonical = CanonicalToolResult(
                id=tool.tool_id,
                turn_id=tool.turn.turn_id,
                tool_name=tool.tool_name,
                arguments=dict(tool.arguments),
                outcome=ToolOutcome(tool.outcome),
                exit_status=tool.exit_status,
                paths=tuple(str(path) for path in (tool.paths or [])),
                output_tail=tool.output_tail,
            )
            entries.append(
                HandoffTool(
                    **canonical.model_dump(exclude={"full_output"}),
                    turn_order_index=tool.turn.order_index,
                    order_index=tool.order_index,
                )
            )
        return HandoffDocument(entries=tuple(sorted(entries, key=handoff_sort_key)))

    @_db_thread
    async def read_retained_export(
        self,
        conversation_id: UUID,
        owner_id: str,
    ) -> tuple[HandoffDocument, str]: ...

    @transaction.atomic
    def _read_retained_export(
        self,
        conversation_id: UUID,
        owner_id: str,
    ) -> tuple[HandoffDocument, str]:
        row = self._lock_owned_aggregate(conversation_id, owner_id)
        state = _load(ConversationState, row.state)
        return self._read_retained_handoff(conversation_id, None), state.conversation.display_title

    @_db_thread
    async def commit_transcript_import(
        self,
        state: ConversationState,
        handoff: HandoffDocument,
        events: Sequence[ConversationEvent],
        *,
        process: ProcessRecord | None = None,
        launch_history_entry: LaunchSnapshot | None = None,
    ) -> Sequence[ConversationEvent]: ...

    @transaction.atomic
    def _commit_transcript_import(
        self,
        state: ConversationState,
        handoff: HandoffDocument,
        events: Sequence[ConversationEvent],
        process: ProcessRecord | None = None,
        launch_history_entry: LaunchSnapshot | None = None,
    ) -> Sequence[ConversationEvent]:
        cid = state.conversation.id
        if ConversationAggregate.objects.filter(conversation_id=cid).exists():
            raise DomainError(ErrorCode.INVALID_STATE, "conversation already exists")
        expected_sequence = 1
        for event in events:
            if event.conversation_id != cid or event.sequence != expected_sequence:
                raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "event sequence conflict")
            expected_sequence += 1
        if state.conversation.next_event_sequence != expected_sequence:
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "aggregate sequence conflict")

        ConversationAggregate.objects.create(**self._aggregate_values(state))
        self._materialize_imported_handoff(cid, handoff, at=state.conversation.created_at)

        if process is not None:
            process_row, _ = RuntimeProcess.objects.update_or_create(
                process_id=process.id,
                defaults={
                    "conversation_id": process.conversation_id,
                    "binding_id": process.binding_id,
                    "status": process.status.value,
                    "pid": process.pid,
                    "started_at": process.started_at,
                    "exited_at": process.exited_at,
                    "orphaned_at": process.orphaned_at,
                    "exit_code": process.exit_code,
                    "redacted_stderr_tail": process.redacted_stderr_tail,
                },
            )
            if launch_history_entry is not None:
                launch_json = _json(launch_history_entry)
                launch, created = LaunchHistory.objects.get_or_create(
                    process=process_row,
                    defaults={
                        "conversation_id": cid,
                        "launch": launch_json,
                    },
                )
                if not created and launch.launch != launch_json:
                    raise DomainError(ErrorCode.INVALID_STATE, "launch history is immutable")
        elif launch_history_entry is not None:
            raise DomainError(ErrorCode.INVALID_STATE, "launch history requires a process")

        _insert_events(cid, events, state)
        from talktoharnesses.django.materialize import materialize_projections

        materialize_projections(state, events)
        return events

    def _materialize_imported_handoff(
        self,
        conversation_id: UUID,
        handoff: HandoffDocument,
        *,
        at: datetime,
    ) -> None:
        """Write completed turn/message/tool rows from an imported handoff."""
        turns: dict[UUID, list[HandoffMessage | HandoffTool]] = {}
        turn_order: list[UUID] = []
        for entry in sorted(handoff.entries, key=handoff_sort_key):
            if entry.turn_id not in turns:
                turns[entry.turn_id] = []
                turn_order.append(entry.turn_id)
            turns[entry.turn_id].append(entry)

        turn_rows: list[TurnRecord] = []
        message_rows: list[MessageRecord] = []
        tool_rows: list[ToolRecord] = []
        for turn_id in turn_order:
            entries = turns[turn_id]
            turn_order_index = entries[0].turn_order_index
            user_message_id = next(
                (
                    entry.id
                    for entry in entries
                    if isinstance(entry, HandoffMessage) and entry.role is MessageRole.USER
                ),
                None,
            )
            turn_rows.append(
                TurnRecord(
                    turn_id=turn_id,
                    conversation_id=conversation_id,
                    status=TurnStatus.COMPLETED.value,
                    user_message_id=user_message_id,
                    created_at=at,
                    started_at=at,
                    completed_at=at,
                    order_index=turn_order_index,
                    copied=True,
                )
            )
            for entry in entries:
                if isinstance(entry, HandoffMessage):
                    message_rows.append(
                        MessageRecord(
                            message_id=entry.id,
                            conversation_id=conversation_id,
                            turn_id=turn_id,
                            role=entry.role.value,
                            text=entry.text,
                            sequence=0,
                            interrupted=entry.interrupted,
                            completed=True,
                            created_at=at,
                            order_index=entry.order_index,
                        )
                    )
                else:
                    tool_rows.append(
                        ToolRecord(
                            tool_id=entry.id,
                            conversation_id=conversation_id,
                            turn_id=turn_id,
                            tool_name=entry.tool_name,
                            arguments=dict(entry.arguments),
                            outcome=entry.outcome.value,
                            exit_status=entry.exit_status,
                            paths=list(entry.paths),
                            output_tail=entry.output_tail,
                            order_index=entry.order_index,
                        )
                    )
        if turn_rows:
            TurnRecord.objects.bulk_create(turn_rows, batch_size=_IMPORT_BULK_BATCH_SIZE)
        if message_rows:
            MessageRecord.objects.bulk_create(message_rows, batch_size=_IMPORT_BULK_BATCH_SIZE)
        if tool_rows:
            ToolRecord.objects.bulk_create(tool_rows, batch_size=_IMPORT_BULK_BATCH_SIZE)

    @_db_thread
    async def prepare_harness_switch(self, conversation_id: UUID) -> SwitchPreparation: ...

    @transaction.atomic
    def _prepare_harness_switch(self, conversation_id: UUID) -> SwitchPreparation:
        row = (
            ConversationAggregate.objects.select_for_update()
            .filter(conversation_id=conversation_id)
            .first()
        )
        if row is None:
            raise DomainError(ErrorCode.NOT_FOUND, "conversation not found")
        return SwitchPreparation(
            state=_load(ConversationState, row.state),
            handoff=self._read_retained_handoff(conversation_id, None),
        )

    @_db_thread
    async def read_retained_handoff_mark(self, conversation_id: UUID) -> HandoffMark: ...

    def _read_retained_handoff_mark(self, conversation_id: UUID) -> HandoffMark:
        """Counts and highest indexes of the rows ``_read_retained_handoff`` reads."""
        messages, tools = (
            model.objects.filter(conversation_id=conversation_id).aggregate(
                count=models.Count("pk"),
                last_turn=models.Max("turn__order_index"),
                last_item=models.Max("order_index"),
            )
            for model in (MessageRecord, ToolRecord)
        )

        def last(key: str) -> int | None:
            found = [row[key] for row in (messages, tools) if row[key] is not None]
            return max(found, default=None)

        return HandoffMark(
            messages=messages["count"],
            tools=tools["count"],
            last_turn=last("last_turn"),
            last_item=last("last_item"),
        )

    @_db_thread
    async def commit_harness_switch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        command: Command,
        process: ProcessRecord | None = None,
        launch_history_entry: LaunchSnapshot | None = None,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]: ...

    @transaction.atomic
    def _commit_harness_switch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        command: Command,
        process: ProcessRecord | None = None,
        launch_history_entry: LaunchSnapshot | None = None,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        # Binding history follows ``state.binding``: projection materialization
        # closes the previous active row and writes the accepted candidate's.
        committed = self._commit_runtime_lifecycle(
            conversation_id,
            expected_version,
            state,
            process,
            launch_history_entry,
            events,
            worker_id=worker_id,
            fence=fence,
        )
        self._settle_command(command)
        return committed

    async def commit_harness_switch_failure(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        *,
        command: Command,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> Sequence[ConversationEvent]:
        # The unchanged current binding is re-synced, never closed or replaced.
        return await self.commit_turn_batch(
            conversation_id,
            expected_version,
            state,
            events,
            (command,),
            worker_id=worker_id,
            fence=fence,
        )

    def _settle_command(self, command: Command) -> None:
        self._settle_commands((command,))

    def _settle_commands(self, commands: Sequence[Command]) -> None:
        """Merge ``commands`` into their rows: one locking read, one write.

        Rows the merge leaves as they are are not written.
        """
        if not commands:
            return
        rows = {
            row.command_id: row
            for row in CommandRecord.objects.select_for_update()
            .filter(command_id__in={command.id for command in commands})
            .order_by("command_id")
            .only("command_id", "data")
        }
        changed: dict[UUID, CommandRecord] = {}
        for command in commands:
            row = rows.get(command.id)
            if row is None:
                raise DomainError(
                    ErrorCode.INVALID_STATE,
                    "command not found",
                    details={"command_id": str(command.id)},
                )
            stored = _load(Command, row.data)
            merged = merge_command_progress(stored, command)
            if merged == stored:
                continue
            values = self._command_values(merged)
            for field in _SETTLED_COMMAND_FIELDS:
                setattr(row, field, values[field])
            changed[row.command_id] = row
        if changed:
            CommandRecord.objects.bulk_update(changed.values(), _SETTLED_COMMAND_FIELDS)

    @_db_thread
    async def get_retention_policy(self, owner_id: str) -> RetentionPolicyProjection: ...

    def _get_retention_policy(self, owner_id: str) -> RetentionPolicyProjection:
        from talktoharnesses.application.retention import DEFAULT_RETENTION_MONTHS

        row = RetentionPolicyRecord.objects.filter(owner_id=owner_id).first()
        if row is None:
            return RetentionPolicyProjection(months=DEFAULT_RETENTION_MONTHS, updated_at=None)
        return RetentionPolicyProjection(months=row.months, updated_at=row.updated_at)

    @_db_thread
    async def replace_retention_policy(
        self,
        owner_id: str,
        months: int,
        *,
        now: datetime,
    ) -> RetentionPolicyProjection: ...

    def _replace_retention_policy(
        self,
        owner_id: str,
        months: int,
        now: datetime,
    ) -> RetentionPolicyProjection:
        policy = RetentionPolicyProjection(months=months, updated_at=now)
        RetentionPolicyRecord.objects.update_or_create(
            owner_id=owner_id,
            defaults={"months": policy.months, "updated_at": policy.updated_at},
        )
        return policy

    @_db_thread
    async def preview_retention(
        self,
        owner_id: str,
        *,
        now: datetime,
    ) -> RetentionPreviewProjection: ...

    def _preview_retention(self, owner_id: str, now: datetime) -> RetentionPreviewProjection:
        from talktoharnesses.application.retention import (
            classify_history_eligibility,
            months_before,
        )

        policy = self._get_retention_policy(owner_id)
        cutoff = months_before(now, policy.months)
        history_conversations = 0
        terminal_turns = 0
        waiting_turns = 0
        # ``is_terminal_turn_expired`` per conversation, counted in one query.
        expired_turns: dict[UUID, int] = dict(
            TurnRecord.objects.filter(
                conversation__owner_id=owner_id,
                status__in=[status.value for status in TERMINAL_TURN_STATUSES],
                completed_at__lte=cutoff,
            )
            .values("conversation_id")
            .annotate(expired=models.Count("turn_id"))
            .values_list("conversation_id", "expired")
        )
        # ``soft_delete_purge_eligible``, on the column the aggregate keeps.
        soft_deleted = ConversationAggregate.objects.filter(
            owner_id=owner_id, deleted_at__lte=cutoff
        ).count()
        # Only conversations holding an expired turn can count, so only their
        # state is read and classified.
        for row in (
            ConversationAggregate.objects.filter(
                _holds_expired_history(cutoff),
                owner_id=owner_id,
                deleted_at__isnull=True,
                retention_exempt=False,
            )
            .only("conversation_id", "state")
            .iterator()
        ):
            state = _load(ConversationState, row.state)
            eligibility = classify_history_eligibility(state, cutoff)
            if eligibility.blocked:
                continue
            terminal = expired_turns.get(row.conversation_id, 0)
            waiting = 1 if eligibility.waiting_expired else 0
            if terminal == 0 and waiting == 0:
                continue
            history_conversations += 1
            terminal_turns += terminal
            waiting_turns += waiting
        return RetentionPreviewProjection(
            cutoff=cutoff,
            soft_deleted_conversations=soft_deleted,
            history_conversations=history_conversations,
            terminal_turns=terminal_turns,
            waiting_turns=waiting_turns,
        )

    @_db_thread
    async def list_retention_owner_ids(self) -> Sequence[str]: ...

    def _list_retention_owner_ids(self) -> Sequence[str]:
        return list(
            ConversationAggregate.objects.order_by("owner_id")
            .values_list("owner_id", flat=True)
            .distinct()
        )

    @_db_thread
    async def list_prune_candidates(self, now: datetime) -> Sequence[tuple[UUID, datetime]]: ...

    def _list_prune_candidates(self, now: datetime) -> Sequence[tuple[UUID, datetime]]:
        from talktoharnesses.application.retention import DEFAULT_RETENTION_MONTHS, months_before

        # One query per retention length in use: owners sharing it share a
        # cutoff. Owners without a policy row get the default.
        policies = RetentionPolicyRecord.objects.filter(owner_id=models.OuterRef("owner_id"))
        groups: list[tuple[int, models.Q]] = [
            (months, models.Q(models.Exists(policies.filter(months=months))))
            for months in RetentionPolicyRecord.objects.values_list("months", flat=True)
            .order_by("months")
            .distinct()
        ]
        groups.append((DEFAULT_RETENTION_MONTHS, ~models.Q(models.Exists(policies))))
        candidates: list[tuple[UUID, datetime]] = []
        for months, owners in groups:
            cutoff = months_before(now, months)
            candidates.extend(
                (conversation_id, cutoff)
                for conversation_id in ConversationAggregate.objects.filter(
                    owners,
                    _holds_expired_history(cutoff),
                    deleted_at__isnull=True,
                    retention_exempt=False,
                ).values_list("conversation_id", flat=True)
            )
        return sorted(candidates, key=lambda candidate: candidate[0])

    @_db_thread
    async def prune_expired_history(
        self,
        conversation_id: UUID,
        cutoff: datetime,
    ) -> PruneResult | None: ...

    @transaction.atomic
    def _prune_expired_history(
        self,
        conversation_id: UUID,
        cutoff: datetime,
    ) -> PruneResult | None:
        from talktoharnesses.application.retention import classify_history_eligibility
        from talktoharnesses.django.materialize import materialize_projections

        row = (
            ConversationAggregate.objects.select_for_update()
            .filter(conversation_id=conversation_id)
            .first()
        )
        if row is None:
            return None
        state = _load(ConversationState, row.state)
        eligibility = classify_history_eligibility(state, cutoff)
        if eligibility.blocked:
            return None
        waiting_expired = eligibility.waiting_expired
        active = state.active_turn

        expired = set(
            TurnRecord.objects.filter(
                conversation_id=conversation_id,
                status__in=TERMINAL_TURN_STATUSES,
                completed_at__lte=cutoff,
            ).values_list("turn_id", flat=True)
        )
        if active is not None and waiting_expired:
            expired.add(active.id)
        if not expired:
            return None

        now = datetime.now(UTC)
        events: tuple[ConversationEvent, ...] = ()
        if waiting_expired:
            # Cancels the turn's open interactions and settles its command
            # before the answer could reach a session about to be invalidated.
            interrupted = interrupt_turn(state, now=now, reason="retention")
            state = interrupted.state
            events += interrupted.events

        state = self._delete_turn_history(conversation_id, state, expired)

        binding = state.binding
        assert binding is not None
        previous_native_session_id = binding.native_session_id
        rotated = rotate_session(state, now=now)
        state = rotated.state
        events += rotated.events

        self._store_aggregate(row, state)
        _insert_events(conversation_id, events, state)
        # Events of deleted turns leave valid sequence gaps; new events never
        # reuse them.
        ConversationEventRecord.objects.filter(
            conversation_id=conversation_id, turn_id__in=expired
        ).delete()
        materialize_projections(state, events, history_removed=True)
        return PruneResult(
            conversation_id=conversation_id,
            owner_id=state.conversation.owner_id,
            binding_id=binding.id,
            previous_native_session_id=previous_native_session_id,
            configuration=binding.configuration,
            handoff=self._read_retained_handoff(conversation_id, None),
            version=state.conversation.version,
            session_rotated_events=events,
            pruned_turn_count=len(expired),
            cancelled_waiting_count=1 if waiting_expired else 0,
        )

    def _delete_turn_history(
        self,
        conversation_id: UUID,
        state: ConversationState,
        expired: set[UUID],
    ) -> ConversationState:
        """Delete every turn-owned row and drop the same turns from aggregate JSON.

        Messages, reasoning, plans, tools, and usage carry real ``TurnRecord``
        foreign keys and are removed by the cascade; rows linked by turn UUID
        are deleted explicitly.
        """
        removed_interactions = set(
            InteractionRecord.objects.filter(
                conversation_id=conversation_id, turn_id__in=expired
            ).values_list("interaction_id", flat=True)
        ) | {i.id for i in state.interactions.values() if i.turn_id in expired}
        # Rows with dependants are read before they are deleted, to cascade:
        # ``only("pk")`` leaves their JSON columns in the database.
        InteractionAnswerRecord.objects.filter(interaction_id__in=removed_interactions).delete()
        InteractionRecord.objects.filter(interaction_id__in=removed_interactions).only(
            "pk"
        ).delete()
        ActivityRecord.objects.filter(
            conversation_id=conversation_id, parent_turn_id__in=expired
        ).delete()
        CommandRecord.objects.filter(
            conversation_id=conversation_id, target_turn_id__in=expired
        ).only("pk").delete()
        TurnRecord.objects.filter(conversation_id=conversation_id, turn_id__in=expired).only(
            "pk"
        ).delete()
        # Their model calls went with them; the sections they sent first move on.
        model_call_store.rehome_prompt_sections(conversation_id, expired)
        return state.model_copy(
            update={
                "commands": {
                    command_id: command
                    for command_id, command in state.commands.items()
                    if command.target_turn_id not in expired
                },
                "interactions": {
                    interaction_id: interaction
                    for interaction_id, interaction in state.interactions.items()
                    if interaction_id not in removed_interactions
                },
                "answers": {
                    interaction_id: answer
                    for interaction_id, answer in state.answers.items()
                    if interaction_id not in removed_interactions
                },
                "activities": {
                    activity_id: activity
                    for activity_id, activity in state.activities.items()
                    if activity.parent_turn_id not in expired
                },
            }
        )

    async def commit_session_rotation(
        self,
        conversation_id: UUID,
        expected_version: int,
        *,
        native_session_id: str | None,
        session_model: str | None,
        launch_snapshot: LaunchSnapshot | None,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> None:
        await sync_to_async(self._commit_session_rotation, thread_sensitive=True)(
            conversation_id,
            expected_version,
            native_session_id,
            session_model,
            launch_snapshot,
            worker_id,
            fence,
        )

    @transaction.atomic
    def _commit_session_rotation(
        self,
        conversation_id: UUID,
        expected_version: int,
        native_session_id: str | None,
        session_model: str | None,
        launch_snapshot: LaunchSnapshot | None,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> None:
        row, state = self._lock_for_binding_update(
            conversation_id, expected_version, worker_id=worker_id, fence=fence
        )
        assert state.binding is not None
        binding = state.binding.model_copy(
            update={
                "native_session_id": native_session_id,
                "session_model": session_model,
                "launch_snapshot": launch_snapshot or state.binding.launch_snapshot,
                "requires_session_recreation": False,
            }
        )
        self._store_binding_update(
            row,
            state.model_copy(
                update={
                    "binding": binding,
                    "seen_native_ids": frozenset(),
                    "seen_stream_offsets": frozenset(),
                }
            ),
        )

    async def commit_rotation_requires_recreation(
        self,
        conversation_id: UUID,
        expected_version: int,
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> None:
        await sync_to_async(self._commit_rotation_requires_recreation, thread_sensitive=True)(
            conversation_id, expected_version, worker_id, fence
        )

    @transaction.atomic
    def _commit_rotation_requires_recreation(
        self,
        conversation_id: UUID,
        expected_version: int,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> None:
        row, state = self._lock_for_binding_update(
            conversation_id, expected_version, worker_id=worker_id, fence=fence
        )
        marked = mark_requires_recreation(state, now=datetime.now(UTC))
        self._store_binding_update(row, marked.state)

    def _lock_for_binding_update(
        self,
        conversation_id: UUID,
        expected_version: int,
        *,
        worker_id: str | None = None,
        fence: int | None = None,
    ) -> tuple[ConversationAggregate, ConversationState]:
        row = _locked_aggregates().filter(conversation_id=conversation_id).first()
        if row is None:
            raise not_found("conversation")
        self._require_owner_on_row(row, worker_id, fence)
        if row.version != expected_version:
            raise _conflict(expected_version, row.version)
        state = _load(ConversationState, row.state)
        if state.binding is None:
            raise DomainError(ErrorCode.INVALID_STATE, "no binding to rotate")
        return row, state

    def _store_binding_update(
        self,
        row: ConversationAggregate,
        state: ConversationState,
    ) -> None:
        from talktoharnesses.django.materialize import sync_active_binding

        self._store_aggregate(row, state)
        sync_active_binding(state)

    @_db_thread
    async def purge_soft_deleted(self, now: datetime) -> int: ...

    def _purge_soft_deleted(self, now: datetime) -> int:
        from talktoharnesses.application.retention import DEFAULT_RETENTION_MONTHS, months_before

        # Per-owner cutoffs; ``<=`` keeps boundary rows idempotent on rerun.
        # Exemption never blocks soft-delete purge.
        owners = list(
            ConversationAggregate.objects.filter(deleted_at__isnull=False)
            .values_list("owner_id", flat=True)
            .distinct()
        )
        if not owners:
            return 0
        months = dict(
            RetentionPolicyRecord.objects.filter(owner_id__in=owners).values_list(
                "owner_id", "months"
            )
        )
        # Owners with the same retention share a cutoff, and one delete.
        owners_by_months: dict[int, list[str]] = {}
        for owner_id in owners:
            owners_by_months.setdefault(months.get(owner_id, DEFAULT_RETENTION_MONTHS), []).append(
                owner_id
            )
        total = 0
        for owner_months, owner_ids in owners_by_months.items():
            # The cascade reads the purged rows first; not their state blobs.
            _, deleted = (
                ConversationAggregate.objects.filter(
                    owner_id__in=owner_ids,
                    deleted_at__lte=months_before(now, owner_months),
                )
                .only("pk")
                .delete()
            )
            total += deleted.get(ConversationAggregate._meta.label, 0)
        return total

    @staticmethod
    def _aggregate_values(state: ConversationState) -> dict[str, object]:
        conversation = state.conversation
        binding = state.binding
        from talktoharnesses.domain.enums import InteractionStatus

        pending = any(
            i.status in {InteractionStatus.PENDING, InteractionStatus.DRAFT}
            for i in state.interactions.values()
        )
        return {
            "conversation_id": conversation.id,
            "owner_id": conversation.owner_id,
            "version": conversation.version,
            "next_event_sequence": conversation.next_event_sequence,
            "updated_at": conversation.updated_at,
            "deleted_at": conversation.deleted_at,
            "title": conversation.display_title,
            "status": conversation.status.value,
            "harness_kind": binding.kind.value if binding else None,
            "model": binding.configuration.model if binding else None,
            "mode": binding.configuration.mode if binding else None,
            "has_pending_interactions": pending,
            "pinned_at": conversation.pinned_at,
            "archived_at": conversation.archived_at,
            "snoozed_until": conversation.snoozed_until,
            "retention_exempt": conversation.retention_exempt,
            "latest_activity_at": conversation.updated_at,
            "state": _json(state),
        }

    def _store_aggregate(
        self,
        row: ConversationAggregate,
        state: ConversationState,
    ) -> None:
        values = self._aggregate_values(state)
        for name, value in values.items():
            if name != "conversation_id":
                setattr(row, name, value)
        row.save(
            update_fields=(
                "owner_id",
                "version",
                "next_event_sequence",
                "updated_at",
                "deleted_at",
                "title",
                "status",
                "harness_kind",
                "model",
                "mode",
                "has_pending_interactions",
                "pinned_at",
                "archived_at",
                "snoozed_until",
                "retention_exempt",
                "latest_activity_at",
                "state",
            )
        )

    @staticmethod
    def _command_values(command: Command) -> dict[str, object]:
        return {
            "command_id": command.id,
            "status": command.status.value,
            "worker_id": command.worker_id,
            "lease_expires_at": command.lease_expires_at,
            "target_turn_id": command.target_turn_id,
            "recovery_attempt_id": command.recovery_attempt_id,
            "data": _json(command),
        }

    def _require_owner_on_row(
        self,
        row: ConversationAggregate,
        worker_id: str | None,
        fence: int | None,
    ) -> None:
        if worker_id is None and fence is None:
            return
        if worker_id is None or fence is None:
            raise _stale_owner(conversation_id=row.conversation_id)
        # Rows from ``_locked_aggregates`` carry the clock of their own read.
        db_now = getattr(row, "db_now", None)
        now = _db_datetime(db_now) if db_now is not None else _db_now()
        if (
            row.runtime_worker_id != worker_id
            or row.runtime_fence != fence
            or row.runtime_lease_expires_at is None
            or row.runtime_lease_expires_at < now
        ):
            raise _stale_owner(conversation_id=row.conversation_id)

    def _require_conversation_owner(
        self,
        conversation_id: UUID,
        worker_id: str | None,
        fence: int | None,
    ) -> None:
        row = _locked_leases().filter(conversation_id=conversation_id).first()
        if row is None:
            raise DomainError(ErrorCode.INVALID_STATE, "conversation not found")
        self._require_owner_on_row(row, worker_id, fence)

    def _acquire_conversation_owner(
        self,
        conversation_id: UUID,
        worker_id: str,
        *,
        lease_duration: float,
        now: datetime,
        orphan_on_takeover: bool = False,
    ) -> int | None:
        """Acquire or renew ownership for a command's claim.

        Returns the fence, or None when the conversation is not the claim's to
        take: another owner is live, or a delivery of a previous owner is in
        flight. Such a turn may still run on its split, and recovery, which
        takes the conversation over once its lease expires, reattaches to it
        or settles it. A command that took it over would start a session
        beside the turn and leave it in flight for good.
        """
        row = (
            ConversationAggregate.objects.select_for_update()
            .filter(conversation_id=conversation_id)
            .only(*_LEASE_COLUMNS)
            .first()
        )
        if row is None:
            return None
        lease_expires = now + timedelta(seconds=lease_duration)
        live_other = (
            row.runtime_worker_id is not None
            and row.runtime_worker_id != worker_id
            and row.runtime_lease_expires_at is not None
            and row.runtime_lease_expires_at >= now
        )
        if live_other:
            return None
        taking_over = (
            row.runtime_worker_id is not None
            and row.runtime_worker_id != worker_id
            and (row.runtime_lease_expires_at is None or row.runtime_lease_expires_at < now)
        )
        same_worker = row.runtime_worker_id == worker_id and (
            row.runtime_lease_expires_at is None or row.runtime_lease_expires_at >= now
        )
        if same_worker:
            fence = int(row.runtime_fence)
        else:
            if CommandRecord.objects.filter(
                conversation_id=conversation_id, status__in=_IN_FLIGHT_COMMAND_STATUSES
            ).exists():
                return None
            fence = int(row.runtime_fence) + 1
            if taking_over or orphan_on_takeover:
                mark_processes_orphaned(conversation_id, now=now)
        row.runtime_worker_id = worker_id
        row.runtime_fence = fence
        row.runtime_lease_expires_at = lease_expires
        row.save(update_fields=("runtime_worker_id", "runtime_fence", "runtime_lease_expires_at"))
        return fence

    def _worker_lease_slot(self, worker_id: str, slot: str | None) -> str:
        if connection.vendor == "sqlite":
            return _SQLITE_SUPERVISOR_SLOT
        return slot or worker_id

    async def acquire_worker_lease(
        self,
        worker_id: str,
        *,
        lease_duration: float,
        slot: str | None = None,
    ) -> None:
        await sync_to_async(self._acquire_worker_lease, thread_sensitive=True)(
            worker_id, lease_duration, slot
        )

    @transaction.atomic
    def _acquire_worker_lease(
        self,
        worker_id: str,
        lease_duration: float,
        slot: str | None,
    ) -> None:
        now = _db_now()
        lease_slot = self._worker_lease_slot(worker_id, slot)
        expires = now + timedelta(seconds=lease_duration)
        row = WorkerLeaseRecord.objects.select_for_update().filter(slot=lease_slot).first()
        if row is None:
            WorkerLeaseRecord.objects.create(
                slot=lease_slot,
                worker_id=worker_id,
                started_at=now,
                heartbeat_at=now,
                expires_at=expires,
                draining=False,
            )
            return
        if row.expires_at >= now and row.worker_id != worker_id:
            raise DomainError(
                ErrorCode.WORKER_LEASE_UNAVAILABLE,
                "worker lease unavailable",
                details={"slot": lease_slot},
            )
        if row.worker_id == worker_id and row.expires_at >= now:
            row.heartbeat_at = now
            row.expires_at = expires
            row.draining = False
            row.save(update_fields=("heartbeat_at", "expires_at", "draining"))
            return
        row.worker_id = worker_id
        row.started_at = now
        row.heartbeat_at = now
        row.expires_at = expires
        row.draining = False
        row.save(
            update_fields=("worker_id", "started_at", "heartbeat_at", "expires_at", "draining")
        )

    async def renew_worker_lease(self, worker_id: str, *, lease_duration: float) -> None:
        await sync_to_async(self._renew_worker_lease, thread_sensitive=True)(
            worker_id, lease_duration
        )

    @transaction.atomic
    def _renew_worker_lease(self, worker_id: str, lease_duration: float) -> None:
        now = _db_now()
        lease_slot = self._worker_lease_slot(worker_id, None)
        row = WorkerLeaseRecord.objects.select_for_update().filter(slot=lease_slot).first()
        if row is None or row.worker_id != worker_id or row.expires_at < now:
            raise DomainError(
                ErrorCode.WORKER_LEASE_UNAVAILABLE,
                "worker lease unavailable",
                details={"slot": lease_slot},
            )
        row.heartbeat_at = now
        row.expires_at = now + timedelta(seconds=lease_duration)
        row.save(update_fields=("heartbeat_at", "expires_at"))

    async def mark_worker_draining(self, worker_id: str) -> None:
        await sync_to_async(self._mark_worker_draining, thread_sensitive=True)(worker_id)

    @transaction.atomic
    def _mark_worker_draining(self, worker_id: str) -> None:
        lease_slot = self._worker_lease_slot(worker_id, None)
        updated = WorkerLeaseRecord.objects.filter(slot=lease_slot, worker_id=worker_id).update(
            draining=True
        )
        if not updated:
            raise DomainError(
                ErrorCode.WORKER_LEASE_UNAVAILABLE,
                "worker lease unavailable",
                details={"slot": lease_slot},
            )

    async def release_worker_lease(self, worker_id: str) -> None:
        await sync_to_async(self._release_worker_lease, thread_sensitive=True)(worker_id)

    @transaction.atomic
    def _release_worker_lease(self, worker_id: str) -> None:
        lease_slot = self._worker_lease_slot(worker_id, None)
        WorkerLeaseRecord.objects.filter(slot=lease_slot, worker_id=worker_id).delete()

    @_db_thread
    async def claim_expired_conversations(
        self,
        worker_id: str,
        limit: int,
        *,
        lease_duration: float,
        trigger: str = RecoveryTrigger.TAKEOVER.value,
    ) -> Sequence[ConversationOwnership]: ...

    @transaction.atomic
    def _claim_expired_conversations(
        self,
        worker_id: str,
        limit: int,
        lease_duration: float,
        trigger: str = RecoveryTrigger.TAKEOVER.value,
    ) -> tuple[ConversationOwnership, ...]:
        now = _db_now()
        lease_expires = now + timedelta(seconds=lease_duration)
        expired_command_owner = CommandRecord.objects.filter(
            conversation_id=models.OuterRef("conversation_id"),
            status__in=(
                CommandStatus.CLAIMED.value,
                CommandStatus.DELIVERY_STARTED.value,
                CommandStatus.DELIVERED.value,
            ),
        ).filter(models.Q(lease_expires_at__lt=now) | models.Q(lease_expires_at__isnull=True))
        query = (
            ConversationAggregate.objects.filter(deleted_at__isnull=True)
            .filter(
                models.Q(runtime_lease_expires_at__lt=now)
                | models.Q(
                    status__in=_ACTIVE_RECOVERY_STATUSES,
                    runtime_lease_expires_at__isnull=True,
                )
                | models.Exists(expired_command_owner)
            )
            .exclude(
                runtime_worker_id=worker_id,
                runtime_lease_expires_at__gte=now,
            )
            .order_by("conversation_id")
        )
        if connection.vendor == "postgresql":
            query = query.select_for_update(skip_locked=True)
        else:
            query = query.select_for_update()

        taken: list[tuple[ConversationAggregate, UUID]] = []
        for row in query[:limit]:
            if (
                row.runtime_worker_id is not None
                and row.runtime_worker_id != worker_id
                and row.runtime_lease_expires_at is not None
                and row.runtime_lease_expires_at >= now
            ):
                continue
            state = _load(ConversationState, row.state)
            binding_id = (
                state.binding.id
                if state.binding is not None
                else state.conversation.current_binding_id
            )
            if binding_id is None:
                raise DomainError(
                    ErrorCode.INVALID_STATE,
                    "active conversation missing binding for recovery",
                    details={"conversation_id": str(row.conversation_id)},
                )
            taken.append((row, binding_id))
        if not taken:
            return ()

        # One statement per kind of write for every conversation taken over:
        # orphan their processes and abandon their open attempts, then open
        # one attempt each and move their leases.
        taken_ids = [row.conversation_id for row, _ in taken]
        mark_processes_orphaned(taken_ids, now=now)
        RecoveryAttemptRecord.objects.filter(
            conversation_id__in=taken_ids,
            result__isnull=True,
        ).update(
            result=RecoveryResultCode.ABANDONED.value,
            reason_code=RecoveryReasonCode.WORKER_LOST.value,
            completed_at=now,
        )
        claimed: list[ConversationOwnership] = []
        attempts: list[RecoveryAttemptRecord] = []
        for row, binding_id in taken:
            fence = int(row.runtime_fence) + 1
            attempt_id = uuid4()
            attempts.append(
                RecoveryAttemptRecord(
                    attempt_id=attempt_id,
                    conversation_id=row.conversation_id,
                    binding_id=binding_id,
                    command_id=None,
                    turn_id=None,
                    worker_id=worker_id,
                    fence=fence,
                    trigger=trigger,
                    observed_delivery_phase=ObservedDeliveryPhase.NONE.value,
                    action=RecoveryAction.NO_ACTION.value,
                    result=None,
                    reason_code=RecoveryReasonCode.WORKER_LOST.value,
                    started_at=now,
                    completed_at=None,
                )
            )
            row.runtime_worker_id = worker_id
            row.runtime_fence = fence
            row.runtime_lease_expires_at = lease_expires
            claimed.append(
                ConversationOwnership(
                    conversation_id=row.conversation_id,
                    worker_id=worker_id,
                    fence=fence,
                    lease_expires_at=lease_expires,
                    recovery_attempt_id=attempt_id,
                )
            )
        RecoveryAttemptRecord.objects.bulk_create(attempts)
        ConversationAggregate.objects.bulk_update(
            [row for row, _ in taken],
            ("runtime_worker_id", "runtime_fence", "runtime_lease_expires_at"),
        )
        return tuple(claimed)

    @_db_thread
    async def renew_owned_conversation_leases(
        self,
        worker_id: str,
        *,
        lease_duration: float,
    ) -> Sequence[LostLease]: ...

    @transaction.atomic
    def _renew_owned_conversation_leases(
        self,
        worker_id: str,
        lease_duration: float,
    ) -> tuple[LostLease, ...]:
        # Locked in conversation order with the database clock on the same
        # read; only the lease columns are read, and every row is written by
        # one of two statements.
        rows = list(
            _locked_aggregates()
            .filter(runtime_worker_id=worker_id)
            .order_by("conversation_id")
            .values_list("conversation_id", "runtime_fence", "runtime_lease_expires_at", "db_now")
        )
        if not rows:
            return ()
        now = _db_datetime(rows[0][3])
        lease_expires = now + timedelta(seconds=lease_duration)
        lost: list[LostLease] = []
        renewed: list[UUID] = []
        for conversation_id, fence, expires_at, _ in rows:
            if expires_at is None or expires_at < now:
                lost.append(LostLease(conversation_id=conversation_id, fence=int(fence)))
            else:
                renewed.append(conversation_id)
        if lost:
            ConversationAggregate.objects.filter(
                conversation_id__in=[item.conversation_id for item in lost]
            ).update(runtime_worker_id=None, runtime_lease_expires_at=None)
        if renewed:
            ConversationAggregate.objects.filter(conversation_id__in=renewed).update(
                runtime_lease_expires_at=lease_expires
            )
        return tuple(lost)

    async def expire_conversation_leases(self, worker_id: str) -> int:
        return await sync_to_async(self._expire_conversation_leases, thread_sensitive=True)(
            worker_id
        )

    @transaction.atomic
    def _expire_conversation_leases(self, worker_id: str) -> int:
        now = _db_now()
        return ConversationAggregate.objects.filter(
            runtime_worker_id=worker_id,
            runtime_lease_expires_at__gte=now,
        ).update(runtime_lease_expires_at=now - timedelta(microseconds=1))

    async def release_conversation_lease(
        self,
        conversation_id: UUID,
        worker_id: str,
        fence: int,
    ) -> None:
        await sync_to_async(self._release_conversation_lease, thread_sensitive=True)(
            conversation_id, worker_id, fence
        )

    @transaction.atomic
    def _release_conversation_lease(
        self,
        conversation_id: UUID,
        worker_id: str,
        fence: int,
    ) -> None:
        row = _locked_leases().filter(conversation_id=conversation_id).first()
        if row is None:
            raise DomainError(ErrorCode.INVALID_STATE, "conversation not found")
        self._require_owner_on_row(row, worker_id, fence)
        row.runtime_worker_id = None
        row.runtime_lease_expires_at = None
        row.save(update_fields=("runtime_worker_id", "runtime_lease_expires_at"))

    @_db_thread
    async def get_conversation_ownership(
        self, conversation_id: UUID
    ) -> ConversationOwnership | None: ...

    def _get_conversation_ownership(self, conversation_id: UUID) -> ConversationOwnership | None:
        row = (
            ConversationAggregate.objects.filter(conversation_id=conversation_id)
            .only(*_LEASE_COLUMNS)
            .first()
        )
        if row is None or row.runtime_worker_id is None or row.runtime_lease_expires_at is None:
            return None
        return ConversationOwnership(
            conversation_id=row.conversation_id,
            worker_id=row.runtime_worker_id,
            fence=int(row.runtime_fence),
            lease_expires_at=row.runtime_lease_expires_at,
        )

    @_db_thread
    async def has_live_process(self, conversation_id: UUID) -> bool: ...

    def _has_live_process(self, conversation_id: UUID) -> bool:
        return RuntimeProcess.objects.filter(
            conversation_id=conversation_id,
            status__in=(ProcessStatus.STARTING.value, ProcessStatus.RUNNING.value),
        ).exists()

    async def complete_recovery_attempt(
        self,
        attempt_id: UUID,
        *,
        result: str,
        reason_code: str,
        completed_at: datetime,
    ) -> None:
        await sync_to_async(self._complete_recovery_attempt, thread_sensitive=True)(
            attempt_id, result, reason_code, completed_at
        )

    @_db_thread
    async def commit_recovery_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command],
        *,
        interrupted_turn_id: UUID | None,
        attempt_id: UUID | None,
        command_id: UUID | None,
        turn_id: UUID | None,
        trigger: str,
        observed_delivery_phase: str,
        action: str,
        result: str,
        reason_code: str,
        completed_at: datetime,
        worker_id: str,
        fence: int,
    ) -> Sequence[ConversationEvent]: ...

    @transaction.atomic
    def _commit_recovery_batch(
        self,
        conversation_id: UUID,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command],
        interrupted_turn_id: UUID | None,
        attempt_id: UUID | None,
        command_id: UUID | None,
        turn_id: UUID | None,
        trigger: str,
        observed_delivery_phase: str,
        action: str,
        result: str,
        reason_code: str,
        completed_at: datetime,
        worker_id: str,
        fence: int,
    ) -> Sequence[ConversationEvent]:
        row = _locked_aggregates().get(conversation_id=conversation_id)
        self._require_owner_on_row(row, worker_id, fence)
        previous = _load(ConversationState, row.state)
        committed = self._commit_batch(
            conversation_id,
            expected_version,
            state,
            events,
            commands=commands,
            worker_id=worker_id,
            fence=fence,
            locked_row=row,
        )
        if interrupted_turn_id is not None:
            MessageRecord.objects.filter(
                conversation_id=conversation_id,
                turn_id=interrupted_turn_id,
                role=MessageRole.ASSISTANT.value,
                completed=False,
            ).update(interrupted=True)

        for interaction_id, answer in state.answers.items():
            interaction = state.interactions.get(interaction_id)
            if (
                interaction is None
                or interaction.status is not InteractionStatus.CANCELLED
                or interaction_id in previous.answers
                or InteractionAnswerRecord.objects.filter(interaction_id=interaction_id).exists()
            ):
                continue
            interaction_row = InteractionRecord.objects.select_for_update().get(
                interaction_id=interaction_id
            )
            resolution_sequence = next(
                event.sequence
                for event in events
                if event.type == "interaction_resolved"
                and getattr(event.payload, "interaction_id", None) == interaction_id
            )
            self._persist_interaction_answer(
                conversation_id=conversation_id,
                owner_id=state.conversation.owner_id,
                state=state,
                interaction_id=interaction_id,
                answer=answer,
                interaction_row=interaction_row,
                automatic=False,
                live_rule=None,
                provider_kind=None,
                provider_request_ids=None,
                resolution_event_sequence=resolution_sequence,
                suppress_answer_command=True,
            )

        if attempt_id is not None:
            updated = RecoveryAttemptRecord.objects.filter(
                attempt_id=attempt_id,
                conversation_id=conversation_id,
                worker_id=worker_id,
                fence=fence,
                result__isnull=True,
            ).update(
                command_id=command_id,
                turn_id=turn_id,
                trigger=trigger,
                observed_delivery_phase=observed_delivery_phase,
                action=action,
                result=result,
                reason_code=reason_code,
                completed_at=completed_at,
            )
            if not updated:
                raise _stale_owner(conversation_id=conversation_id)
        return committed

    @transaction.atomic
    def _complete_recovery_attempt(
        self,
        attempt_id: UUID,
        result: str,
        reason_code: str,
        completed_at: datetime,
    ) -> None:
        updated = RecoveryAttemptRecord.objects.filter(
            attempt_id=attempt_id,
            result__isnull=True,
        ).update(
            result=result,
            reason_code=reason_code,
            completed_at=completed_at,
        )
        if not updated:
            raise DomainError(
                ErrorCode.INVALID_STATE,
                "recovery attempt not found or already completed",
                details={"attempt_id": str(attempt_id)},
            )

    @_db_thread
    async def get_open_recovery_attempt(
        self,
        conversation_id: UUID,
        worker_id: str,
        fence: int,
    ) -> RecoveryAttempt | None: ...

    async def update_recovery_attempt(
        self,
        attempt_id: UUID,
        *,
        command_id: UUID | None,
        turn_id: UUID | None,
        trigger: str,
        observed_delivery_phase: str,
        action: str,
        reason_code: str,
        worker_id: str,
        fence: int,
    ) -> None:
        await sync_to_async(self._update_recovery_attempt, thread_sensitive=True)(
            attempt_id,
            command_id,
            turn_id,
            trigger,
            observed_delivery_phase,
            action,
            reason_code,
            worker_id,
            fence,
        )

    @transaction.atomic
    def _update_recovery_attempt(
        self,
        attempt_id: UUID,
        command_id: UUID | None,
        turn_id: UUID | None,
        trigger: str,
        observed_delivery_phase: str,
        action: str,
        reason_code: str,
        worker_id: str,
        fence: int,
    ) -> None:
        attempt = RecoveryAttemptRecord.objects.select_for_update().get(attempt_id=attempt_id)
        row = _locked_leases().get(conversation_id=attempt.conversation_id)
        self._require_owner_on_row(row, worker_id, fence)
        if attempt.worker_id != worker_id or attempt.fence != fence or attempt.result is not None:
            raise _stale_owner(conversation_id=attempt.conversation_id)
        attempt.command_id = command_id
        attempt.turn_id = turn_id
        attempt.trigger = trigger
        attempt.observed_delivery_phase = observed_delivery_phase
        attempt.action = action
        attempt.reason_code = reason_code
        attempt.save(
            update_fields=(
                "command_id",
                "turn_id",
                "trigger",
                "observed_delivery_phase",
                "action",
                "reason_code",
            )
        )

    def _get_open_recovery_attempt(
        self,
        conversation_id: UUID,
        worker_id: str,
        fence: int,
    ) -> RecoveryAttempt | None:
        row = (
            RecoveryAttemptRecord.objects.filter(
                conversation_id=conversation_id,
                worker_id=worker_id,
                fence=fence,
                result__isnull=True,
            )
            .order_by("-started_at")
            .first()
        )
        if row is None:
            return None
        return RecoveryAttempt(
            id=row.attempt_id,
            conversation_id=row.conversation_id,
            binding_id=row.binding_id,
            command_id=row.command_id,
            turn_id=row.turn_id,
            worker_id=row.worker_id,
            fence=int(row.fence),
            trigger=row.trigger,
            observed_delivery_phase=row.observed_delivery_phase,
            action=row.action,
            result=row.result,
            reason_code=row.reason_code,
            started_at=row.started_at,
            completed_at=row.completed_at,
        )

    async def mark_incomplete_assistant_messages_interrupted(
        self,
        conversation_id: UUID,
        turn_id: UUID,
    ) -> None:
        await sync_to_async(
            self._mark_incomplete_assistant_messages_interrupted,
            thread_sensitive=True,
        )(conversation_id, turn_id)

    def _mark_incomplete_assistant_messages_interrupted(
        self,
        conversation_id: UUID,
        turn_id: UUID,
    ) -> None:
        MessageRecord.objects.filter(
            conversation_id=conversation_id,
            turn_id=turn_id,
            role=MessageRole.ASSISTANT.value,
            completed=False,
        ).update(interrupted=True)

    # ------------------------------------------------------------------
    # Phase 5 facade projection surface
    # ------------------------------------------------------------------

    @_db_thread
    async def create_harness(self, harness: HarnessInstance) -> HarnessProjection: ...

    @transaction.atomic
    def _create_harness(self, harness: HarnessInstance) -> HarnessProjection:
        row = HarnessRecord.objects.create(
            harness_id=harness.id,
            owner_id=harness.owner_id,
            name=harness.name,
            kind=harness.kind.value,
            configuration=_json(harness.configuration),
            created_at=harness.created_at,
        )
        return harness_from_row(row)

    @_db_thread
    async def list_harnesses(
        self,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[HarnessProjection]: ...

    def _list_harnesses(
        self,
        owner_id: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[HarnessProjection]:
        page_size = clamp_page_limit(limit)
        qs = HarnessRecord.objects.filter(owner_id=owner_id).order_by("-created_at", "-harness_id")
        qs = apply_desc_datetime_cursor(qs, cursor, "created_at", "harness_id")
        rows = list(qs[: page_size + 1])
        items = rows[:page_size]
        next_cursor = None
        if len(rows) > page_size and items:
            last = items[-1]
            next_cursor = encode_cursor(sort=last.created_at.isoformat(), id=last.harness_id)
        return Page(items=tuple(harness_from_row(r) for r in items), next_cursor=next_cursor)

    @_db_thread
    async def get_harness(self, harness_id: UUID, owner_id: str) -> HarnessProjection: ...

    def _get_harness(self, harness_id: UUID, owner_id: str) -> HarnessProjection:
        row = HarnessRecord.objects.filter(harness_id=harness_id, owner_id=owner_id).first()
        if row is None:
            raise not_found("harness")
        return harness_from_row(row)

    async def delete_harness(self, harness_id: UUID, owner_id: str) -> None:
        await sync_to_async(self._delete_harness, thread_sensitive=True)(harness_id, owner_id)

    @transaction.atomic
    def _delete_harness(self, harness_id: UUID, owner_id: str) -> None:
        row = (
            HarnessRecord.objects.select_for_update()
            .filter(harness_id=harness_id, owner_id=owner_id)
            .first()
        )
        if row is None:
            raise not_found("harness")
        if ConversationBindingRecord.objects.filter(
            harness_instance_id=harness_id,
            is_active=True,
            conversation__status__in=(
                ConversationStatus.RUNNING.value,
                ConversationStatus.WAITING.value,
                ConversationStatus.BACKGROUND_ACTIVE.value,
            ),
        ).exists():
            raise DomainError(ErrorCode.HARNESS_IN_USE, "harness has an active turn")
        row.delete()

    @_db_thread
    async def save_harness_probe(
        self,
        harness_id: UUID,
        owner_id: str,
        capabilities: HarnessCapabilities,
        *,
        probed_at: datetime,
    ) -> HarnessProbeProjection: ...

    @transaction.atomic
    def _save_harness_probe(
        self,
        harness_id: UUID,
        owner_id: str,
        capabilities: HarnessCapabilities,
        probed_at: datetime,
    ) -> HarnessProbeProjection:
        row = (
            HarnessRecord.objects.select_for_update()
            .filter(harness_id=harness_id, owner_id=owner_id)
            .first()
        )
        if row is None:
            raise not_found("harness")
        row.last_probe = _json(capabilities)
        row.last_probed_at = probed_at
        row.save(update_fields=("last_probe", "last_probed_at"))
        return probe_from_row(row)

    @_db_thread
    async def get_harness_probe(
        self,
        harness_id: UUID,
        owner_id: str,
    ) -> HarnessProbeProjection: ...

    def _get_harness_probe(self, harness_id: UUID, owner_id: str) -> HarnessProbeProjection:
        row = HarnessRecord.objects.filter(harness_id=harness_id, owner_id=owner_id).first()
        if row is None:
            raise not_found("harness")
        return probe_from_row(row)

    @_db_thread
    async def list_configured_harnesses_for_readiness(self) -> Sequence[HarnessProjection]: ...

    def _list_configured_harnesses_for_readiness(self) -> Sequence[HarnessProjection]:
        rows = HarnessRecord.objects.order_by("harness_id")
        return tuple(harness_from_row(row) for row in rows)

    @_db_thread
    async def has_fresh_harness_probe(
        self,
        *,
        now: datetime,
        max_age_seconds: int = 300,
    ) -> bool: ...

    def _has_fresh_harness_probe(self, now: datetime, max_age_seconds: int = 300) -> bool:
        cutoff = now - timedelta(seconds=max_age_seconds)
        return HarnessRecord.objects.filter(last_probed_at__gt=cutoff).exists()

    @_db_thread
    async def list_conversations(
        self,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
        include_archived: bool = True,
        ids: Collection[UUID] | None = None,
    ) -> Page[ConversationShell]: ...

    def _list_conversations(
        self,
        owner_id: str,
        cursor: str | None = None,
        limit: int = 50,
        include_archived: bool = True,
        ids: Collection[UUID] | None = None,
    ) -> Page[ConversationShell]:
        page_size = clamp_page_limit(limit)
        # The shell columns: ``shell_from_row`` never reads the state blob.
        qs = ConversationAggregate.objects.defer("state").filter(
            owner_id=owner_id,
            deleted_at__isnull=True,
        )
        if not include_archived:
            qs = qs.filter(archived_at__isnull=True)
        if ids is not None:
            qs = qs.filter(conversation_id__in=list(ids))
        qs = qs.order_by("-updated_at", "-conversation_id")
        qs = apply_desc_datetime_cursor(qs, cursor, "updated_at", "conversation_id")
        rows = list(qs[: page_size + 1])
        items = rows[:page_size]
        next_cursor = None
        if len(rows) > page_size and items:
            last = items[-1]
            next_cursor = encode_cursor(sort=last.updated_at.isoformat(), id=last.conversation_id)
        return Page(items=tuple(shell_from_row(r) for r in items), next_cursor=next_cursor)

    @_db_thread
    async def search_conversations(
        self,
        owner_id: str,
        query: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ConversationSearchHit]: ...

    def _search_conversations(
        self,
        owner_id: str,
        query: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ConversationSearchHit]:
        page_size = clamp_page_limit(limit)
        parsed = parse_search_query(query)
        cursor_values = (
            decode_search_cursor(cursor, digest=parsed.digest) if cursor is not None else None
        )

        score_params: list[Any] = []
        score_sql = _sql_rank(parsed, score_params)
        joins = ""
        predicates = [
            "c.owner_id = %s",
            "d.owner_id = %s",
            "c.deleted_at IS NULL",
        ]
        predicate_params: list[Any] = [owner_id, owner_id]
        if connection.vendor == "postgresql":
            for clause in parsed.positive:
                function = (
                    "phraseto_tsquery"
                    if clause.is_phrase or len(clause.tokens) > 1
                    else "plainto_tsquery"
                )
                predicates.append(f"d.search_vector @@ {function}('simple', %s)")
                predicate_params.append(clause.normalized)
        else:
            joins = " JOIN talktoharnesses_search_document_fts f ON f.rowid = d.rowid"
            fts_terms: list[str] = []
            for clause in parsed.positive:
                if clause.is_phrase or len(clause.tokens) > 1:
                    fts_terms.append(escape_fts5_token(clause.normalized))
                else:
                    fts_terms.extend(escape_fts5_token(token) for token in clause.tokens)
            predicates.append("talktoharnesses_search_document_fts MATCH %s")
            predicate_params.append(" AND ".join(fts_terms))

        filters = parsed.filters
        if filters.pinned is True:
            predicates.append("c.pinned_at IS NOT NULL")
        if filters.archived is True:
            predicates.append("c.archived_at IS NOT NULL")
        if filters.has_interaction is True:
            predicates.append("c.has_pending_interactions = %s")
            predicate_params.append(True)
        if filters.harness is not None:
            predicates.append("c.harness_kind = %s")
            predicate_params.append(filters.harness.value)
        if filters.before is not None:
            predicates.append("c.updated_at < %s")
            predicate_params.append(filters.before)
        if filters.after is not None:
            predicates.append("c.updated_at >= %s")
            predicate_params.append(filters.after)
        for clause in parsed.exclusions:
            exclusion = _sql_occurrences("d.normalized_text", clause.normalized, predicate_params)
            predicates.append(f"{exclusion} = 0")

        inner_sql = (
            "SELECT c.conversation_id, c.updated_at, "
            f"{score_sql} AS search_rank "
            "FROM talktoharnesses_search_document d "
            "JOIN talktoharnesses_conversation c "
            f"ON c.conversation_id = d.conversation_id{joins} "
            f"WHERE {' AND '.join(predicates)}"
        )
        params = score_params + predicate_params
        outer_predicate = ""
        if cursor_values is not None:
            cursor_rank, cursor_updated, cursor_id = cursor_values
            database_cursor_updated = connection.ops.adapt_datetimefield_value(cursor_updated)
            database_cursor_id: Any = (
                cursor_id if connection.vendor == "postgresql" else cursor_id.hex
            )
            outer_predicate = (
                "WHERE (search_rank < %s "
                "OR (search_rank = %s AND updated_at < %s) "
                "OR (search_rank = %s AND updated_at = %s AND conversation_id < %s)) "
            )
            params.extend(
                (
                    cursor_rank,
                    cursor_rank,
                    database_cursor_updated,
                    cursor_rank,
                    database_cursor_updated,
                    database_cursor_id,
                )
            )
        sql = (
            "SELECT conversation_id, search_rank "
            f"FROM ({inner_sql}) ranked {outer_predicate}"
            "ORDER BY search_rank DESC, updated_at DESC, conversation_id DESC "
            "LIMIT %s"
        )
        params.append(page_size + 1)
        with connection.cursor() as db_cursor:
            db_cursor.execute(sql, params)
            ranked_ids = [(UUID(str(row[0])), int(row[1])) for row in db_cursor.fetchall()]
        if not ranked_ids:
            return Page(items=(), next_cursor=None)

        selected = ranked_ids[:page_size]
        selected_ids = [conversation_id for conversation_id, _score in selected]
        rows = {
            row.conversation_id: row
            for row in ConversationAggregate.objects.defer("state").filter(
                conversation_id__in=selected_ids
            )
        }
        docs = {
            cast(UUID, doc.pk): doc
            # The snippet only, not the indexed text.
            for doc in SearchDocument.objects.filter(conversation_id__in=selected_ids).only(
                "snippet_text"
            )
        }
        page_rows = [
            (score, rows[conversation_id], docs[conversation_id])
            for conversation_id, score in selected
        ]
        next_cursor = None
        if len(ranked_ids) > page_size and page_rows:
            last_score, last_row, _ = page_rows[-1]
            next_cursor = encode_search_cursor(
                rank=last_score,
                updated_at=last_row.updated_at.isoformat(),
                id=last_row.conversation_id,
                digest=parsed.digest,
            )

        hits: list[ConversationSearchHit] = []
        for _score, row, doc in page_rows:
            hits.append(
                ConversationSearchHit(
                    conversation=shell_from_row(row),
                    snippet=build_snippet(parsed, doc.snippet_text),
                )
            )
        return Page(items=tuple(hits), next_cursor=next_cursor)

    @_db_thread
    async def get_conversation_snapshot(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        include_deleted: bool = False,
    ) -> ConversationSnapshot: ...

    def _get_conversation_snapshot(
        self,
        conversation_id: UUID,
        owner_id: str,
        include_deleted: bool = False,
    ) -> ConversationSnapshot:
        """Read a consistent snapshot without taking the aggregate write lock.

        Projection rows are written in the same transaction as the aggregate, so a
        commit landing between the aggregate read and the projection reads would
        return rows newer than ``sequence``. Detect that by re-reading the sequence
        afterwards and retry; commits are short, so a retry is rare.
        """
        query = ConversationAggregate.objects.filter(
            conversation_id=conversation_id,
            owner_id=owner_id,
        )
        if not include_deleted:
            query = query.filter(deleted_at__isnull=True)
        for _ in range(_SNAPSHOT_READ_ATTEMPTS):
            row = query.first()
            if row is None:
                raise not_found("conversation")
            snapshot = self._build_conversation_snapshot(row)
            current = query.values_list("version", "next_event_sequence").first()
            if current == (row.version, row.next_event_sequence):
                return snapshot
        with transaction.atomic():
            row = query.select_for_update().first()
            if row is None:
                raise not_found("conversation")
            return self._build_conversation_snapshot(row)

    def _build_conversation_snapshot(self, row: ConversationAggregate) -> ConversationSnapshot:
        conversation_id = row.conversation_id
        state = _load(ConversationState, row.state)
        high_water = max(0, row.next_event_sequence - 1)

        user_turns = list(
            TurnRecord.objects.filter(
                conversation_id=conversation_id,
                user_message_id__isnull=False,
            ).order_by("-order_index", "-turn_id")[:20]
        )
        # Present newest-first selection in chronological order for the detail payload.
        user_turns.reverse()
        turn_projections = tuple(turn_from_row(t) for t in user_turns)
        turn_ids = [turn.turn_id for turn in user_turns]
        messages = tuple(
            message_from_row(message)
            for message in MessageRecord.objects.filter(turn_id__in=turn_ids).order_by(
                "turn__order_index", "order_index", "created_at", "message_id"
            )
        )
        tools = tuple(
            tool_from_row(tool)
            for tool in ToolRecord.objects.filter(turn_id__in=turn_ids)
            .defer("full_output")
            .order_by("turn__order_index", "order_index", "tool_id")
        )
        plans = tuple(
            plan_from_row(plan)
            for plan in PlanRecord.objects.filter(turn_id__in=turn_ids).order_by(
                "order_index", "plan_id"
            )
        )
        activity = tuple(
            activity_from_row(item)
            for item in ActivityRecord.objects.filter(parent_turn_id__in=turn_ids).order_by(
                "created_at", "activity_id"
            )
        )

        pending_rows = InteractionRecord.objects.filter(
            conversation_id=conversation_id,
            status__in=(InteractionStatus.PENDING.value, InteractionStatus.DRAFT.value),
        ).order_by("created_at", "interaction_id")
        pending = tuple(interaction_from_row(r) for r in pending_rows)

        active_command = None
        if state.active_turn is not None and state.active_turn.command_id is not None:
            cmd = state.commands.get(state.active_turn.command_id)
            if cmd is not None:
                active_command = CommandProjection.from_command(cmd)
        elif state.queued_turn is not None and state.queued_turn.command_id is not None:
            cmd = state.commands.get(state.queued_turn.command_id)
            if cmd is not None:
                active_command = CommandProjection.from_command(cmd)

        detail = ConversationDetail(
            conversation=state.conversation,
            **ConversationDetail.binding_projection(state.binding),
            turns=turn_projections,
            messages=messages,
            tools=tools,
            plans=plans,
            activity=activity,
            pending_interactions=pending,
            active_command=active_command,
        )
        return ConversationSnapshot(sequence=high_water, detail=detail)

    @_db_thread
    async def get_high_water_sequence(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        include_deleted: bool = False,
    ) -> int: ...

    def _get_high_water_sequence(
        self,
        conversation_id: UUID,
        owner_id: str,
        include_deleted: bool = False,
    ) -> int:
        query = ConversationAggregate.objects.filter(
            conversation_id=conversation_id,
            owner_id=owner_id,
        )
        if not include_deleted:
            query = query.filter(deleted_at__isnull=True)
        # One column, not the row with its state blob: streams read this on
        # every wakeup.
        next_sequence = query.values_list("next_event_sequence", flat=True).first()
        if next_sequence is None:
            raise not_found("conversation")
        return max(0, next_sequence - 1)

    @_db_thread
    async def page_turns(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[TurnProjection]: ...

    def _page_turns(
        self,
        conversation_id: UUID,
        owner_id: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[TurnProjection]:
        self._require_owned_conversation(conversation_id, owner_id)
        page_size = clamp_page_limit(limit)
        qs = TurnRecord.objects.filter(conversation_id=conversation_id).order_by(
            "-order_index", "-turn_id"
        )
        qs = apply_desc_int_cursor(qs, cursor, "order_index", "turn_id")
        rows = list(qs[: page_size + 1])
        items = rows[:page_size]
        next_cursor = None
        if len(rows) > page_size and items:
            last = items[-1]
            next_cursor = encode_cursor(sort=str(last.order_index), id=last.turn_id)
        return Page(items=tuple(turn_from_row(r) for r in items), next_cursor=next_cursor)

    @_db_thread
    async def query_turn_summaries(
        self,
        owner_id: str,
        query: TurnSummaryQuery,
    ) -> TurnSummaries: ...

    def _query_turn_summaries(self, owner_id: str, query: TurnSummaryQuery) -> TurnSummaries:
        page_size = clamp_page_limit(query.limit)
        qs = TurnRecord.objects.filter(
            conversation_id__in=list(query.conversation_ids),
            conversation__owner_id=owner_id,
            conversation__deleted_at__isnull=True,
            # The turns the conversations ran: one an import or a fork copied
            # is their history, and no run of theirs.
            copied=False,
        )
        if query.before is not None:
            keyset = models.Q(created_at__lt=query.before)
            if query.before_id is not None:
                keyset |= models.Q(created_at=query.before, turn_id__lt=query.before_id)
            qs = qs.filter(keyset)
        if query.since is not None:
            qs = qs.filter(created_at__gte=query.since)
        if query.statuses is not None:
            qs = qs.filter(status__in=[status.value for status in query.statuses])
        if query.harness_kinds is not None:
            qs = qs.filter(conversation__harness_kind__in=[k.value for k in query.harness_kinds])
        if query.text:
            messages = MessageRecord.objects.filter(message_id=models.OuterRef("user_message_id"))
            if query.text_before:
                messages = messages.annotate(
                    marker_at=StrIndex("text", models.Value(query.text_before))
                ).annotate(
                    searched=models.Case(
                        models.When(
                            marker_at__gt=0,
                            then=Substr("text", 1, models.F("marker_at") - 1),
                        ),
                        default=models.F("text"),
                        output_field=models.TextField(),
                    )
                )
                messages = messages.filter(searched__icontains=query.text)
            else:
                messages = messages.filter(text__icontains=query.text)
            qs = qs.filter(models.Exists(messages))
        rows = list(
            qs.select_related("usagerecordrow")
            .annotate(
                summary_title=models.F("conversation__title"),
                summary_harness_kind=models.F("conversation__harness_kind"),
                summary_model=models.F("conversation__model"),
            )
            .order_by("-created_at", "-turn_id")[: page_size + 1]
        )
        page = rows[:page_size]
        turn_ids = [row.turn_id for row in page]
        tool_counts: dict[UUID, int] = {
            turn_id: count
            for turn_id, count in ToolRecord.objects.filter(turn_id__in=turn_ids)
            .values("turn_id")
            .annotate(count=models.Count("tool_id"))
            .values_list("turn_id", "count")
        }
        message_ids = [row.user_message_id for row in page if row.user_message_id is not None]
        prompts: dict[UUID, str] = {
            message_id: prompt
            for message_id, prompt in MessageRecord.objects.filter(message_id__in=message_ids)
            .annotate(prompt=Substr("text", 1, TURN_SUMMARY_PROMPT_CHARS))
            .values_list("message_id", "prompt")
        }
        return TurnSummaries(
            items=tuple(
                turn_summary_from_row(
                    row,
                    prompt=prompts.get(row.user_message_id, "")
                    if row.user_message_id is not None
                    else "",
                    tool_calls=tool_counts.get(row.turn_id, 0),
                )
                for row in page
            ),
            has_more=len(rows) > page_size,
        )

    @_db_thread
    async def conversation_usage(
        self,
        owner_id: str,
        conversation_ids: Collection[UUID],
    ) -> tuple[ConversationUsage, ...]: ...

    def _conversation_usage(
        self,
        owner_id: str,
        conversation_ids: Collection[UUID],
    ) -> tuple[ConversationUsage, ...]:
        owned = list(
            ConversationAggregate.objects.filter(
                owner_id=owner_id,
                deleted_at__isnull=True,
                conversation_id__in=list(conversation_ids),
            )
            .order_by("conversation_id")
            .values_list("conversation_id", flat=True)
        )
        if not owned:
            return ()
        turn_totals = {
            row["conversation_id"]: row
            # Its own turns: the ones an import or a fork copied are not counted.
            for row in TurnRecord.objects.filter(conversation_id__in=owned, copied=False)
            .values("conversation_id")
            .annotate(
                turns=models.Count("turn_id"),
                first_turn_at=models.Min("created_at"),
            )
        }
        usage: dict[UUID, list[TurnUsageProjection]] = {}
        for row in UsageRecordRow.objects.filter(conversation_id__in=owned).only(
            "conversation_id", *TOKEN_FIELDS, "cost", "currency"
        ):
            usage.setdefault(cast(UUID, row.conversation_id), []).append(usage_from_row(row))
        summaries: list[ConversationUsage] = []
        for conversation_id in owned:
            totals = turn_totals.get(conversation_id, {})
            summaries.append(
                summarize_conversation_usage(
                    conversation_id,
                    turns=int(totals.get("turns", 0)),
                    first_turn_at=totals.get("first_turn_at"),
                    usage=usage.get(conversation_id, ()),
                )
            )
        return tuple(summaries)

    @_db_thread
    async def record_turn_model_calls(
        self,
        conversation_id: UUID,
        turn_id: UUID,
        report: TurnModelCallsReport,
        *,
        now: datetime,
    ) -> None: ...

    def _record_turn_model_calls(
        self,
        conversation_id: UUID,
        turn_id: UUID,
        report: TurnModelCallsReport,
        *,
        now: datetime,
    ) -> None:
        model_call_store.record_turn_model_calls(conversation_id, turn_id, report, now=now)

    @_db_thread
    async def get_turn_model_calls(
        self,
        conversation_id: UUID,
        owner_id: str,
        turn_id: UUID,
    ) -> TurnModelCalls: ...

    def _get_turn_model_calls(
        self,
        conversation_id: UUID,
        owner_id: str,
        turn_id: UUID,
    ) -> TurnModelCalls:
        status = self._owned_turn_status(conversation_id, owner_id, turn_id)
        return model_call_store.get_turn_model_calls(conversation_id, turn_id, status)

    @_db_thread
    async def get_model_call_sections(
        self,
        conversation_id: UUID,
        owner_id: str,
        turn_id: UUID,
        index: int,
    ) -> ModelCallSections: ...

    def _get_model_call_sections(
        self,
        conversation_id: UUID,
        owner_id: str,
        turn_id: UUID,
        index: int,
    ) -> ModelCallSections:
        self._owned_turn_status(conversation_id, owner_id, turn_id)
        return model_call_store.get_model_call_sections(conversation_id, turn_id, index)

    def _owned_turn_status(self, conversation_id: UUID, owner_id: str, turn_id: UUID) -> TurnStatus:
        # Ownership and the turn in one query; when it finds nothing, the
        # ownership check alone says which of the two is missing.
        status = (
            TurnRecord.objects.filter(
                conversation_id=conversation_id,
                turn_id=turn_id,
                conversation__owner_id=owner_id,
                conversation__deleted_at__isnull=True,
            )
            .values_list("status", flat=True)
            .first()
        )
        if status is None:
            self._require_owned_conversation(conversation_id, owner_id)
            raise not_found("turn")
        return TurnStatus(status)

    @_db_thread
    async def page_messages(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[MessageProjection]: ...

    def _page_messages(
        self,
        conversation_id: UUID,
        owner_id: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[MessageProjection]:
        self._require_owned_conversation(conversation_id, owner_id)
        page_size = clamp_page_limit(limit)
        qs = MessageRecord.objects.filter(conversation_id=conversation_id).order_by(
            "-order_index", "-message_id"
        )
        qs = apply_desc_int_cursor(qs, cursor, "order_index", "message_id")
        rows = list(qs[: page_size + 1])
        items = rows[:page_size]
        next_cursor = None
        if len(rows) > page_size and items:
            last = items[-1]
            next_cursor = encode_cursor(sort=str(last.order_index), id=last.message_id)
        return Page(items=tuple(message_from_row(r) for r in items), next_cursor=next_cursor)

    @_db_thread
    async def page_tools(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ToolProjection]: ...

    def _page_tools(
        self,
        conversation_id: UUID,
        owner_id: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ToolProjection]:
        self._require_owned_conversation(conversation_id, owner_id)
        page_size = clamp_page_limit(limit)
        qs = ToolRecord.objects.filter(conversation_id=conversation_id).defer("full_output")
        qs = qs.order_by("-order_index", "-tool_id")
        qs = apply_desc_int_cursor(qs, cursor, "order_index", "tool_id")
        rows = list(qs[: page_size + 1])
        items = rows[:page_size]
        next_cursor = None
        if len(rows) > page_size and items:
            last = items[-1]
            next_cursor = encode_cursor(sort=str(last.order_index), id=last.tool_id)
        return Page(items=tuple(tool_from_row(r) for r in items), next_cursor=next_cursor)

    @_db_thread
    async def page_plans(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[PlanProjection]: ...

    def _page_plans(
        self,
        conversation_id: UUID,
        owner_id: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[PlanProjection]:
        self._require_owned_conversation(conversation_id, owner_id)
        page_size = clamp_page_limit(limit)
        qs = PlanRecord.objects.filter(conversation_id=conversation_id).order_by(
            "-order_index", "-plan_id"
        )
        qs = apply_desc_int_cursor(qs, cursor, "order_index", "plan_id")
        rows = list(qs[: page_size + 1])
        items = rows[:page_size]
        next_cursor = None
        if len(rows) > page_size and items:
            last = items[-1]
            next_cursor = encode_cursor(sort=str(last.order_index), id=last.plan_id)
        return Page(items=tuple(plan_from_row(r) for r in items), next_cursor=next_cursor)

    @_db_thread
    async def page_activity(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ActivityProjection]: ...

    def _page_activity(
        self,
        conversation_id: UUID,
        owner_id: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ActivityProjection]:
        self._require_owned_conversation(conversation_id, owner_id)
        page_size = clamp_page_limit(limit)
        qs = ActivityRecord.objects.filter(conversation_id=conversation_id).order_by(
            "-created_at", "-activity_id"
        )
        qs = apply_desc_datetime_cursor(qs, cursor, "created_at", "activity_id")
        rows = list(qs[: page_size + 1])
        items = rows[:page_size]
        next_cursor = None
        if len(rows) > page_size and items:
            last = items[-1]
            next_cursor = encode_cursor(sort=last.created_at.isoformat(), id=last.activity_id)
        return Page(items=tuple(activity_from_row(r) for r in items), next_cursor=next_cursor)

    @_db_thread
    async def page_pending_interactions(
        self,
        conversation_id: UUID,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[InteractionProjection]: ...

    def _page_pending_interactions(
        self,
        conversation_id: UUID,
        owner_id: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[InteractionProjection]:
        self._require_owned_conversation(conversation_id, owner_id)
        page_size = clamp_page_limit(limit)
        qs = InteractionRecord.objects.filter(
            conversation_id=conversation_id,
            status__in=(InteractionStatus.PENDING.value, InteractionStatus.DRAFT.value),
        ).order_by("created_at", "interaction_id")
        qs = apply_asc_datetime_cursor(qs, cursor, "created_at", "interaction_id")
        rows = list(qs[: page_size + 1])
        items = rows[:page_size]
        next_cursor = None
        if len(rows) > page_size and items:
            last = items[-1]
            next_cursor = encode_cursor(sort=last.created_at.isoformat(), id=last.interaction_id)
        return Page(items=tuple(interaction_from_row(r) for r in items), next_cursor=next_cursor)

    @_db_thread
    async def commit_facade_mutation(
        self,
        conversation_id: UUID,
        owner_id: str,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command] = (),
        interaction_answers: Sequence[InteractionAnswer] = (),
    ) -> Sequence[ConversationEvent]: ...

    @transaction.atomic
    def _commit_facade_mutation(
        self,
        conversation_id: UUID,
        owner_id: str,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command] = (),
        interaction_answers: Sequence[InteractionAnswer] = (),
    ) -> Sequence[ConversationEvent]:
        row = (
            _locked_for_commit().filter(conversation_id=conversation_id, owner_id=owner_id).first()
        )
        # Soft-deleted or cross-owner rows look like missing resources; an
        # already-deleted row is allowed only when the mutation keeps it deleted.
        if (
            row is None
            or (row.deleted_at is not None and state.conversation.deleted_at is None)
            or state.conversation.owner_id != owner_id
        ):
            raise not_found("conversation")

        committed = self._commit_batch(
            conversation_id,
            expected_version,
            state,
            events,
            commands=commands,
            locked_row=row,
        )
        if interaction_answers:
            # An answer already stored stays as it is.
            InteractionAnswerRecord.objects.bulk_create(
                [
                    InteractionAnswerRecord(
                        interaction_id=answer.interaction_id,
                        data=_json(answer),
                        submitted_at=answer.submitted_at,
                    )
                    for answer in interaction_answers
                ],
                ignore_conflicts=True,
            )
        return committed

    def _require_owned_conversation(self, conversation_id: UUID, owner_id: str) -> None:
        exists = ConversationAggregate.objects.filter(
            conversation_id=conversation_id,
            owner_id=owner_id,
            deleted_at__isnull=True,
        ).exists()
        if not exists:
            raise not_found("conversation")
