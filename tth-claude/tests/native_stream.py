"""A streamed turn in the Claude Code CLI's own frames, for the streaming contract.

With partial messages on, the CLI forwards each raw API stream event of a
request as a ``stream_event`` frame and still sends every content block,
complete, in an ``assistant`` message of its own. The shapes follow
claude-agent-sdk 0.2.176 (``StreamEvent``) and the Anthropic stream events.
"""

from __future__ import annotations

from collections.abc import Sequence
from uuid import uuid4

from tth_types.events import HarnessEvent

from tth_claude.harness.native_frames import parse_native_frame
from tth_claude.harness.normalizer import ClaudeNormalizer
from tth_claude.harness.schemas import ClaudeCommandLifecycle, ClaudeResultMessage

SESSION = "sess-1"
# What the streaming contract does not hold for this harness, and why.
EXEMPTIONS: dict[str, str] = {}


def stream(event: dict[str, object], *, parent: str | None = None) -> dict[str, object]:
    return {
        "type": "stream_event",
        "uuid": str(uuid4()),
        "session_id": SESSION,
        "parent_tool_use_id": parent,
        "event": event,
    }


def message_start(message_id: str, *, parent: str | None = None) -> dict[str, object]:
    message = {"id": message_id, "type": "message", "role": "assistant", "model": "claude"}
    return stream({"type": "message_start", "message": {**message, "content": []}}, parent=parent)


def block_start(index: int, kind: str, *, parent: str | None = None) -> dict[str, object]:
    block: dict[str, object] = {"type": kind}
    if kind == "tool_use":
        block.update(id=f"tool-{index}", name="Bash", input={})
    else:
        block[kind] = ""
    return stream(
        {"type": "content_block_start", "index": index, "content_block": block}, parent=parent
    )


def text_delta(index: int, text: str, *, parent: str | None = None) -> dict[str, object]:
    delta = {"type": "text_delta", "text": text}
    return stream({"type": "content_block_delta", "index": index, "delta": delta}, parent=parent)


def thinking_delta(index: int, text: str) -> dict[str, object]:
    delta = {"type": "thinking_delta", "thinking": text}
    return stream({"type": "content_block_delta", "index": index, "delta": delta})


def block_stop(index: int) -> dict[str, object]:
    return stream({"type": "content_block_stop", "index": index})


def text_block(text: str) -> dict[str, object]:
    return {"type": "text", "text": text}


def thinking_block(text: str) -> dict[str, object]:
    return {"type": "thinking", "thinking": text, "signature": "sig"}


def assistant(
    message_id: str, *blocks: dict[str, object], parent: str | None = None
) -> dict[str, object]:
    """The complete message the CLI sends for the blocks a request finished."""
    return {
        "type": "assistant",
        "session_id": SESSION,
        "parent_tool_use_id": parent,
        "message": {"id": message_id, "model": "claude", "content": list(blocks)},
    }


def turn(redaction: Sequence[str] = ()) -> ClaudeNormalizer:
    normalizer = ClaudeNormalizer()
    normalizer.set_redaction_patterns(redaction)
    normalizer.set_session(SESSION)
    normalizer.begin_turn(uuid4())
    return normalizer


def feed(normalizer: ClaudeNormalizer, *frames: dict[str, object]) -> list[HarnessEvent]:
    """The events of ``frames``, each read as the adapter reads the CLI's stream."""
    events: list[HarnessEvent] = []
    for frame in frames:
        message = parse_native_frame(frame)
        assert not isinstance(message, ClaudeCommandLifecycle | ClaudeResultMessage)
        if message is not None:
            events.extend(normalizer.on_message(message))
    return events


def finish(normalizer: ClaudeNormalizer, *, interrupted: bool = False) -> list[HarnessEvent]:
    result = ClaudeResultMessage(subtype="success", session_id=SESSION)
    return normalizer.finish_turn(result, interrupted=interrupted)


def normalize(
    *, reasoning: Sequence[str], text: Sequence[str], redaction: Sequence[str] = ()
) -> list[HarnessEvent]:
    """The events of a turn whose model thinks, then answers, in these pieces.

    The thinking block's complete message comes after its stop event and the
    text block's before it: the contract holds whichever way the CLI orders them.
    """
    normalizer = turn(redaction)
    events = feed(
        normalizer,
        message_start("msg_1"),
        block_start(0, "thinking"),
        *(thinking_delta(0, piece) for piece in reasoning),
        stream({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta"}}),
        block_stop(0),
        assistant("msg_1", thinking_block("".join(reasoning))),
        block_start(1, "text"),
        *(text_delta(1, piece) for piece in text),
        assistant("msg_1", text_block("".join(text))),
        block_stop(1),
        stream({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}),
        stream({"type": "message_stop"}),
    )
    return events + finish(normalizer)
