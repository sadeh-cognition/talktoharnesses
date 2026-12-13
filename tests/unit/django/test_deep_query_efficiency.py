"""Regression tests for deep database query-efficiency optimizations."""

from __future__ import annotations

import importlib
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from tests.phase8_fixtures import NOW, commit_turn, idle_state
from tests.unit.django.test_materialize import _commit, _running_turn

from talktoharnesses.application.persistence import DryRunCounts, WorkerFence
from talktoharnesses.django.models import (
    ActivityRecord,
    CommandRecord,
    ConversationAggregate,
    TurnRecord,
)
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain.enums import (
    ApprovalDecision,
    ApprovalRuleDecision,
    CommandKind,
    CommandStatus,
    ConversationStatus,
    ErrorCode,
    HarnessKind,
    InteractionKind,
    InteractionStatus,
    ObservedDeliveryPhase,
    RecoveryAction,
    RecoveryReasonCode,
    RecoveryResultCode,
    RecoveryTrigger,
    TurnStatus,
)
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import (
    ActivityStartedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    ConversationTitleUpdatedPayload,
    PlanCreatedPayload,
    ToolRequestedPayload,
    TurnStartedPayload,
)
from talktoharnesses.domain.models import (
    AnyActionMatcher,
    ApprovalRequestPayload,
    ApprovalRule,
    Command,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessInstance,
    InteractionAnswer,
    PendingInteraction,
    SubmitTurnPayload,
    Turn,
    UserRuleScope,
)

_STATE_COLUMN = re.compile(r'"talktoharnesses_conversation"\."state"')


def _statements(queries: CaptureQueriesContext) -> list[str]:
    return [q["sql"] for q in queries.captured_queries]


def _reads_state(queries: CaptureQueriesContext) -> list[str]:
    return [
        sql
        for sql in _statements(queries)
        if sql.lstrip().upper().startswith("SELECT") and _STATE_COLUMN.search(sql)
    ]


@pytest.mark.django_db(transaction=True)
def test_snapshot_activity_query_scopes_conversation_and_skips_turn_joins() -> None:
    persistence = DjangoPersistence()
    state, turn_id = _running_turn(persistence)
    cid = state.conversation.id
    state = _commit(
        persistence,
        state,
        [
            AssistantMessageStartedPayload(turn_id=turn_id, message_id=uuid4()),
            ToolRequestedPayload(
                turn_id=turn_id,
                tool_id=uuid4(),
                tool_name="bash",
            ),
            ActivityStartedPayload(
                activity_id=uuid4(),
                parent_turn_id=turn_id,
                title="subagent",
            ),
        ],
    )

    with CaptureQueriesContext(connection) as queries:
        snapshot = async_to_sync(persistence.get_conversation_snapshot)(cid, "owner")

    assert len(snapshot.detail.turns) == 1
    assert len(snapshot.detail.messages) >= 1
    assert len(snapshot.detail.tools) == 1
    assert len(snapshot.detail.activity) == 1

    sqls = _statements(queries)
    conv_sql = next(sql for sql in sqls if '"talktoharnesses_conversation"' in sql)
    assert '"talktoharnesses_conversation"."runtime_worker_id"' not in conv_sql
    activity_sql = next(sql for sql in sqls if '"talktoharnesses_activity"' in sql)
    assert '"talktoharnesses_activity"."conversation_id"' in activity_sql
    # Message and tool queries no longer join talktoharnesses_turn just to order.
    message_sql = next(sql for sql in sqls if '"talktoharnesses_message"' in sql)
    tool_sql = next(sql for sql in sqls if '"talktoharnesses_tool"' in sql)
    assert "JOIN" not in message_sql.upper()
    assert "JOIN" not in tool_sql.upper()

    with connection.cursor() as cursor:
        cursor.execute(
            'EXPLAIN QUERY PLAN SELECT "activity_id" FROM "talktoharnesses_activity" '
            'WHERE "conversation_id" = %s AND "parent_turn_id" IN (%s)',
            [cid.hex, turn_id.hex],
        )
        plan = " ".join(str(row) for row in cursor.fetchall())
    assert "tth_activity_turn_idx" in plan


