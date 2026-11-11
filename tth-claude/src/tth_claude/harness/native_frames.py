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
    parse_claude_message,
)

NativeMessage = ClaudeMessage | ClaudeCommandLifecycle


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
        if kind is None or kind == "stream_event":
            raise ValueError(f"unsupported claude message type: {kind!r}")
        # Match the native transport's forward-compatible unknown-frame policy.
        return None
    except (ValueError, KeyError, TypeError) as exc:
        raise DomainError(
            ErrorCode.UNSUPPORTED_NATIVE_EVENT, f"unsupported claude message: {exc}"
        ) from exc
