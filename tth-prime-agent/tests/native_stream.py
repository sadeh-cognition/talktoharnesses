"""A streamed turn in Prime Agent's RPC events, for the streaming contract.

Prime Agent wraps the model's stream in ``message_update`` events: a thinking
block and a text block each start, stream their deltas and end, and the
assistant message and the run end after them.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from tth_types.events import HarnessEvent

from tth_prime_agent.harness.normalizer import PrimeAgentNormalizer

# What the streaming contract does not hold for this harness, and why.
EXEMPTIONS: dict[str, str] = {}


def _update(kind: str, **fields: object) -> dict[str, Any]:
    return {"type": "message_update", "assistantMessageEvent": {"type": kind, **fields}}


def normalize(
    *, reasoning: Sequence[str], text: Sequence[str], redaction: Sequence[str] = ()
) -> list[HarnessEvent]:
    """The events of a turn whose model thinks, then answers, in these pieces."""
    normalizer = PrimeAgentNormalizer()
    normalizer.set_redaction_patterns(redaction)
    normalizer.begin_turn(uuid4())
    normalizer.prompt_accepted()
    frames = [
        {"type": "agent_start"},
        {"type": "turn_start"},
        _update("start"),
        _update("thinking_start"),
        *(_update("thinking_delta", delta=piece) for piece in reasoning),
        _update("thinking_end"),
        _update("text_start"),
        *(_update("text_delta", delta=piece) for piece in text),
        _update("text_end"),
        _update("done"),
        {"type": "message_end", "message": {"role": "assistant"}},
        {"type": "turn_end"},
        {"type": "agent_end"},
    ]
    return [event for frame in frames for event in normalizer.on_event(frame)]
