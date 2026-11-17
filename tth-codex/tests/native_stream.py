"""A streamed turn in Codex's notifications, for the streaming contract.

The notifications are worded as the adapter hands them to its normalizer:
``item/agentMessage/delta`` as ``agentMessageDelta``, the reasoning text and
summary deltas as ``reasoningDelta``, ``turn/completed`` as ``turnCompleted``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from tth_types.events import HarnessEvent

from tth_codex.harness.normalizer import CodexNormalizer

THREAD = "thread-1"
# What the streaming contract does not hold for this harness, and why.
EXEMPTIONS: dict[str, str] = {}


def _note(method: str, **fields: object) -> dict[str, Any]:
    return {"method": method, "thread_id": THREAD, "turn_id": "turn-1", **fields}


def normalize(
    *, reasoning: Sequence[str], text: Sequence[str], redaction: Sequence[str] = ()
) -> list[HarnessEvent]:
    """The events of a turn whose model thinks, then answers, in these pieces."""
    normalizer = CodexNormalizer()
    normalizer.set_redaction_patterns(redaction)
    normalizer.set_session(THREAD)
    normalizer.begin_turn(uuid4())
    notes = [
        *(_note("reasoningDelta", item_id="rs_1", delta=piece) for piece in reasoning),
        *(_note("agentMessageDelta", item_id="msg_1", delta=piece) for piece in text),
        _note("turnCompleted", status="completed"),
    ]
    return [event for note in notes for event in normalizer.on_notification(note)]
