"""Writes batched across rows give the per-row results in a bounded number of queries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.test.utils import CaptureQueriesContext
from tests.phase8_fixtures import NOW, idle_state

from talktoharnesses.django.models import CommandRecord, ConversationAggregate, TurnRecord
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain import submit_turn
from talktoharnesses.domain.enums import CommandStatus, TurnStatus


def _saved(persistence: DjangoPersistence, owner: str) -> UUID:
    state = idle_state(owner)
    async_to_sync(persistence.save_snapshot)(state)
    return state.conversation.id


def _lease(ids: list[UUID], worker: str, fence: int, expires_at: datetime) -> None:
    ConversationAggregate.objects.filter(conversation_id__in=ids).update(
        runtime_worker_id=worker, runtime_fence=fence, runtime_lease_expires_at=expires_at
    )


@pytest.mark.django_db(transaction=True)
def test_lease_renewal_reports_lost_and_renews_the_rest_in_fixed_statements() -> None:
    persistence = DjangoPersistence()
    now = datetime.now(UTC)
    live = [_saved(persistence, "o") for _ in range(3)]
    expired = [_saved(persistence, "o") for _ in range(2)]
    foreign = _saved(persistence, "o")
    _lease(live, "w", 4, now + timedelta(seconds=20))
    _lease(expired, "w", 7, now - timedelta(seconds=20))
    _lease([foreign], "other", 1, now + timedelta(seconds=20))

    with CaptureQueriesContext(connection) as queries:
        lost = async_to_sync(persistence.renew_owned_conversation_leases)("w", lease_duration=600)

    assert sorted((item.conversation_id, item.fence) for item in lost) == sorted(
        (cid, 7) for cid in expired
    )
    rows = {row.conversation_id: row for row in ConversationAggregate.objects.all()}
    renewed_beyond = now + timedelta(seconds=300)
    for cid in live:
        expires_at = rows[cid].runtime_lease_expires_at
        assert rows[cid].runtime_worker_id == "w"
        assert expires_at is not None and expires_at > renewed_beyond
    for cid in expired:
        assert (rows[cid].runtime_worker_id, rows[cid].runtime_lease_expires_at) == (None, None)
    foreign_expires_at = rows[foreign].runtime_lease_expires_at
    assert rows[foreign].runtime_worker_id == "other"
    assert foreign_expires_at is not None and foreign_expires_at < renewed_beyond
    # The locked read (carrying db_now), one UPDATE for the lost leases and one
    # for the renewed; no separate clock query and no state blob.
    statements = [
        query["sql"]
        for query in queries.captured_queries
        if not query["sql"].lstrip().upper().startswith(("BEGIN", "COMMIT", "SAVEPOINT", "RELEASE"))
    ]
    assert len(statements) == 3
    assert all('"talktoharnesses_conversation"' in sql for sql in statements)
    assert not [sql for sql in statements if '."state"' in sql]

    # An idle worker owning no conversations reads once (no separate clock query, no UPDATE).
    with CaptureQueriesContext(connection) as idle_queries:
        assert (
            async_to_sync(persistence.renew_owned_conversation_leases)("idle-w", lease_duration=600)
            == ()
        )
    idle_statements = [
        query["sql"]
        for query in idle_queries.captured_queries
        if not query["sql"].lstrip().upper().startswith(("BEGIN", "COMMIT", "SAVEPOINT", "RELEASE"))
    ]
    assert len(idle_statements) == 1
    assert '"talktoharnesses_conversation"' in idle_statements[0]
    assert '."state"' not in idle_statements[0]


@pytest.mark.django_db(transaction=True)
def test_claiming_several_commands_of_one_conversation_shares_one_fence() -> None:
    persistence = DjangoPersistence()
    state = idle_state("o")
    async_to_sync(persistence.save_snapshot)(state)
    queued = submit_turn(state, prompt="hi", idempotency_key="k1", now=NOW)
    assert queued.command is not None
    commands = [
        queued.command,
        queued.command.model_copy(update={"id": uuid4(), "idempotency_key": "k2"}),
        queued.command.model_copy(update={"id": uuid4(), "idempotency_key": "k3"}),
    ]
    for command in commands:
        async_to_sync(persistence.accept_command)(command)

    claimed = async_to_sync(persistence.claim_commands)("w", 8, lease_duration=30.0)

    assert {item.command.id for item in claimed} == {command.id for command in commands}
    assert {item.fence for item in claimed} == {1}
    rows = CommandRecord.objects.filter(command_id__in=[command.id for command in commands])
    assert {(row.status, row.worker_id) for row in rows} == {(CommandStatus.CLAIMED.value, "w")}
    assert all(row.data["attempts"] == 1 for row in rows)
    aggregate = ConversationAggregate.objects.get(conversation_id=state.conversation.id)
    assert (aggregate.runtime_worker_id, aggregate.runtime_fence) == ("w", 1)


@pytest.mark.django_db(transaction=True)
def test_settling_many_commands_takes_one_read_and_one_write() -> None:
    persistence = DjangoPersistence()
    state = idle_state("o")
    async_to_sync(persistence.save_snapshot)(state)
    queued = submit_turn(state, prompt="hi", idempotency_key="k0", now=NOW)
    assert queued.command is not None
    commands = [
        queued.command.model_copy(update={"id": uuid4(), "idempotency_key": f"k{index}"})
        for index in range(6)
    ]
    for command in commands:
        async_to_sync(persistence.accept_command)(command)
    first, second, *unchanged = commands
    started = second.model_copy(
        update={"status": CommandStatus.DELIVERY_STARTED, "delivery_started_at": NOW}
    )
    async_to_sync(persistence.update_command)(started)
    settled = first.model_copy(update={"status": CommandStatus.SETTLED, "settled_at": NOW})
    # A stale copy of ``second`` from before its delivery started.
    stale = second.model_copy(update={"status": CommandStatus.CLAIMED, "worker_id": "w"})

    with CaptureQueriesContext(connection) as queries:
        async_to_sync(persistence.commit_turn_batch)(
            state.conversation.id,
            state.conversation.version,
            state,
            (),
            (settled, stale, *unchanged),
        )

    command_statements = [
        query["sql"]
        for query in queries.captured_queries
        if '"talktoharnesses_command"' in query["sql"]
    ]
    assert len(command_statements) == 2
    # An eventless command commit leaves bindings, history, and search untouched.
    projection_tables = (
        "talktoharnesses_binding",
        "talktoharnesses_message",
        "talktoharnesses_tool",
        "talktoharnesses_search_document",
    )
    assert not [
        query["sql"]
        for query in queries.captured_queries
        if any(table in query["sql"] for table in projection_tables)
    ]
    rows = {
        row.command_id: row
        for row in CommandRecord.objects.filter(command_id__in=[c.id for c in commands])
    }
    assert rows[first.id].status == CommandStatus.SETTLED.value
    # The merge keeps the stored delivery progress over the stale copy.
    assert rows[second.id].status == CommandStatus.DELIVERY_STARTED.value
    assert rows[second.id].data["delivery_started_at"] is not None
    assert rows[second.id].worker_id == "w"
    assert {rows[c.id].status for c in unchanged} == {CommandStatus.ACCEPTED.value}


@pytest.mark.django_db(transaction=True)
def test_soft_delete_purge_applies_each_owners_retention() -> None:
    persistence = DjangoPersistence()
    now = datetime.now(UTC)
    for owner, months in (("one-a", 1), ("one-b", 1), ("year", 12)):
        async_to_sync(persistence.replace_retention_policy)(owner, months, now=now)
    deleted_ago = {
        "one-a": 40,  # past its one month: purged
        "one-b": 40,  # shares one-a's cutoff: purged
        "year": 40,  # within twelve months: kept
        "default-old": 400,  # past the default six months: purged
        "default-new": 30,  # within them: kept
    }
    ids = {owner: _saved(persistence, owner) for owner in (*deleted_ago, "live")}
    for owner, days in deleted_ago.items():
        ConversationAggregate.objects.filter(conversation_id=ids[owner]).update(
            deleted_at=now - timedelta(days=days)
        )

    assert async_to_sync(persistence.purge_soft_deleted)(now) == 3

    remaining = set(ConversationAggregate.objects.values_list("owner_id", flat=True))
    assert remaining == {"year", "default-new", "live"}


@pytest.mark.django_db(transaction=True)
def test_retention_preview_counts_expired_turns_per_conversation() -> None:
    persistence = DjangoPersistence()
    now = datetime.now(UTC)
    async_to_sync(persistence.replace_retention_policy)("p", 1, now=now)
    async_to_sync(persistence.replace_retention_policy)("q", 1, now=now)
    first, second, recent = (_saved(persistence, "p") for _ in range(3))
    other_owner = _saved(persistence, "q")
    old, new = now - timedelta(days=60), now - timedelta(days=1)
    for order, (cid, status, completed_at) in enumerate(
        (
            (first, TurnStatus.COMPLETED, old),
            (first, TurnStatus.INTERRUPTED, old),
            (first, TurnStatus.COMPLETED, new),
            (first, TurnStatus.RUNNING, None),
            (second, TurnStatus.FAILED, old),
            (recent, TurnStatus.COMPLETED, new),
            (other_owner, TurnStatus.COMPLETED, old),
        ),
        start=1,
    ):
        TurnRecord.objects.create(
            turn_id=uuid4(),
            conversation_id=cid,
            status=status.value,
            created_at=old,
            started_at=old,
            completed_at=completed_at,
            order_index=order,
        )
    purgeable, kept_deleted = (_saved(persistence, "p") for _ in range(2))
    ConversationAggregate.objects.filter(conversation_id=purgeable).update(deleted_at=old)
    ConversationAggregate.objects.filter(conversation_id=kept_deleted).update(deleted_at=new)

    with CaptureQueriesContext(connection) as queries:
        preview = async_to_sync(persistence.preview_retention)("p", now=now)

    assert (preview.history_conversations, preview.terminal_turns) == (2, 3)
    assert preview.soft_deleted_conversations == 1
    # Policy, soft-deleted count, and SQL aggregation of candidate conversations
    # and expired turns: three queries, never reading the aggregate state blob.
    assert len(queries.captured_queries) == 3
    assert not [q["sql"] for q in queries.captured_queries if '."state"' in q["sql"]]
    assert any("EXISTS" in q["sql"].upper() for q in queries.captured_queries)


@pytest.mark.django_db(transaction=True)
def test_prune_candidates_are_the_conversations_holding_expired_turns() -> None:
    from talktoharnesses.application.retention import DEFAULT_RETENTION_MONTHS, months_before

    persistence = DjangoPersistence()
    now = datetime.now(UTC)
    async_to_sync(persistence.replace_retention_policy)("short", 1, now=now)
    async_to_sync(persistence.replace_retention_policy)("medium", 3, now=now)
    # Explicit default shares the cutoff with owners that have no policy row.
    async_to_sync(persistence.replace_retention_policy)(
        "explicit-default", DEFAULT_RETENTION_MONTHS, now=now
    )
    # "default" has no policy row: six months.
    two_months, a_day, a_year = (now - timedelta(days=d) for d in (60, 1, 400))
    expired_ended, recent_ended, waiting, running, exempt, deleted = (
        _saved(persistence, "short") for _ in range(6)
    )
    medium_expired = _saved(persistence, "medium")
    explicit_default_expired = _saved(persistence, "explicit-default")
    default_within, default_expired = (_saved(persistence, "default") for _ in range(2))
    for order, (cid, status, began, completed_at) in enumerate(
        (
            (expired_ended, TurnStatus.INTERRUPTED, two_months, two_months),
            (recent_ended, TurnStatus.COMPLETED, a_day, a_day),
            # A waiting turn that never started counts from its creation.
            (waiting, TurnStatus.WAITING, None, None),
            (running, TurnStatus.RUNNING, two_months, None),
            (exempt, TurnStatus.COMPLETED, two_months, two_months),
            (deleted, TurnStatus.COMPLETED, two_months, two_months),
            (medium_expired, TurnStatus.COMPLETED, a_year, a_year),
            (explicit_default_expired, TurnStatus.COMPLETED, a_year, a_year),
            (default_within, TurnStatus.COMPLETED, two_months, two_months),
            (default_expired, TurnStatus.FAILED, a_year, a_year),
        ),
        start=1,
    ):
        TurnRecord.objects.create(
            turn_id=uuid4(),
            conversation_id=cid,
            status=status.value,
            created_at=two_months if began is None else began,
            started_at=began,
            completed_at=completed_at,
            order_index=order,
        )
    ConversationAggregate.objects.filter(conversation_id=exempt).update(retention_exempt=True)
    ConversationAggregate.objects.filter(conversation_id=deleted).update(deleted_at=now)

    with CaptureQueriesContext(connection) as queries:
        candidates = async_to_sync(persistence.list_prune_candidates)(now)

    short = months_before(now, 1)
    medium = months_before(now, 3)
    default = months_before(now, DEFAULT_RETENTION_MONTHS)
    assert candidates == sorted(
        [
            (expired_ended, short),
            (waiting, short),
            (medium_expired, medium),
            (explicit_default_expired, default),
            (default_expired, default),
        ]
    )
    # Constant two queries regardless of policy count: distinct custom lengths,
    # then one single-snapshot candidate query without reading state blobs.
    assert len(queries.captured_queries) == 2
    assert not [q for q in queries.captured_queries if '."state"' in q["sql"]]


@pytest.mark.django_db(transaction=True)
def test_prune_candidates_skips_policy_subqueries_when_only_default_is_in_use() -> None:
    from talktoharnesses.application.retention import DEFAULT_RETENTION_MONTHS, months_before

    persistence = DjangoPersistence()
    now = datetime.now(UTC)
    async_to_sync(persistence.replace_retention_policy)(
        "explicit-default", DEFAULT_RETENTION_MONTHS, now=now
    )
    old = now - timedelta(days=400)
    explicit_cid = _saved(persistence, "explicit-default")
    implicit_cid = _saved(persistence, "implicit-default")
    for order, cid in enumerate((explicit_cid, implicit_cid), start=1):
        TurnRecord.objects.create(
            turn_id=uuid4(),
            conversation_id=cid,
            status=TurnStatus.COMPLETED.value,
            created_at=old,
            started_at=old,
            completed_at=old,
            order_index=order,
        )

    with CaptureQueriesContext(connection) as queries:
        candidates = async_to_sync(persistence.list_prune_candidates)(now)

    default_cutoff = months_before(now, DEFAULT_RETENTION_MONTHS)
    assert candidates == sorted([(explicit_cid, default_cutoff), (implicit_cid, default_cutoff)])
    assert len(queries.captured_queries) == 2
    # The candidate scan does not touch retention_policy when no custom length exists.
    assert "talktoharnesses_retention_policy" not in queries.captured_queries[1]["sql"]
