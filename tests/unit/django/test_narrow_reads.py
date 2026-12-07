"""Reads leave unused large columns in the database: the aggregate's state blob
where only shell or lease columns are used, and the tools' full output, which
nothing reads back."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.test.utils import CaptureQueriesContext
from tests.phase8_fixtures import NOW, commit_turn, idle_state
from tests.unit.django.test_materialize import _commit, _running_turn

from talktoharnesses.django.models import ConversationAggregate
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain.events import ReasoningStartedPayload

# Any reference to the state blob in a SELECT (including JSON key extracts).
_STATE_COLUMN = re.compile(r'"talktoharnesses_conversation"\."state"')


def _statements(queries: CaptureQueriesContext) -> list[str]:
    return [query["sql"] for query in queries.captured_queries]


def _reads_state(queries: CaptureQueriesContext) -> list[str]:
    return [
        sql
        for sql in _statements(queries)
        if sql.lstrip().upper().startswith("SELECT") and _STATE_COLUMN.search(sql)
    ]


@pytest.mark.django_db(transaction=True)
def test_a_commit_rewrites_the_state_blob_without_reading_it() -> None:
    from uuid import uuid4

    persistence = DjangoPersistence()
    state, turn_id = _running_turn(persistence)

    with CaptureQueriesContext(connection) as queries:
        _commit(
            persistence, state, [ReasoningStartedPayload(turn_id=turn_id, reasoning_id=uuid4())]
        )

    assert _reads_state(queries) == []
    assert not [sql for sql in _statements(queries) if "talktoharnesses_binding" in sql]


@pytest.mark.django_db(transaction=True)
def test_listing_and_search_read_shell_columns_and_the_snippet() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    async_to_sync(commit_turn)(
        persistence,
        state,
        prompt="find the needle please",
        key="k1",
        now=NOW,
        assistant_text="here is the needle",
    )

    with CaptureQueriesContext(connection) as queries:
        listed = async_to_sync(persistence.list_conversations)("owner")
        found = async_to_sync(persistence.search_conversations)("owner", "needle")

    assert [shell.id for shell in listed.items] == [state.conversation.id]
    assert listed.items[0].title == "find the needle please"
    assert [hit.conversation.id for hit in found.items] == [state.conversation.id]
    snippet = found.items[0].snippet
    assert snippet is not None and "needle" in snippet.text
    assert _reads_state(queries) == []
    assert not [
        sql
        for sql in _statements(queries)
        if '"talktoharnesses_search_document"."search_body"' in sql
    ]


@pytest.mark.django_db(transaction=True)
def test_tool_reads_leave_the_full_output_behind() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    async_to_sync(commit_turn)(persistence, state, prompt="ls", key="k1", now=NOW, tool=True)
    cid = state.conversation.id

    with CaptureQueriesContext(connection) as queries:
        snapshot = async_to_sync(persistence.get_conversation_snapshot)(cid, "owner")
        page = async_to_sync(persistence.page_tools)(cid, "owner")
        handoff = async_to_sync(persistence.read_retained_handoff)(cid, owner_id="owner")

    assert [tool.output_tail for tool in snapshot.detail.tools] == ["listing"]
    assert [tool.output_tail for tool in page.items] == ["listing"]
    assert [
        getattr(entry, "output_tail", None)
        for entry in handoff.entries
        if hasattr(entry, "tool_name")
    ] == ["listing"]
    assert not [sql for sql in _statements(queries) if "full_output" in sql]


@pytest.mark.django_db(transaction=True)
def test_lease_release_reads_lease_columns_only() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    cid = state.conversation.id
    ConversationAggregate.objects.filter(conversation_id=cid).update(
        runtime_worker_id="w",
        runtime_fence=3,
        runtime_lease_expires_at=NOW.replace(year=2100) + timedelta(seconds=1),
    )

    with CaptureQueriesContext(connection) as queries:
        async_to_sync(persistence.release_conversation_lease)(cid, "w", 3)

    row = ConversationAggregate.objects.get(conversation_id=cid)
    assert (row.runtime_worker_id, row.runtime_lease_expires_at, row.runtime_fence) == (
        None,
        None,
        3,
    )
    assert _reads_state(queries) == []


@pytest.mark.django_db(transaction=True)
def test_subsecond_lease_acquired_by_db_now_passes_fenced_commit() -> None:
    """``_db_now()`` and ``Now()`` must agree on sub-second precision so a short
    lease does not appear immediately expired on SQLite."""
    from uuid import uuid4

    from talktoharnesses.domain import submit_turn
    from talktoharnesses.domain.transitions import append_events

    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    queued = submit_turn(state, prompt="fast", idempotency_key="k-subsec", now=NOW)
    assert queued.command is not None
    async_to_sync(persistence.accept_command)(queued.command)

    claimed = async_to_sync(persistence.claim_commands)("w-subsec", 1, lease_duration=0.5)
    assert len(claimed) == 1
    fence = claimed[0].fence

    next_state, events = append_events(
        state, NOW, [ReasoningStartedPayload(turn_id=uuid4(), reasoning_id=uuid4())]
    )
    # Must succeed without STALE_OWNER even with a 0.5s lease on SQLite.
    async_to_sync(persistence.commit_event_batch)(
        state.conversation.id,
        state.conversation.version,
        next_state,
        events,
        worker_id="w-subsec",
        fence=fence,
    )


@pytest.mark.django_db(transaction=True)
def test_purging_soft_deleted_conversations_leaves_their_state_unread() -> None:
    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    state = async_to_sync(commit_turn)(
        persistence, state, prompt="old", key="k", now=NOW, tool=True
    )
    cid = state.conversation.id
    ConversationAggregate.objects.filter(conversation_id=cid).update(
        deleted_at=NOW - timedelta(days=400)
    )

    with CaptureQueriesContext(connection) as queries:
        assert async_to_sync(persistence.purge_soft_deleted)(NOW) == 1

    assert not ConversationAggregate.objects.filter(conversation_id=cid).exists()
    assert _reads_state(queries) == []
    # Nor the JSON of the turn and command rows the cascade reads.
    assert not [
        sql
        for sql in _statements(queries)
        if sql.lstrip().upper().startswith("SELECT")
        and re.search(r'"talktoharnesses_command"\."data"', sql)
    ]


@pytest.mark.django_db(transaction=True)
def test_pruning_expired_history_leaves_deleted_row_json_unread() -> None:
    from talktoharnesses.django.models import CommandRecord, TurnRecord

    persistence = DjangoPersistence()
    state = idle_state("owner")
    async_to_sync(persistence.save_snapshot)(state)
    state = async_to_sync(commit_turn)(
        persistence, state, prompt="old", key="k-old", now=NOW, tool=True
    )
    cid = state.conversation.id
    cutoff = NOW + timedelta(days=1)

    with CaptureQueriesContext(connection) as queries:
        pruned = async_to_sync(persistence.prune_expired_history)(cid, cutoff)

    assert pruned is not None
    assert pruned.pruned_turn_count == 1
    assert not TurnRecord.objects.filter(conversation_id=cid).exists()
    assert not CommandRecord.objects.filter(conversation_id=cid).exists()
    selects = [sql for sql in _statements(queries) if sql.lstrip().upper().startswith("SELECT")]
    assert not [sql for sql in selects if re.search(r'"talktoharnesses_command"\."data"', sql)]
    assert not [
        sql for sql in selects if re.search(r'"talktoharnesses_interaction"\."request"', sql)
    ]
    assert not [
        sql
        for sql in selects
        if 'FROM "talktoharnesses_turn"' in sql
        and re.search(r'"talktoharnesses_turn"\."terminal_reason"', sql)
    ]