@pytest.mark.django_db(transaction=True)
def test_claim_expired_conversations_uses_no_db_now_and_skips_state_blob() -> None:
    persistence = DjangoPersistence()
    # Idle check with no expired conversations: 1 SELECT, no state read.
    with CaptureQueriesContext(connection) as idle_queries:
        claimed_idle = async_to_sync(persistence.claim_expired_conversations)(
            "worker-1", lease_duration=30.0, limit=10
        )
    assert claimed_idle == ()
    idle_selects = [
        sql for sql in _statements(idle_queries) if sql.lstrip().upper().startswith("SELECT")
    ]
    assert len(idle_selects) == 1
    assert _reads_state(idle_queries) == []

    # Active conversation with expired lease and active binding row:
    # takeover reads active_binding_id from ConversationBindingRecord, not state.
    state, _turn_id = _running_turn(persistence)
    cid = state.conversation.id
    ConversationAggregate.objects.filter(conversation_id=cid).update(
        runtime_worker_id="dead-worker",
        runtime_lease_expires_at=datetime.now(UTC) - timedelta(minutes=5),
    )

    with CaptureQueriesContext(connection) as takeover_queries:
        claimed = async_to_sync(persistence.claim_expired_conversations)(
            "worker-2", lease_duration=30.0, limit=10
        )
    assert len(claimed) == 1
    assert claimed[0].conversation_id == cid
    assert _reads_state(takeover_queries) == []
    assert any('"talktoharnesses_binding"' in sql for sql in _statements(takeover_queries))


@pytest.mark.django_db(transaction=True)
def test_worker_snapshot_overlays_only_active_or_pending_commands() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    cid = state.conversation.id

    # Seed settled historical commands directly in CommandRecord (not in state.commands).
    settled_ids = []
    for i in range(5):
        cmd_id = uuid4()
        settled_ids.append(cmd_id)
        cmd = Command(
            id=cmd_id,
            conversation_id=cid,
            kind=CommandKind.SUBMIT_TURN,
            idempotency_key=f"settled-{i}",
            status=CommandStatus.SETTLED,
            payload=SubmitTurnPayload(prompt=f"old {i}"),
            created_at=NOW,
            settled_at=NOW,
        )
        async_to_sync(persistence.accept_command)(cmd)

    # One command that is still ACCEPTED out-of-band (only in CommandRecord).
    active_cmd = Command(
        id=uuid4(),
        conversation_id=cid,
        kind=CommandKind.SUBMIT_TURN,
        idempotency_key="active-oob",
        status=CommandStatus.ACCEPTED,
        payload=SubmitTurnPayload(prompt="new"),
        created_at=NOW,
    )
    async_to_sync(persistence.accept_command)(active_cmd)

    # One command that was DELIVERED in state.commands, then SETTLED via update_command.
    progressed = Command(
        id=uuid4(),
        conversation_id=cid,
        kind=CommandKind.SUBMIT_TURN,
        idempotency_key="progressed",
        status=CommandStatus.DELIVERED,
        payload=SubmitTurnPayload(prompt="prog"),
        created_at=NOW,
    )
    async_to_sync(persistence.accept_command)(progressed)
    updated_state = state.model_copy(update={"commands": {progressed.id: progressed}})
    async_to_sync(persistence.commit_turn_batch)(
        cid,
        state.conversation.version,
        updated_state,
        (),
        (progressed,),
    )
    async_to_sync(persistence.update_command)(
        progressed.model_copy(update={"status": CommandStatus.SETTLED, "settled_at": NOW})
    )

    with CaptureQueriesContext(connection) as queries:
        loaded = async_to_sync(persistence.get_worker_snapshot)(cid)

    # Historical settled commands are not loaded into memory.
    for old_id in settled_ids:
        assert old_id not in loaded.commands
    # Out-of-band active command IS overlaid.
    assert loaded.commands[active_cmd.id].status is CommandStatus.ACCEPTED
    # Command that transitioned from DELIVERED -> SETTLED via update_command IS overlaid.
    assert loaded.commands[progressed.id].status is CommandStatus.SETTLED
    # Aggregate SELECT reads only the state column.
    conv_sql = next(
        sql
        for sql in _statements(queries)
        if '"talktoharnesses_conversation"' in sql and sql.lstrip().upper().startswith("SELECT")
    )
    assert '"talktoharnesses_conversation"."title"' not in conv_sql


