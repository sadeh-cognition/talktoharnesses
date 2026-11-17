"""A streamed turn in Antigravity's ACP session updates, for the streaming contract.

The agent streams what the model thinks as ``agent_thought_chunk`` updates and
what it answers as ``agent_message_chunk`` updates; the prompt's result ends
the turn. ACP sends no complete message afterwards.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from tth_types.events import HarnessEvent

from tth_antigravity.acp.normalizer import AcpSessionNormalizer

SESSION = "sess-1"
# What the streaming contract does not hold for this harness, and why.
EXEMPTIONS: dict[str, str] = {}


def _chunk(kind: str, text: str, **fields: object) -> dict[str, Any]:
    update = {"sessionUpdate": kind, "content": {"type": "text", "text": text}, **fields}
    return {"sessionId": SESSION, "update": update}


def normalize(
    *, reasoning: Sequence[str], text: Sequence[str], redaction: Sequence[str] = ()
) -> list[HarnessEvent]:
    """The events of a turn whose model thinks, then answers, in these pieces."""
    normalizer = AcpSessionNormalizer()
    normalizer.set_redaction_patterns(redaction)
    normalizer.set_session(SESSION)
    normalizer.begin_turn(uuid4())
    updates = [
        *(_chunk("agent_thought_chunk", piece) for piece in reasoning),
        *(_chunk("agent_message_chunk", piece, messageId="msg_1") for piece in text),
    ]
    events = [event for update in updates for event in normalizer.on_session_update(update)]
    return events + normalizer.on_prompt_terminal("end_turn")
