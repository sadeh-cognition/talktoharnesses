"""Title transitions: the harness's own title, and one a person gives."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from talktoharnesses.domain.enums import ErrorCode
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import (
    ConversationRenamedPayload,
    ConversationTitleUpdatedPayload,
    event_payload_adapter,
)
from talktoharnesses.domain.transitions import (
    apply_native_title,
    new_conversation_state,
    rename_conversation,
    soft_delete_conversation,
)


def test_apply_native_title() -> None:
    now = datetime.now(UTC)
    state = new_conversation_state(owner_id="o", now=now)
    result = apply_native_title(state, title_native="Hello", now=now)
    assert result.state.conversation.title_native == "Hello"
    assert len(result.events) == 1
    assert isinstance(result.events[0].payload, ConversationTitleUpdatedPayload)
    assert result.events[0].payload.title_native == "Hello"


def test_apply_native_title_rejects_none_and_payload_is_strict() -> None:
    now = datetime.now(UTC)
    state = new_conversation_state(owner_id="o", now=now)
    existing = apply_native_title(state, title_native="Native", now=now).state

    none_title: Any = None
    with pytest.raises(ValidationError):
        apply_native_title(existing, title_native=none_title, now=now)

    with pytest.raises(ValidationError):
        event_payload_adapter.validate_python({"type": "conversation_title_updated"})
    with pytest.raises(ValidationError):
        event_payload_adapter.validate_python(
            {"type": "conversation_title_updated", "title_native": None}
        )
    with pytest.raises(ValidationError):
        event_payload_adapter.validate_python(
            {
                "type": "conversation_title_updated",
                "title_native": "Native",
                "title_manual": "Mine",
            }
        )


def test_a_given_title_stays_through_native_ones_until_it_is_taken_away() -> None:
    now = datetime.now(UTC)
    state = new_conversation_state(owner_id="o", now=now)
    named = rename_conversation(state, title="  Mine  ", now=now + timedelta(hours=1))
    assert named.state.conversation.title_manual == "Mine"
    assert named.state.conversation.display_title == "Mine"
    # A new name is no activity, so lists keep the conversation where it was.
    assert named.state.conversation.updated_at == state.conversation.updated_at
    named_payload = named.events[0].payload
    assert isinstance(named_payload, ConversationRenamedPayload)
    assert named_payload.title_manual == "Mine"

    later = apply_native_title(named.state, title_native="Native", now=now)
    assert later.state.conversation.display_title == "Mine"
    assert later.state.conversation.title_manual == "Mine"
    assert later.state.conversation.title_native == "Native"
    native_payload = later.events[0].payload
    assert isinstance(native_payload, ConversationTitleUpdatedPayload)
    assert native_payload.title_native == "Native"

    cleared = rename_conversation(later.state, title=None, now=now)
    assert cleared.state.conversation.title_manual is None
    assert cleared.state.conversation.display_title == "Native"
    cleared_payload = cleared.events[0].payload
    assert isinstance(cleared_payload, ConversationRenamedPayload)
    assert cleared_payload.title_manual is None


@pytest.mark.parametrize("bad_title", ["", "   ", "\t\n"])
def test_rename_conversation_rejects_empty_or_whitespace_title(bad_title: str) -> None:
    now = datetime.now(UTC)
    state = new_conversation_state(owner_id="o", now=now)
    with pytest.raises(DomainError) as exc_info:
        rename_conversation(state, title=bad_title, now=now)
    assert exc_info.value.code is ErrorCode.INVALID_STATE


def test_rename_conversation_rejects_deleted_conversation() -> None:
    now = datetime.now(UTC)
    state = new_conversation_state(owner_id="o", now=now)
    deleted = soft_delete_conversation(state, now=now).state
    with pytest.raises(DomainError) as exc_info:
        rename_conversation(deleted, title="Mine", now=now)
    assert exc_info.value.code is ErrorCode.NOT_FOUND
