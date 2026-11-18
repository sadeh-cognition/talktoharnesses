"""Turn summaries and conversation usage read across conversations (Django)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from talktoharnesses.django.models import (
    ConversationAggregate,
    MessageRecord,
    ToolRecord,
    TurnRecord,
    UsageRecordRow,
)
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain import (
    DomainError,
    HarnessConfiguration,
    HarnessKind,
    TokenTotals,
    TurnStatus,
    TurnSummaryQuery,
    new_conversation_state,
)
from talktoharnesses.domain.enums import MessageRole, ToolOutcome
from talktoharnesses.domain.models import ConversationHarnessBinding
from talktoharnesses.domain.transitions import ConversationState

_T0 = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)


def _state(
    owner: str = "owner",
    *,
    kind: HarnessKind = HarnessKind.GROK,
    model: str | None = "grok-4",
) -> ConversationState:
    conversation_id = uuid4()
    binding = ConversationHarnessBinding(
        conversation_id=conversation_id,
        kind=kind,
        configuration=HarnessConfiguration(kind=kind, working_directory="/tmp", model=model),
        created_at=_T0,
    )
    return new_conversation_state(
        owner_id=owner, now=_T0, binding=binding, conversation_id=conversation_id
    )


_order = iter(range(1, 1_000_000))


def _turn(
    conversation_id: UUID,
    *,
    at: datetime,
    status: TurnStatus = TurnStatus.COMPLETED,
    prompt: str | None = None,
    tools: int = 0,
    turn_id: UUID | None = None,
    **usage: Any,
) -> UUID:
    """Write one turn row with its prompt, tool rows and (given fields) usage row."""
    turn_id = turn_id or uuid4()
    message_id = uuid4() if prompt is not None else None
    TurnRecord.objects.create(
        turn_id=turn_id,
        conversation_id=conversation_id,
        status=status.value,
        user_message_id=message_id,
        created_at=at,
        order_index=next(_order),
    )
    if message_id is not None:
        MessageRecord.objects.create(
            message_id=message_id,
            conversation_id=conversation_id,
            turn_id=turn_id,
            role=MessageRole.USER.value,
            text=prompt or "",
            created_at=at,
        )
    for index in range(tools):
        ToolRecord.objects.create(
            tool_id=uuid4(),
            conversation_id=conversation_id,
            turn_id=turn_id,
            tool_name="shell",
            outcome=ToolOutcome.SUCCESS.value,
            order_index=index + 1,
        )
    if usage:
        UsageRecordRow.objects.create(turn_id=turn_id, conversation_id=conversation_id, **usage)
    return turn_id


def _saved(persistence: DjangoPersistence, state: ConversationState) -> UUID:
    persistence._save_snapshot(state)
    return state.conversation.id


def _query(persistence: DjangoPersistence, owner: str = "owner", **fields: Any) -> Any:
    return persistence._query_turn_summaries(owner, TurnSummaryQuery(**fields))


@pytest.mark.django_db(transaction=True)
def test_turns_page_newest_first_across_conversations_with_keyset() -> None:
    persistence = DjangoPersistence()
    a = _saved(persistence, _state())
    b = _saved(persistence, _state())
    tie = _T0 + timedelta(minutes=5)
    low, high = sorted([uuid4(), uuid4()])
    expected = [
        _turn(a, at=_T0 + timedelta(minutes=9)),
        _turn(b, at=_T0 + timedelta(minutes=7)),
        _turn(b, at=tie, turn_id=high),
        _turn(a, at=tie, turn_id=low),
        _turn(a, at=_T0 + timedelta(minutes=1)),
    ]
    ids = (a, b)

    first = _query(persistence, conversation_ids=ids, limit=3)
    assert [item.id for item in first.items] == expected[:3]
    assert first.has_more is True
    last = first.items[-1]
    rest = _query(
        persistence, conversation_ids=ids, before=last.created_at, before_id=last.id, limit=3
    )
    assert [item.id for item in rest.items] == expected[3:]
    assert rest.has_more is False

    # ``before`` alone keeps only turns created strictly earlier: both ties go.
    earlier = _query(persistence, conversation_ids=ids, before=tie)
    assert [item.id for item in earlier.items] == expected[4:]
    since = _query(persistence, conversation_ids=ids, since=tie)
    assert [item.id for item in since.items] == expected[:4]
    exact = _query(persistence, conversation_ids=ids, limit=5)
    assert len(exact.items) == 5 and exact.has_more is False


@pytest.mark.django_db(transaction=True)
def test_turns_filter_by_status_harness_model_and_prompt_text() -> None:
    persistence = DjangoPersistence()
    grok = _saved(persistence, _state(model="grok-4"))
    claude = _saved(persistence, _state(kind=HarnessKind.CLAUDE, model="opus"))
    done = _turn(grok, at=_T0, prompt="Fix the Widget parser")
    failed = _turn(grok, at=_T0 + timedelta(seconds=1), status=TurnStatus.FAILED)
    other = _turn(claude, at=_T0 + timedelta(seconds=2), prompt="widget? no: 100%_done")
    ids = (grok, claude)

    def found(**fields: Any) -> list[UUID]:
        return [item.id for item in _query(persistence, conversation_ids=ids, **fields).items]

    assert found(statuses=(TurnStatus.FAILED,)) == [failed]
    assert found(statuses=(TurnStatus.COMPLETED, TurnStatus.FAILED)) == [other, failed, done]
    assert found(harness_kinds=(HarnessKind.CLAUDE,)) == [other]
    assert found(models=("grok-4",)) == [failed, done]
    assert found(models=("grok",)) == []
    assert found(text="WIDGET") == [other, done]
    # LIKE wildcards in the text are matched literally.
    assert found(text="100%_d") == [other]
    assert found(text="%") == [other]
    assert found(statuses=()) == []
    assert found(harness_kinds=(HarnessKind.GROK,), text="widget") == [done]
    # With ``text_before`` only the part before the marker is searched.
    assert found(text="no:", text_before="?") == []
    assert found(text="widget", text_before="?") == [other, done]
    assert found(text="parser", text_before="<missing>") == [done]


@pytest.mark.django_db(transaction=True)
def test_turn_summary_carries_prompt_tools_usage_and_binding() -> None:
    persistence = DjangoPersistence()
    cid = _saved(persistence, _state(model="grok-4"))
    long_prompt = "x" * 600
    with_usage = _turn(
        cid,
        at=_T0 + timedelta(seconds=1),
        prompt=long_prompt,
        tools=3,
        input_tokens=10,
        output_tokens=5,
        total_tokens=15,
        cost="0.0125",
        currency="USD",
    )
    bare = _turn(cid, at=_T0)

    items = {item.id: item for item in _query(persistence, conversation_ids=(cid,)).items}
    summary = items[with_usage]
    assert summary.prompt == "x" * 500
    assert summary.tool_calls == 3
    assert summary.usage is not None
    assert (summary.usage.input_tokens, summary.usage.cached_input_tokens) == (10, None)
    assert (summary.usage.cost, summary.usage.currency) == (Decimal("0.0125"), "USD")
    assert (
        summary.conversation_title == ConversationAggregate.objects.get(conversation_id=cid).title
    )
    assert (summary.harness_kind, summary.model) == (HarnessKind.GROK, "grok-4")
    assert summary.conversation_id == cid
    assert (items[bare].prompt, items[bare].tool_calls, items[bare].usage) == ("", 0, None)


@pytest.mark.django_db(transaction=True)
def test_turns_leave_out_other_owners_and_deleted_conversations() -> None:
    persistence = DjangoPersistence()
    mine = _saved(persistence, _state("owner"))
    theirs = _saved(persistence, _state("other"))
    deleted = _saved(persistence, _state("owner"))
    kept = _turn(mine, at=_T0)
    _turn(theirs, at=_T0)
    _turn(deleted, at=_T0)
    ConversationAggregate.objects.filter(conversation_id=deleted).update(deleted_at=_T0)

    page = _query(persistence, conversation_ids=(mine, theirs, deleted, uuid4()))
    assert [item.id for item in page.items] == [kept]


@pytest.mark.django_db(transaction=True)
def test_turns_page_uses_a_constant_number_of_queries() -> None:
    persistence = DjangoPersistence()
    ids = tuple(_saved(persistence, _state()) for _ in range(3))
    for index in range(12):
        _turn(
            ids[index % 3],
            at=_T0 + timedelta(seconds=index),
            prompt=f"p{index}",
            tools=index % 2,
            input_tokens=index,
        )
    with CaptureQueriesContext(connection) as queries:
        page = _query(persistence, conversation_ids=ids, limit=10)
    assert len(page.items) == 10
    assert len(queries.captured_queries) == 3


def test_turn_query_bounds() -> None:
    with pytest.raises(ValueError, match="before_id requires before"):
        TurnSummaryQuery(conversation_ids=(uuid4(),), before_id=uuid4())
    with pytest.raises(ValueError):
        TurnSummaryQuery(conversation_ids=())


@pytest.mark.django_db(transaction=True)
def test_turns_page_limit_is_clamped() -> None:
    persistence = DjangoPersistence()
    with pytest.raises(DomainError):
        _query(persistence, conversation_ids=(uuid4(),), limit=201)


@pytest.mark.django_db(transaction=True)
def test_conversation_usage_sums_tokens_and_costs_per_currency() -> None:
    persistence = DjangoPersistence()
    cid = _saved(persistence, _state())
    empty = _saved(persistence, _state())
    theirs = _saved(persistence, _state("other"))
    deleted = _saved(persistence, _state())
    _turn(theirs, at=_T0, input_tokens=1)
    ConversationAggregate.objects.filter(conversation_id=deleted).update(deleted_at=_T0)

    _turn(
        cid,
        at=_T0 + timedelta(minutes=1),
        input_tokens=100,
        output_tokens=10,
        cost="0.10",
        currency="USD",
    )
    _turn(cid, at=_T0 + timedelta(minutes=2), input_tokens=50, cost="0.25", currency="USD")
    _turn(cid, at=_T0 + timedelta(minutes=3), output_tokens=7, cost="1.5", currency="EUR")
    _turn(cid, at=_T0 + timedelta(minutes=4), input_tokens=30, cached_input_tokens=20)
    _turn(cid, at=_T0 + timedelta(minutes=5), input_tokens=5, cost="n/a", currency="USD")
    _turn(cid, at=_T0 + timedelta(minutes=6), cost="1E-7")
    _turn(cid, at=_T0)  # no usage row

    usage = persistence._conversation_usage("owner", [cid, empty, theirs, deleted, uuid4()])
    by_id = {item.conversation_id: item for item in usage}
    assert set(by_id) == {cid, empty}

    totals = by_id[cid]
    assert totals.turns == 7
    assert (totals.first_turn_at, totals.last_turn_at) == (_T0, _T0 + timedelta(minutes=6))
    assert totals.reported_turns == 6
    assert totals.tokens == TokenTotals(
        input_tokens=185, output_tokens=17, total_tokens=None, cached_input_tokens=20
    )
    assert [(cost.currency, cost.amount) for cost in totals.costs] == [
        (None, "0.0000001"),
        ("EUR", "1.5"),
        ("USD", "0.35"),
    ]
    # The row without a cost and the one whose cost does not parse.
    assert totals.uncosted_tokens == TokenTotals(input_tokens=35, cached_input_tokens=20)

    none = by_id[empty]
    assert (none.turns, none.reported_turns, none.first_turn_at, none.costs) == (0, 0, None, ())
    assert none.tokens == TokenTotals() and none.uncosted_tokens == TokenTotals()
    assert persistence._conversation_usage("owner", [uuid4()]) == ()
