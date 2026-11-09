"""Projection helpers and keyset cursor paging edges."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db.models import Q

from talktoharnesses.django.projections import (
    apply_asc_datetime_cursor,
    apply_desc_datetime_cursor,
    apply_desc_int_cursor,
    interaction_from_row,
    page_desc_datetime_uuid,
)
from talktoharnesses.domain.enums import ErrorCode, InteractionKind, InteractionStatus
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.models import (
    ApprovalRequestPayload,
    CanonicalQuestion,
    StructuredQuestionPayload,
)


def test_projection_cursor_helpers() -> None:
    class _QS:
        def __init__(self) -> None:
            self.filters: list[object] = []

        def filter(self, *args: object, **kwargs: object) -> _QS:
            self.filters.append((args, kwargs))
            return self

    qs = _QS()
    assert apply_desc_datetime_cursor(qs, None, "created_at", "message_id") is qs
    assert apply_asc_datetime_cursor(qs, None, "created_at", "message_id") is qs
    assert apply_desc_int_cursor(qs, None, "order_index", "turn_id") is qs

    from talktoharnesses.application.cursors import encode_cursor

    assert qs.filters == []

    now = datetime(2026, 8, 9, tzinfo=UTC)
    item_id = uuid4()
    cursor = encode_cursor(sort=now.isoformat(), id=item_id)
    apply_desc_datetime_cursor(qs, cursor, "created_at", "message_id")
    apply_asc_datetime_cursor(qs, cursor, "created_at", "message_id")
    int_cursor = encode_cursor(sort="3", id=item_id)
    apply_desc_int_cursor(qs, int_cursor, "order_index", "turn_id")
    # Each page starts strictly after the cursor row, ties broken by id.
    assert qs.filters == [
        ((Q(created_at__lt=now) | (Q(created_at=now) & Q(message_id__lt=item_id)),), {}),
        ((Q(created_at__gt=now) | (Q(created_at=now) & Q(message_id__gt=item_id)),), {}),
        ((Q(order_index__lt=3) | (Q(order_index=3) & Q(turn_id__lt=item_id)),), {}),
    ]

    with pytest.raises(DomainError) as bad_dt:
        apply_desc_datetime_cursor(qs, encode_cursor(sort="not-a-date", id=uuid4()), "a", "b")
    assert bad_dt.value.code is ErrorCode.INVALID_CURSOR
    with pytest.raises(DomainError) as bad_int:
        apply_desc_int_cursor(qs, encode_cursor(sort="x", id=uuid4()), "a", "b")
    assert bad_int.value.code is ErrorCode.INVALID_CURSOR

    rows = [SimpleNamespace(created_at=now, message_id=uuid4(), value=i) for i in range(3)]

    def mapper(row: SimpleNamespace) -> int:
        return row.value

    page = page_desc_datetime_uuid(
        rows,
        limit=2,
        sort_attr="created_at",
        id_attr="message_id",
        mapper=mapper,
        cursor=None,
    )
    assert page.items == (0, 1)
    assert page.next_cursor is not None


def test_interaction_from_row_question_branch() -> None:
    row = SimpleNamespace(
        interaction_id=uuid4(),
        kind=InteractionKind.STRUCTURED_QUESTION.value,
        status=InteractionStatus.PENDING.value,
        turn_id=uuid4(),
        request=StructuredQuestionPayload(
            questions=(CanonicalQuestion(id="q1", question="q?"),),
        ).model_dump(mode="json"),
        draft=None,
        created_at=datetime.now(UTC),
    )
    projection = interaction_from_row(row)  # type: ignore[arg-type]
    assert projection.kind is InteractionKind.STRUCTURED_QUESTION

    approval_row = SimpleNamespace(
        interaction_id=uuid4(),
        kind=InteractionKind.APPROVAL.value,
        status=InteractionStatus.PENDING.value,
        turn_id=uuid4(),
        request=ApprovalRequestPayload(tool_name="bash").model_dump(mode="json"),
        draft={"x": 1},
        created_at=datetime.now(UTC),
    )
    approval = interaction_from_row(approval_row)  # type: ignore[arg-type]
    assert approval.kind is InteractionKind.APPROVAL
    assert approval.draft == {"x": 1}
