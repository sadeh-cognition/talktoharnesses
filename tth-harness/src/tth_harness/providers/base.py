"""Provider-neutral message, tool, and streaming delta types for ``tth-harness``."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import httpx
from tth_types.harness import HarnessModelInfo

MessageRole = Literal["system", "user", "assistant", "tool"]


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
    raw_arguments: str = ""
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
                    "raw_arguments": tc.raw_arguments,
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
        raw_calls = data.get("tool_calls") or []
        calls = tuple(
            ToolCall(
                id=str(item["id"]),
                name=str(item["name"]),
                arguments=dict(item.get("arguments") or {}),
                raw_arguments=str(item.get("raw_arguments") or ""),
            )
            for item in raw_calls
            if isinstance(item, dict)
        )
        return cls(
            role=data["role"],
            content=str(data.get("content") or ""),
            tool_calls=calls,
            tool_call_id=data.get("tool_call_id"),
            name=data.get("name"),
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
    model: str | None = None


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