@pytest.mark.django_db(transaction=True)
def test_claim_commands_batches_ownership_and_uses_delivery_started_column() -> None:
    persistence = DjangoPersistence()

    def seed_and_claim(count: int, worker_id: str) -> tuple[int, list[str]]:
        for i in range(count):
            state = idle_state(f"owner-{worker_id}-{i}")
            async_to_sync(persistence.save_snapshot)(state)
            cmd = Command(
                id=uuid4(),
                conversation_id=state.conversation.id,
                kind=CommandKind.SUBMIT_TURN,
                idempotency_key=f"claim-{worker_id}-{i}",
                status=CommandStatus.ACCEPTED,
                payload=SubmitTurnPayload(prompt="hi"),
                created_at=NOW,
            )
            async_to_sync(persistence.accept_command)(cmd)
        with CaptureQueriesContext(connection) as queries:
            claimed = async_to_sync(persistence.claim_commands)(
                worker_id, count + 5, lease_duration=30.0
            )
        assert len(claimed) == count
        return len(queries.captured_queries), _statements(queries)

    one_count, one_sqls = seed_and_claim(1, "w-one")
    many_count, many_sqls = seed_and_claim(6, "w-many")

    # Ownership acquisition is batched: query count is constant regardless of conversation count.
    assert many_count == one_count
    # Claim filter uses the dedicated delivery_started_at column, never JSON_EXTRACT.
    for sql in many_sqls:
        assert "JSON_EXTRACT" not in sql.upper()
    assert any('"delivery_started_at" IS NULL' in sql for sql in many_sqls)


