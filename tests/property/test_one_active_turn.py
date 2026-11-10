"""Hypothesis: at most one active turn after legal operations."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from hypothesis import given, settings
from hypothesis import strategies as st

from talktoharnesses.domain import (
    DomainError,
    HarnessCapabilities,
    HarnessKind,
    complete_turn,
    interrupt_turn,
    new_conversation_state,
    start_turn,
    submit_turn,
)
from talktoharnesses.domain.enums import TurnStatus


@settings(max_examples=40)
@given(
    st.lists(
        st.sampled_from(["submit", "start", "complete", "interrupt"]),
        min_size=1,
        max_size=25,
    )
)
def test_one_active_turn_invariant(ops: list[str]) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    state = new_conversation_state(
        owner_id="o",
        now=now,
        capabilities=HarnessCapabilities(kind=HarnessKind.GROK, version="1"),
    )
    finished: set[UUID] = set()
    n = 0
    for op in ops:
        ending = state.active_turn
        try:
            if op == "submit":
                r = submit_turn(state, prompt=f"p{n}", idempotency_key=f"k{n}", now=now)
                n += 1
                state = r.state
            elif op == "start":
                r = start_turn(state, now=now)
                state = r.state
            elif op == "complete":
                r = complete_turn(state, now=now)
                state = r.state
            elif op == "interrupt":
                r = interrupt_turn(state, now=now)
                state = r.state
        except DomainError:
            # An illegal operation is refused; the previous state stands.
            continue
        if op in {"complete", "interrupt"}:
            assert ending is not None
            finished.add(ending.id)
        active, queued = state.active_turn, state.queued_turn
        if active is not None:
            # The single active slot only ever holds a live turn, never one that ended.
            assert active.status in {TurnStatus.RUNNING, TurnStatus.WAITING}
            assert active.id not in finished
        if queued is not None:
            assert queued.status is TurnStatus.QUEUED
            assert active is None or active.id != queued.id
