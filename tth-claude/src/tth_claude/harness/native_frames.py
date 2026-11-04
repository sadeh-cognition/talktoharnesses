"""Translate raw CLI frames directly into the adapter's typed message model."""

from __future__ import annotations

from typing import Any

from pydantic import TypeAdapter
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from tth_claude.harness.schemas import (
    ClaudeCommandLifecycle,
    ClaudeMessage,
    ClaudeResultMessage,
    ClaudeTextBlock,
    ClaudeThinkingBlock,
    ClaudeToolResultBlock,
    ClaudeToolUseBlock,
    parse_claude_message,
)

NativeMessage = ClaudeMessage | ClaudeCommandLifecycle
_TOOL_RESULT_CONTENT = TypeAdapter(str | list[dict[str, Any]] | None)


def _validate_content(content: object, *, user: bool) -> None:
    """Check consumed values before the domain projection can default or coerce them."""
    if user and isinstance(content, str):
        return
    if not isinstance(content, list):
        raise ValueError("claude content must be a list of objects")
    for block in content:
        if not isinstance(block, dict):
            raise ValueError("claude content block must be an object")
        kind = block.get("type")
        if kind == "text":
            ClaudeTextBlock.model_validate({"text": block["text"]}, strict=True)
        elif kind == "thinking":
            ClaudeThinkingBlock.model_validate({"thinking": block["thinking"]}, strict=True)
        elif kind == "tool_use":
            ClaudeToolUseBlock.model_validate(
                {key: block[key] for key in ("id", "name", "input")}, strict=True
            )
        elif kind == "tool_result":
            ClaudeToolResultBlock.model_validate(
                {
                    "tool_use_id": block["tool_use_id"],
                    "is_error": block.get("is_error"),
                },
                strict=True,
            )
            # Native tool results also carry structured blocks. The domain
            # keeps only textual output tails; preserve that existing projection
            # while rejecting malformed native content before it can be dropped.
            if "content" in block:
                _TOOL_RESULT_CONTENT.validate_python(block["content"], strict=True)
        else:
            raise ValueError(f"unsupported content block type: {kind!r}")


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
            _validate_content(message["content"], user=kind == "user")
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
            return parse_claude_message(fields)
        if kind is None or kind == "stream_event":
            raise ValueError(f"unsupported claude message type: {kind!r}")
        # Match the native transport's forward-compatible unknown-frame policy.
        return None
    except (ValueError, KeyError, TypeError) as exc:
        raise DomainError(
            ErrorCode.UNSUPPORTED_NATIVE_EVENT, f"unsupported claude message: {exc}"
        ) from exc
