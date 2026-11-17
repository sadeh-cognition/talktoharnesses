"""A streamed turn in Muse's MSP notifications, for the streaming contract.

An item starts empty, streams its text as ``item/delta`` notifications and
completes with its whole text, as in Meta's recorded transcript
(``fixtures/text-run-single-turn.json``); a reasoning item streams the same way.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from tth_types.events import HarnessEvent

from tth_muse.harness.normalizer import MuseNormalizer

SESSION = "0198f0aa-1111-7000-8000-0000000000aa"
TURN = "018f6a1e-9b3c-7c21-a54a-2f30bd3c9f10"
# What the streaming contract does not hold for this harness, and why.
EXEMPTIONS: dict[str, str] = {}


def _item(item_id: str, kind: str, text: str, status: str) -> dict[str, Any]:
    item = {"itemId": item_id, "kind": kind, "turnId": TURN, "status": status, "text": text}
    return {"sessionId": SESSION, "item": item}


def _streamed_item(
    item_id: str, kind: str, pieces: Sequence[str]
) -> list[tuple[str, dict[str, Any]]]:
    """An item from its start through its deltas to its complete text."""
    return [
        ("item/started", _item(item_id, kind, "", "inProgress")),
        *(
            (
                "item/delta",
                {"sessionId": SESSION, "itemId": item_id, "field": "text", "delta": piece},
            )
            for piece in pieces
        ),
        ("item/completed", _item(item_id, kind, "".join(pieces), "completed")),
    ]


def normalize(
    *, reasoning: Sequence[str], text: Sequence[str], redaction: Sequence[str] = ()
) -> list[HarnessEvent]:
    """The events of a turn whose model thinks, then answers, in these pieces."""
    normalizer = MuseNormalizer()
    normalizer.session_id = SESSION
    normalizer.patterns = tuple(redaction)
    normalizer.begin_turn(uuid4())
    turn = {"sessionId": SESSION, "turnId": TURN}
    notifications = [
        ("turn/started", turn),
        *_streamed_item("item-reasoning", "reasoning", reasoning),
        *_streamed_item("item-message", "agentMessage", text),
        ("turn/completed", {**turn, "terminal": "completed", "durationMs": 1}),
    ]
    return [
        event
        for method, params in notifications
        for event in normalizer.on_notification(method, params)
    ]
