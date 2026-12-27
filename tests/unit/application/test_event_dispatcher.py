"""Application event-dispatch boundary tests."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from talktoharnesses.application.event_dispatcher import EventOrigin, dispatch_harness_event
from talktoharnesses.domain.enums import ErrorCode, HarnessKind
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import (
    ConversationRenamedPayload,
    ConversationTitleUpdatedPayload,
    CostUpdatedPayload,
    HarnessEvent,
    ProviderWarningPayload,
    TurnCompletedPayload,
    UsageUpdatedPayload,
)
from talktoharnesses.domain.models import (
    ConversationHarnessBinding,
    HarnessConfiguration,
    SessionUsageTotals,
    SplitStreamCursor,
)
from talktoharnesses.domain.transitions import (
    new_conversation_state,
    rename_conversation,
    start_turn,
    submit_turn,
)


@pytest.mark.parametrize(
    "payload",
    [
        CostUpdatedPayload(turn_id=uuid4(), cost="0.032791776", currency="USD"),
        ProviderWarningPayload(message="Retrying provider request", code="provider_retry"),
        ProviderWarningPayload(message="Provider request failed", code="provider_error"),
    ],
)
def test_streaming_update_is_appended_without_settling_the_turn(payload: HarnessEvent) -> None:
    now = datetime(2026, 8, 21, tzinfo=UTC)
    state = new_conversation_state(owner_id="owner", now=now)
    result = dispatch_harness_event(state, payload, now=now)

    assert result.events[0].payload == payload
    assert result.terminal is False


def test_event_records_the_split_frame_it_came_from() -> None:
    now = datetime(2026, 8, 21, tzinfo=UTC)
    state = new_conversation_state(owner_id="owner", now=now)
    cursor = SplitStreamCursor(binding_id=uuid4(), session_id=uuid4(), frame_id=12)
    payload = ProviderWarningPayload(message="Retrying provider request", code="provider_retry")

    result = dispatch_harness_event(
        state, payload, now=now, origin=EventOrigin(split_stream=cursor)
    )

    # Committed with the event, so a reattach replays only later frames.
    assert result.state.split_stream == cursor
    assert dispatch_harness_event(state, payload, now=now).state.split_stream is None


def test_dispatch_folds_active_turn_usage_and_cost_into_binding_on_terminal() -> None:
    now = datetime(2026, 8, 21, tzinfo=UTC)
    cid = uuid4()
    binding = ConversationHarnessBinding(
        conversation_id=cid,
        kind=HarnessKind.CLAUDE,
        configuration=HarnessConfiguration(
            kind=HarnessKind.CLAUDE,
            working_directory="/tmp/ws",
            model="claude-sonnet",
            mode="default",
        ),
        native_session_id="sess-1",
        created_at=now,
    )
    state = new_conversation_state(owner_id="owner", now=now, binding=binding, conversation_id=cid)
    state = submit_turn(state, prompt="hello", idempotency_key="k1", now=now).state
    state = start_turn(state, now=now).state
    assert state.active_turn is not None
    turn_id = state.active_turn.id

    r_usage = dispatch_harness_event(
        state,
        UsageUpdatedPayload(
            turn_id=turn_id, input_tokens=500, output_tokens=20, cached_input_tokens=400
        ),
        now=now,
    )
    assert r_usage.terminal is False
    assert r_usage.state.active_turn_usage == SessionUsageTotals(
        input_tokens=500, output_tokens=20, cached_input_tokens=400
    )

    r_cost = dispatch_harness_event(
        r_usage.state,
        CostUpdatedPayload(turn_id=turn_id, cost="0.0125", currency="USD"),
        now=now,
    )
    assert r_cost.terminal is False

    r_done = dispatch_harness_event(
        r_cost.state,
        TurnCompletedPayload(turn_id=turn_id, terminal_reason="end_turn"),
        now=now,
    )
    assert r_done.terminal is True
    assert r_done.state.active_turn_usage is None
    assert r_done.state.binding is not None
    assert r_done.state.binding.session_usage == SessionUsageTotals(
        input_tokens=500,
        output_tokens=20,
        cached_input_tokens=400,
        cost="0.0125",
        currency="USD",
    )


def test_dispatch_applies_native_title_and_rejects_manual_rename_event() -> None:
    now = datetime(2026, 8, 21, tzinfo=UTC)
    state = rename_conversation(
        new_conversation_state(owner_id="owner", now=now),
        title="Manual",
        now=now,
    ).state

    native = dispatch_harness_event(
        state,
        ConversationTitleUpdatedPayload(title_native="Native"),
        now=now,
    )
    assert native.state.conversation.title_native == "Native"
    assert native.state.conversation.title_manual == "Manual"
    assert native.state.conversation.display_title == "Manual"

    with pytest.raises(DomainError) as exc_info:
        dispatch_harness_event(
            native.state,
            ConversationRenamedPayload(title_manual="Spoofed"),
            now=now,
        )
    assert exc_info.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT
