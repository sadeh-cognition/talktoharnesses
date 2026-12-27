"""Title transitions: the harness's own title, and one a person gives."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from talktoharnesses.domain.events import ConversationTitleUpdatedPayload
from talktoharnesses.domain.transitions import (
    apply_native_title,
    new_conversation_state,
    rename_conversation,
)


def test_apply_native_title() -> None:
    now = datetime.now(UTC)
    state = new_conversation_state(owner_id="o", now=now)
    result = apply_native_title(state, title_native="Hello", now=now)
    assert result.state.conversation.title_native == "Hello"
    assert len(result.events) == 1
    assert isinstance(result.events[0].payload, ConversationTitleUpdatedPayload)
    assert result.events[0].payload.title_native == "Hello"


def test_a_given_title_stays_through_native_ones_until_it_is_taken_away() -> None:
    now = datetime.now(UTC)
    state = new_conversation_state(owner_id="o", now=now)
    named = rename_conversation(state, title="Mine", now=now + timedelta(hours=1))
    assert named.state.conversation.display_title == "Mine"
    # A new name is no activity, so lists keep the conversation where it was.
    assert named.state.conversation.updated_at == state.conversation.updated_at
    later = apply_native_title(named.state, title_native="Native", now=now)
    assert later.state.conversation.display_title == "Mine"
    payload = later.events[0].payload
    assert isinstance(payload, ConversationTitleUpdatedPayload)
    assert (payload.title_manual, payload.title_native) == ("Mine", "Native")
    cleared = rename_conversation(later.state, title=None, now=now)
    assert cleared.state.conversation.display_title == "Native"
