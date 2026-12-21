"""Provider-neutral message, tool, and streaming delta types for ``tth-harness``."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NoReturn, Protocol, cast

import httpx
from tth_types.harness import HarnessModelInfo
from tth_types.turn_failures import provider_failure_code

MessageRole = Literal["system", "user", "assistant", "tool"]
_VALID_ROLES: frozenset[str] = frozenset({"system", "user", "assistant", "tool"})


class ProviderError(Exception):
    """Provider HTTP or SSE stream failure classified via ``provider_failure_code``."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def raise_for_provider_http_error(
    *,
    label: str,
    status_code: int,
    detail: str,
) -> NoReturn:
    """Classify an HTTP >= 400 provider response and raise :class:`ProviderError`."""
    code = provider_failure_code(detail, http_status=status_code)
    raise ProviderError(code, f"{label} returned HTTP {status_code}: {detail}")


def raise_for_provider_stream_error(
    *,
    label: str,
    error: object,
) -> NoReturn:
    """Classify an in-stream SSE error payload and raise :class:`ProviderError`."""
    if isinstance(error, dict):
        err_type = str(error.get("type") or error.get("code") or "error")
        err_msg = str(error.get("message") or err_type)
    else:
        err_type = "error"
        err_msg = str(error or f"{label} stream error")
    code = provider_failure_code(err_msg, detail=error)
    raise ProviderError(code, f"{label} stream error ({err_type}): {err_msg}")


def int_or_none(value: object) -> int | None:
    """Return ``value`` as an ``int`` if it is a non-boolean integer, else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_tool_arguments(raw: str) -> tuple[dict[str, Any], str | None]:
    """Decode a streamed JSON object of tool arguments, returning ``(args, error)``."""
    stripped = raw.strip()
    if not stripped:
        return {}, None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        return {}, f"Invalid JSON tool arguments: {exc.msg}"
    if not isinstance(parsed, dict):
        return {}, "Tool arguments must be a JSON object."
    return parsed, None


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """One tool exposed to the model in OpenAI JSON-Schema form."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ToolCall:
    """One tool invocation emitted by the model."""

    id: str
    name: str
    arguments: dict[str, Any]
    parse_error: str | None = None


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """Provider-neutral conversation message persisted in session state."""

    role: MessageRole
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.tool_calls:
            data["tool_calls"] = [
                {
                    "id": tc.id,
                    "name": tc.name,
                    "arguments": tc.arguments,
                }
                for tc in self.tool_calls
            ]
        if self.tool_call_id is not None:
            data["tool_call_id"] = self.tool_call_id
        if self.name is not None:
            data["name"] = self.name
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChatMessage:
        role = data.get("role")
        if not isinstance(role, str) or role not in _VALID_ROLES:
            raise ValueError(f"Invalid message role: {role!r}")
        raw_calls = data.get("tool_calls")
        if raw_calls is not None and not isinstance(raw_calls, list):
            raise ValueError("tool_calls must be a list")
        calls: list[ToolCall] = []
        for item in raw_calls or ():
            if not isinstance(item, dict):
                raise ValueError("tool_call entry must be an object")
            tc_id = item.get("id")
            tc_name = item.get("name")
            tc_args = item.get("arguments")
            if not isinstance(tc_id, str) or not tc_id:
                raise ValueError("tool_call requires a non-empty string id")
            if not isinstance(tc_name, str) or not tc_name:
                raise ValueError("tool_call requires a non-empty string name")
            if tc_args is None:
                parsed_args: dict[str, Any] = {}
            elif isinstance(tc_args, dict):
                parsed_args = dict(tc_args)
            else:
                raise ValueError("tool_call arguments must be an object")
            calls.append(ToolCall(id=tc_id, name=tc_name, arguments=parsed_args))
        tool_call_id = data.get("tool_call_id")
        if tool_call_id is not None and not isinstance(tool_call_id, str):
            raise ValueError("tool_call_id must be a string or null")
        name = data.get("name")
        if name is not None and not isinstance(name, str):
            raise ValueError("name must be a string or null")
        content = data.get("content")
        if content is None:
            content_str = ""
        elif isinstance(content, str):
            content_str = content
        else:
            raise ValueError("content must be a string or null")
        return cls(
            role=cast(MessageRole, role),
            content=content_str,
            tool_calls=tuple(calls),
            tool_call_id=tool_call_id,
            name=name,
        )


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ReasoningDelta:
    text: str


@dataclass(frozen=True, slots=True)
class UsageDelta:
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class CompletionFinished:
    tool_calls: tuple[ToolCall, ...] = field(default_factory=tuple)
    finish_reason: str | None = None
    model: str | None = None


StreamEvent = TextDelta | ReasoningDelta | UsageDelta | CompletionFinished


class ModelProvider(Protocol):
    """Pluggable provider backend speaking through TTH's host provider relay."""

    id: str
    label: str
    kind: Literal["local", "cloud"]

    async def discover_models(self, client: httpx.AsyncClient) -> list[HarnessModelInfo]: ...

    def stream_completion(
        self,
        client: httpx.AsyncClient,
        *,
        model: str,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDefinition],
        effort: str | None = None,
        service_tier: str | None = None,
    ) -> AsyncIterator[StreamEvent]: ...
