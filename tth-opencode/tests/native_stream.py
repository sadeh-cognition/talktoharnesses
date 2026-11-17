"""A streamed turn in OpenCode's server events, for the streaming contract.

OpenCode announces each part of an assistant message with
``message.part.updated`` (its ``type`` is ``reasoning`` or ``text``, its text
still empty), streams the part's text as ``message.part.delta`` events that
name only the part's id, and sends the part again, complete, once it ends.
The shapes follow ``@opencode-ai/sdk``'s ``ReasoningPart``, ``TextPart`` and
``EventMessagePartDelta``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from tth_types.events import HarnessEvent

from tth_opencode.harness.normalizer import OpenCodeNormalizer

SESSION = "ses_1"
MESSAGE = "msg_1"
# What the streaming contract does not hold for this harness, and why.
EXEMPTIONS: dict[str, str] = {}


def part_updated(part_id: str, kind: str, text: str, *, ended: bool) -> dict[str, Any]:
    time = {"start": 1, "end": 2} if ended else {"start": 1}
    part = {
        "id": part_id,
        "sessionID": SESSION,
        "messageID": MESSAGE,
        "type": kind,
        "text": text,
        "time": time,
    }
    return {"type": "message.part.updated", "properties": {"part": part}}


def part_delta(part_id: str, delta: str) -> dict[str, Any]:
    properties = {
        "sessionID": SESSION,
        "messageID": MESSAGE,
        "partID": part_id,
        "field": "text",
        "delta": delta,
    }
    return {"type": "message.part.delta", "properties": properties}


def streamed_part(part_id: str, kind: str, pieces: Sequence[str]) -> list[dict[str, Any]]:
    """A part from its announcement through its deltas to its complete text."""
    return [
        part_updated(part_id, kind, "", ended=False),
        *(part_delta(part_id, piece) for piece in pieces),
        part_updated(part_id, kind, "".join(pieces), ended=True),
    ]


def idle() -> dict[str, Any]:
    return {"type": "session.status", "properties": {"sessionID": SESSION, "status": "idle"}}


def turn(redaction: Sequence[str] = ()) -> OpenCodeNormalizer:
    normalizer = OpenCodeNormalizer()
    normalizer.set_redaction_patterns(redaction)
    normalizer.set_session(SESSION)
    normalizer.begin_turn(uuid4())
    return normalizer


def feed(normalizer: OpenCodeNormalizer, *events: dict[str, Any]) -> list[HarnessEvent]:
    return [out for event in events for out in normalizer.on_server_event(event)]


def normalize(
    *, reasoning: Sequence[str], text: Sequence[str], redaction: Sequence[str] = ()
) -> list[HarnessEvent]:
    """The events of a turn whose model thinks, then answers, in these pieces."""
    return feed(
        turn(redaction),
        *streamed_part("prt_reasoning", "reasoning", reasoning),
        *streamed_part("prt_text", "text", text),
        idle(),
    )
