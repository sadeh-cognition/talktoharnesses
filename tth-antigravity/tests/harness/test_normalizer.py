"""Antigravity normalizer smoke — the split's AcpSessionNormalizer."""

from __future__ import annotations

from uuid import uuid4

from tth_types.events import AssistantMessageCompletedPayload, TurnCompletedPayload

from tth_antigravity.harness.normalizer import AntigravityNormalizer


def test_message_chunk_and_terminal_without_final_required() -> None:
    normalizer = AntigravityNormalizer()
    normalizer.set_session("s1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)
    normalizer.on_session_update(
        {
            "sessionId": "s1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "hi"},
            },
        }
    )
    events = normalizer.on_prompt_terminal("end_turn")
    assert isinstance(events[0], AssistantMessageCompletedPayload)
    assert isinstance(events[-1], TurnCompletedPayload)
