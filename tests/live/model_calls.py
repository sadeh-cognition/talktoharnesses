"""Live-gate check verifying that a turn's model calls were captured and readable over HTTP."""

from __future__ import annotations

import asyncio
from uuid import UUID

from tests.live.report import Outcome
from tth_types.model_calls import TurnModelCallsStatus

from talktoharnesses.application.model_calls import NOT_CAPTURED_REASON
from talktoharnesses.client import AsyncTalkToHarnessesClient

__all__ = ["check_model_calls"]


async def check_model_calls(
    client: AsyncTalkToHarnessesClient,
    conversation_id: UUID,
    turn_id: UUID,
    *,
    token: str,
    timeout: float = 15.0,
    poll: float = 0.5,
) -> Outcome:
    """Verify the create turn's model calls were captured and readable over HTTP."""
    result = await client.get_turn_model_calls(conversation_id, turn_id)
    deadline = asyncio.get_running_loop().time() + timeout
    while (
        result.status is TurnModelCallsStatus.UNAVAILABLE
        and result.reason == NOT_CAPTURED_REASON
        and asyncio.get_running_loop().time() < deadline
    ):
        await asyncio.sleep(poll)
        result = await client.get_turn_model_calls(conversation_id, turn_id)

    assert result.status is TurnModelCallsStatus.RECORDED, (
        f"model calls status={result.status.value!r} reason={result.reason!r}"
    )
    assert result.capture is not None
    capture = result.capture
    assert len(capture.calls) >= 1, "recorded capture has no model calls"
    assert len(capture.sections) >= 1, "recorded capture has no prompt sections"

    first_sections = await client.get_model_call_sections(conversation_id, turn_id, 0)
    assert len(first_sections.sections) >= 1, "first model call returned no section texts"
    assert any(token in sec.text for sec in first_sections.sections), (
        f"create turn token {token!r} not found in first model call sections: "
        f"{[sec.title for sec in first_sections.sections]}"
    )

    detail = f"{len(capture.calls)} call(s), {len(capture.sections)} section(s)"
    if capture.unrecorded:
        detail += f", unrecorded={','.join(kind.value for kind in capture.unrecorded)}"
    return Outcome("verified", detail)
