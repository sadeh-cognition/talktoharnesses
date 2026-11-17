"""Translate raw CLI frames directly into the adapter's typed message model."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Protocol

from claude_agent_sdk import ClaudeSDKClient
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from tth_claude.harness.schemas import (
    ClaudeCommandLifecycle,
    ClaudeMessage,
    ClaudeResultMessage,
    ClaudeStreamEvent,
    parse_claude_message,
)

NativeMessage = ClaudeMessage | ClaudeCommandLifecycle
# The blocks whose text streams, and the delta that carries each one's text
# under the block's own name (``text``, ``thinking``).
_STREAMED_BLOCKS = frozenset({"text", "thinking"})
_DELTA_BLOCKS = {"text_delta": "text", "thinking_delta": "thinking"}


class NativeTransport(Protocol):
    """The CLI's raw message stream, before the SDK's parser."""

    def receive_messages(self) -> AsyncIterator[dict[str, Any]]: ...


def native_transport(client: ClaudeSDKClient) -> NativeTransport:
    """The connected client's raw stream: the one use of the SDK's private ``_query``.

    The SDK's public ``receive_messages`` parses each frame and drops those it
    does not know, ``command_lifecycle`` among them, which the turn lifecycle
    needs. ``_query`` is checked against claude-agent-sdk 0.2.176, the
    packaged floor; an SDK bump must re-check it.
    """
    # An SDK that renames it is incompatible, not a stream that fails now and again.
    transport: NativeTransport | None = getattr(client, "_query", None)
    if transport is None:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE, "claude SDK client exposes no message stream"
        )
    return transport


def parse_native_frame(raw: dict[str, Any]) -> NativeMessage | None:
    """Ignore advisory and future frame types; reject malformed supported frames.

    Envelope metadata belongs to the CLI. Only the fields consumed by our
    normalizer enter its strict schemas; task notifications retain their full
    payload as system data. Conversation resets invalidate the native binding.
    """
    kind = raw.get("type")
    if kind == "conversation_reset":
        raise DomainError(
            ErrorCode.PROTOCOL_ERROR,
            "claude conversation was reset (for example by /clear); "
            "the session's native transcript is gone",
            details={"session_id": raw.get("session_id")},
        )
    try:
        if kind == "command_lifecycle":
            return ClaudeCommandLifecycle.model_validate(raw)
        if kind == "rate_limit_event":
            return None
        if kind == "system":
            return parse_claude_message(
                {
                    "type": "system",
                    "subtype": raw["subtype"],
                    "data": raw,
                }
            )
        if kind in {"assistant", "user"}:
            message = raw["message"]
            if not isinstance(message, dict):
                raise ValueError("claude message body must be an object")
            projected = {
                "type": kind,
                "content": message["content"],
                "session_id": raw.get("session_id"),
            }
            if kind == "assistant":
                projected.update(
                    model=message.get("model", ""),
                    message_id=message.get("id"),
                    usage=message.get("usage"),
                    parent_tool_use_id=raw.get("parent_tool_use_id"),
                )
            return parse_claude_message(projected)
        if kind == "result":
            fields = {
                key: value for key, value in raw.items() if key in ClaudeResultMessage.model_fields
            }
            if "modelUsage" in raw:
                fields["model_usage"] = raw["modelUsage"]
            status = fields.get("api_error_status")
            if isinstance(status, bool) or not isinstance(status, int):
                # Advisory: a status the CLI words another way names none,
                # and must not cost the session its result.
                fields.pop("api_error_status", None)
            return parse_claude_message(fields)
        if kind == "stream_event":
            return _stream_step(raw)
        if kind is None:
            raise ValueError(f"unsupported claude message type: {kind!r}")
        # Match the native transport's forward-compatible unknown-frame policy.
        return None
    except (ValueError, KeyError, TypeError) as exc:
        raise DomainError(
            ErrorCode.UNSUPPORTED_NATIVE_EVENT, f"unsupported claude message: {exc}"
        ) from exc


def _stream_step(raw: dict[str, Any]) -> ClaudeStreamEvent | None:
    """The step a ``stream_event`` frame tells, or None for one nothing consumes.

    A subagent's stream is skipped: its messages are published whole as they
    complete, so subagents running side by side cannot interleave their text.
    So are the steps of other blocks (a tool's input, a signature) and of the
    request itself (usage, stop, pings): the complete ``assistant`` message
    and the result carry what those tell.
    """
    if raw.get("parent_tool_use_id") is not None:
        return None
    event = raw["event"]
    if not isinstance(event, dict):
        raise ValueError("claude stream event must be an object")
    step = event.get("type")
    projected: dict[str, object]
    if step == "message_start":
        message = event["message"]
        if not isinstance(message, dict):
            raise ValueError("claude stream message must be an object")
        projected = {
            "step": step,
            "message_id": message.get("id"),
            "model": message.get("model", ""),
        }
    elif step == "content_block_start":
        block = event["content_block"]
        if not isinstance(block, dict):
            raise ValueError("claude stream content block must be an object")
        kind = block.get("type")
        if kind not in _STREAMED_BLOCKS:
            return None
        # A block may start with text; its deltas append to it.
        projected = {
            "step": "block_start",
            "index": event["index"],
            "block": kind,
            "text": block.get(kind, ""),
        }
    elif step == "content_block_delta":
        delta = event["delta"]
        if not isinstance(delta, dict):
            raise ValueError("claude stream delta must be an object")
        delta_type = delta.get("type")
        kind = _DELTA_BLOCKS.get(delta_type) if isinstance(delta_type, str) else None
        if kind is None:
            return None
        projected = {
            "step": "block_delta",
            "index": event["index"],
            "block": kind,
            "text": delta[kind],
        }
    elif step == "content_block_stop":
        projected = {"step": "block_stop", "index": event["index"]}
    else:
        return None
    return ClaudeStreamEvent.model_validate(projected)