@pytest.mark.django_db(transaction=True)
def test_materialize_streaming_deltas_skip_turn_writes_and_title_update_skips_body_scan() -> None:
    persistence = DjangoPersistence()
    state, turn_id = _running_turn(persistence)
    msg_id = uuid4()
    state = _commit(
        persistence,
        state,
        [AssistantMessageStartedPayload(turn_id=turn_id, message_id=msg_id)],
    )

    # Pure streaming delta batch performs zero writes to talktoharnesses_turn.
    with CaptureQueriesContext(connection) as delta_queries:
        state = _commit(
            persistence,
            state,
            [
                AssistantMessageDeltaPayload(
                    turn_id=turn_id, message_id=msg_id, sequence=1, text="hello "
                ),
                AssistantMessageDeltaPayload(
                    turn_id=turn_id, message_id=msg_id, sequence=2, text="world"
                ),
            ],
        )
    turn_writes = [
        sql
        for sql in _statements(delta_queries)
        if '"talktoharnesses_turn"' in sql
        and sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert turn_writes == []

    # Title update updates SearchDocument directly without scanning messages or tools.
    with CaptureQueriesContext(connection) as title_queries:
        state = _commit(
            persistence,
            state,
            [ConversationTitleUpdatedPayload(title_native="Renamed Title")],
        )
    title_sqls = _statements(title_queries)
    assert not any('"talktoharnesses_message"' in sql for sql in title_sqls)
    assert not any('"talktoharnesses_tool"' in sql for sql in title_sqls)
    assert any(
        '"talktoharnesses_search_document"' in sql and sql.lstrip().upper().startswith("UPDATE")
        for sql in title_sqls
    )

    # Multi-item batch caches max order_index across items (at most 1 MAX query per table).
    with CaptureQueriesContext(connection) as multi_queries:
        _commit(
            persistence,
            state,
            [
                AssistantMessageStartedPayload(turn_id=turn_id, message_id=uuid4()),
                ToolRequestedPayload(turn_id=turn_id, tool_id=uuid4(), tool_name="bash"),
                PlanCreatedPayload(turn_id=turn_id, plan_id=uuid4(), items=()),
            ],
        )
    max_queries = [sql for sql in _statements(multi_queries) if "MAX(" in sql.upper()]
    # Only one allocation scan (3 unioned/per-table MAX queries once, not repeated per item).
    assert len(max_queries) <= 3


@pytest.mark.django_db(transaction=True)
def test_single_query_pages_get_turn_and_narrow_handoff_export() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    cid = state.conversation.id
    async_to_sync(commit_turn)(
        persistence,
        state,
        prompt="hello",
        key="k1",
        now=NOW,
        assistant_text="world",
        tool=True,
    )
    turn_id = TurnRecord.objects.filter(conversation_id=cid).values_list("turn_id", flat=True).get()

    # Non-empty pages execute in a single query.
    with CaptureQueriesContext(connection) as turns_q:
        turns_page = async_to_sync(persistence.page_turns)(cid, "owner")
    assert len(turns_page.items) == 1
    assert len(turns_q.captured_queries) == 1

    with CaptureQueriesContext(connection) as msgs_q:
        msgs_page = async_to_sync(persistence.page_messages)(cid, "owner")
    assert len(msgs_page.items) >= 1
    assert len(msgs_q.captured_queries) == 1

    with CaptureQueriesContext(connection) as tools_q:
        tools_page = async_to_sync(persistence.page_tools)(cid, "owner")
    assert len(tools_page.items) == 1
    assert len(tools_q.captured_queries) == 1

    # Foreign owner still raises NOT_FOUND on empty join.
    with pytest.raises(DomainError) as exc:
        async_to_sync(persistence.page_turns)(cid, "stranger")
    assert exc.value.code is ErrorCode.NOT_FOUND

    # Single-turn lookup executes in 1 query and enforces ownership.
    with CaptureQueriesContext(connection) as one_turn_q:
        turn = async_to_sync(persistence.get_turn)(cid, "owner", turn_id)
    assert turn.id == turn_id
    assert len(one_turn_q.captured_queries) == 1
    with pytest.raises(DomainError) as missing_exc:
        async_to_sync(persistence.get_turn)(cid, "owner", uuid4())
    assert missing_exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(DomainError) as turn_exc:
        async_to_sync(persistence.get_turn)(cid, "stranger", turn_id)
    assert turn_exc.value.code is ErrorCode.NOT_FOUND

    # Retained handoff and export leave ConversationAggregate.state unread.
    with CaptureQueriesContext(connection) as handoff_q:
        handoff = async_to_sync(persistence.read_retained_handoff)(cid, owner_id="owner")
        export_doc, title = async_to_sync(persistence.read_retained_export)(cid, "owner")
    assert handoff.entries
    assert export_doc.entries
    assert title
    assert _reads_state(handoff_q) == []


@pytest.mark.django_db(transaction=True)
def test_bulk_leases_active_commands_harness_with_probe_and_rule_replace() -> None:
    persistence = DjangoPersistence()
    cids = []
    for i in range(3):
        state = idle_state(f"owner-{i}")
        async_to_sync(persistence.save_snapshot)(state)
        cids.append(state.conversation.id)
        ConversationAggregate.objects.filter(conversation_id=state.conversation.id).update(
            runtime_worker_id="w-bulk",
            runtime_fence=i + 1,
            runtime_lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )

    # Bulk lease release updates all conversations in 1 SQL UPDATE.
    leases = {cid: idx + 1 for idx, cid in enumerate(cids)}
    with CaptureQueriesContext(connection) as release_q:
        async_to_sync(persistence.release_conversation_leases)(leases, "w-bulk")
    updates = [sql for sql in _statements(release_q) if sql.lstrip().upper().startswith("UPDATE")]
    assert len(updates) == 1
    assert (
        ConversationAggregate.objects.filter(
            conversation_id__in=cids, runtime_worker_id__isnull=True
        ).count()
        == 3
    )

    # list_conversations_with_active_commands returns only conversations with non-terminal cmds.
    async_to_sync(persistence.accept_command)(
        Command(
            id=uuid4(),
            conversation_id=cids[1],
            kind=CommandKind.SUBMIT_TURN,
            idempotency_key="active-only",
            status=CommandStatus.CLAIMED,
            payload=SubmitTurnPayload(prompt="go"),
            created_at=NOW,
        )
    )
    with CaptureQueriesContext(connection) as active_q:
        active = async_to_sync(persistence.list_conversations_with_active_commands)(cids)
    assert active == {cids[1]}
    assert len(active_q.captured_queries) == 1

    # get_harness_with_probe fetches harness and probe in 1 query.
    harness = HarnessInstance(
        id=uuid4(),
        owner_id="owner-h",
        name="codex-1",
        kind=HarnessKind.CODEX,
        configuration=HarnessConfiguration(kind=HarnessKind.CODEX, working_directory="/ws"),
        created_at=NOW,
    )
    async_to_sync(persistence.create_harness)(harness)
    async_to_sync(persistence.save_harness_probe)(
        harness.id,
        "owner-h",
        HarnessCapabilities(kind=HarnessKind.CODEX, version="1.0"),
        probed_at=NOW,
    )
    with CaptureQueriesContext(connection) as harness_q:
        h_proj, p_proj = async_to_sync(persistence.get_harness_with_probe)(harness.id, "owner-h")
    assert h_proj.id == harness.id
    assert p_proj is not None and p_proj.capabilities.version == "1.0"
    assert len(harness_q.captured_queries) == 1

    # replace_approval_rule preserves created_at without caller pre-fetching the rule.
    original_created = NOW - timedelta(hours=2)
    rule = ApprovalRule(
        id=uuid4(),
        principal_id="owner-h",
        decision=ApprovalRuleDecision.ALLOW,
        scope=UserRuleScope(user_id="owner-h"),
        matcher=AnyActionMatcher(),
        created_at=original_created,
        updated_at=original_created,
    )
    async_to_sync(persistence.create_approval_rule)(rule)
    replaced = async_to_sync(persistence.replace_approval_rule)(
        rule.model_copy(
            update={
                "decision": ApprovalRuleDecision.DENY,
                "created_at": NOW,
                "updated_at": NOW,
            }
        )
    )
    assert replaced.decision is ApprovalRuleDecision.DENY
    assert replaced.created_at == original_created


@pytest.mark.django_db(transaction=True)
def test_preview_all_retention_uses_constant_queries_without_state_blob() -> None:
    persistence = DjangoPersistence()
    now = datetime.now(UTC)
    old = now - timedelta(days=90)
    for owner in ("a", "b", "c", "d"):
        async_to_sync(persistence.replace_retention_policy)(owner, 1, now=now)
        state = idle_state(owner)
        async_to_sync(persistence.save_snapshot)(state)
        TurnRecord.objects.create(
            turn_id=uuid4(),
            conversation_id=state.conversation.id,
            status=TurnStatus.COMPLETED.value,
            created_at=old,
            started_at=old,
            completed_at=old,
            order_index=1,
        )
        deleted_state = idle_state(owner)
        async_to_sync(persistence.save_snapshot)(deleted_state)
        ConversationAggregate.objects.filter(conversation_id=deleted_state.conversation.id).update(
            deleted_at=old
        )

    # Add a conversation with running activity that must be excluded from pruning.
    blocked = idle_state("a")
    async_to_sync(persistence.save_snapshot)(blocked)
    blocked_turn_id = uuid4()
    TurnRecord.objects.create(
        turn_id=blocked_turn_id,
        conversation_id=blocked.conversation.id,
        status=TurnStatus.COMPLETED.value,
        created_at=old,
        started_at=old,
        completed_at=old,
        order_index=1,
    )
    ActivityRecord.objects.create(
        activity_id=uuid4(),
        conversation_id=blocked.conversation.id,
        parent_turn_id=blocked_turn_id,
        status="running",
        created_at=now,
    )
    # Add a waiting conversation with an expired waiting turn (eligible: counted in waiting_turns).
    waiting_expired = idle_state("b")
    async_to_sync(persistence.save_snapshot)(waiting_expired)
    ConversationAggregate.objects.filter(conversation_id=waiting_expired.conversation.id).update(
        status=ConversationStatus.WAITING.value
    )
    TurnRecord.objects.create(
        turn_id=uuid4(),
        conversation_id=waiting_expired.conversation.id,
        status=TurnStatus.COMPLETED.value,
        created_at=old,
        started_at=old,
        completed_at=old,
        order_index=1,
    )
    TurnRecord.objects.create(
        turn_id=uuid4(),
        conversation_id=waiting_expired.conversation.id,
        status=TurnStatus.WAITING.value,
        created_at=old,
        started_at=old,
        order_index=2,
    )
    # Add a waiting conversation with a fresh waiting turn (must be excluded).
    waiting_fresh = idle_state("c")
    async_to_sync(persistence.save_snapshot)(waiting_fresh)
    ConversationAggregate.objects.filter(conversation_id=waiting_fresh.conversation.id).update(
        status=ConversationStatus.WAITING.value
    )
    TurnRecord.objects.create(
        turn_id=uuid4(),
        conversation_id=waiting_fresh.conversation.id,
        status=TurnStatus.COMPLETED.value,
        created_at=old,
        started_at=old,
        completed_at=old,
        order_index=1,
    )
    TurnRecord.objects.create(
        turn_id=uuid4(),
        conversation_id=waiting_fresh.conversation.id,
        status=TurnStatus.WAITING.value,
        created_at=now,
        started_at=now,
        order_index=2,
    )

    with CaptureQueriesContext(connection) as queries:
        counts = async_to_sync(persistence.preview_all_retention)(now=now)

    assert counts == DryRunCounts(
        soft_deleted_conversations=4,
        history_conversations=5,
        terminal_turns=5,
        waiting_turns=1,
    )
    assert _reads_state(queries) == []
    # Strictly constant 3 SQL queries regardless of owner or policy count.
    assert len(queries.captured_queries) == 3

    # Add multiple distinct custom retention lengths (2, 3, 4 months) plus a
    # default-policy owner (6 months): query count stays strictly 3.
    for owner, months, turn_age_days in (
        ("m2", 2, 75),
        ("m3", 3, 75),  # younger than 3 months: not eligible
        ("m4", 4, 150),
        ("default-owner", None, 210),
    ):
        if months is not None:
            async_to_sync(persistence.replace_retention_policy)(owner, months, now=now)
        st = idle_state(owner)
        async_to_sync(persistence.save_snapshot)(st)
        ts = now - timedelta(days=turn_age_days)
        TurnRecord.objects.create(
            turn_id=uuid4(),
            conversation_id=st.conversation.id,
            status=TurnStatus.COMPLETED.value,
            created_at=ts,
            started_at=ts,
            completed_at=ts,
            order_index=1,
        )

    with CaptureQueriesContext(connection) as multi_policy_queries:
        multi_counts = async_to_sync(persistence.preview_all_retention)(now=now)
    assert multi_counts == DryRunCounts(
        soft_deleted_conversations=4,
        history_conversations=8,
        terminal_turns=8,
        waiting_turns=1,
    )
    assert _reads_state(multi_policy_queries) == []
    assert len(multi_policy_queries.captured_queries) == 3


@pytest.mark.django_db(transaction=True)
def test_migration_0015_backfills_delivery_started_at() -> None:
    migration = importlib.import_module(
        "talktoharnesses.django.migrations.0015_query_efficiency_indexes"
    )
    persistence = DjangoPersistence()
    state = idle_state("owner-mig")
    async_to_sync(persistence.save_snapshot)(state)
    cmd = Command(
        id=uuid4(),
        conversation_id=state.conversation.id,
        kind=CommandKind.SUBMIT_TURN,
        idempotency_key="mig-k1",
        status=CommandStatus.DELIVERY_STARTED,
        delivery_started_at=NOW,
        payload=SubmitTurnPayload(prompt="hi"),
        created_at=NOW,
    )
    async_to_sync(persistence.accept_command)(cmd)
    # Simulate pre-migration state where the column was NULL while JSON had the timestamp.
    CommandRecord.objects.filter(command_id=cmd.id).update(delivery_started_at=None)
    assert (
        CommandRecord.objects.filter(command_id=cmd.id)
        .values_list("delivery_started_at", flat=True)
        .get()
        is None
    )

    migration._backfill_delivery_started_at(apps, None)

    backfilled = (
        CommandRecord.objects.filter(command_id=cmd.id)
        .values_list("delivery_started_at", flat=True)
        .get()
    )
    assert backfilled == NOW


@pytest.mark.django_db(transaction=True)
def test_turn_started_materializes_missing_turn_even_when_active_turn_is_set() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner-start")
    async_to_sync(persistence.save_snapshot)(state)
    turn_id = uuid4()
    active_turn = Turn(
        id=turn_id,
        conversation_id=state.conversation.id,
        status=TurnStatus.RUNNING,
        created_at=NOW,
        started_at=NOW,
    )
    state_with_active = state.model_copy(
        update={
            "active_turn": active_turn,
            "conversation": state.conversation.model_copy(
                update={"active_turn_id": turn_id, "status": ConversationStatus.RUNNING}
            ),
        }
    )
    _commit(
        persistence,
        state_with_active,
        [
            TurnStartedPayload(turn_id=turn_id, command_id=None),
            AssistantMessageStartedPayload(turn_id=turn_id, message_id=uuid4()),
        ],
    )
    row = TurnRecord.objects.filter(turn_id=turn_id).first()
    assert row is not None
    assert row.status == TurnStatus.RUNNING.value


@pytest.mark.django_db(transaction=True)
def test_command_lease_extension_uses_db_clock() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner-lease")
    async_to_sync(persistence.save_snapshot)(state)
    stale_past = datetime(2020, 1, 1, tzinfo=UTC)
    cmd = Command(
        id=uuid4(),
        conversation_id=state.conversation.id,
        kind=CommandKind.SUBMIT_TURN,
        idempotency_key="lease-db-clock",
        status=CommandStatus.ACCEPTED,
        payload=SubmitTurnPayload(prompt="go"),
        created_at=stale_past,
    )
    async_to_sync(persistence.accept_command)(cmd)
    claimed = async_to_sync(persistence.claim_commands)("w-clock", 5, lease_duration=30.0)
    assert len(claimed) == 1
    before = datetime.now(UTC)
    updated = async_to_sync(persistence.update_command)(
        claimed[0].command.model_copy(
            update={
                "status": CommandStatus.DELIVERY_STARTED,
                "delivery_started_at": stale_past,
                "lease_expires_at": stale_past,
            }
        ),
        lease=WorkerFence(worker_id="w-clock", fence=claimed[0].fence),
        lease_duration=60.0,
    )
    assert updated.lease_expires_at is not None
    assert updated.lease_expires_at >= before + timedelta(seconds=55)


@pytest.mark.django_db(transaction=True)
def test_recovery_batch_ignores_historical_cancelled_answers_not_in_events() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner-rec")
    cid = state.conversation.id
    hist_iid = uuid4()
    hist_interaction = PendingInteraction(
        id=hist_iid,
        conversation_id=cid,
        turn_id=uuid4(),
        kind=InteractionKind.APPROVAL,
        status=InteractionStatus.CANCELLED,
        request=ApprovalRequestPayload(
            summary="old",
            available_decisions=(ApprovalDecision.ALLOW_ONCE, ApprovalDecision.DENY),
        ),
        created_at=NOW,
    )
    hist_answer = InteractionAnswer(
        interaction_id=hist_iid,
        decision=ApprovalDecision.CANCEL,
        submitted_at=NOW,
    )
    state = state.model_copy(
        update={
            "interactions": {hist_iid: hist_interaction},
            "answers": {hist_iid: hist_answer},
        }
    )
    async_to_sync(persistence.save_snapshot)(state)
    ConversationAggregate.objects.filter(conversation_id=cid).update(
        runtime_worker_id="w-rec",
        runtime_fence=1,
        runtime_lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    with CaptureQueriesContext(connection) as queries:
        async_to_sync(persistence.commit_recovery_batch)(
            cid,
            state.conversation.version,
            state,
            (),
            (),
            interrupted_turn_id=None,
            attempt_id=None,
            command_id=None,
            turn_id=None,
            trigger=RecoveryTrigger.TAKEOVER,
            observed_delivery_phase=ObservedDeliveryPhase.NONE,
            action=RecoveryAction.NO_ACTION,
            result=RecoveryResultCode.NO_ACTION,
            reason_code=RecoveryReasonCode.NO_ACTION,
            completed_at=NOW,
            lease=WorkerFence(worker_id="w-rec", fence=1),
        )

    assert not any('"talktoharnesses_interaction_answer"' in sql for sql in _statements(queries))
