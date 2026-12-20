"""Anthropic Messages API provider implementation for ``tth-harness``."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any
from uuid import uuid4

import httpx
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import HarnessModelInfo
from tth_types.providers import HarnessProviderDefinition

from tth_harness.providers.base import (
    ChatMessage,
    CompletionFinished,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolDefinition,
    UsageDelta,
)

logger = logging.getLogger(__name__)

_DEFAULT_MAX_TOKENS = 8192


def _append_user_block(anth_messages: list[dict[str, Any]], block: dict[str, Any]) -> None:
    """Append ``block`` to a trailing ``user`` message, converting text content if needed."""
    if anth_messages and anth_messages[-1]["role"] == "user":
        prev = anth_messages[-1]["content"]
        if isinstance(prev, list):
            prev.append(block)
        elif isinstance(prev, str) and prev:
            anth_messages[-1]["content"] = [{"type": "text", "text": prev}, block]
        else:
            anth_messages[-1]["content"] = [block]
    else:
        anth_messages.append({"role": "user", "content": [block]})


def _format_anthropic_payload(
    *,
    model: str,
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolDefinition],
) -> dict[str, Any]:
    system_parts: list[str] = []
    anth_messages: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "system":
            if msg.content:
                system_parts.append(msg.content)
            continue
        if msg.role == "tool":
            _append_user_block(
                anth_messages,
                {
                    "type": "tool_result",
                    "tool_use_id": msg.tool_call_id or "",
                    "content": msg.content,
                },
            )
            continue
        if msg.role == "user":
            if anth_messages and anth_messages[-1]["role"] == "user":
                _append_user_block(anth_messages, {"type": "text", "text": msg.content})
            else:
                anth_messages.append({"role": "user", "content": msg.content})
            continue
        if msg.role == "assistant" and msg.tool_calls:
            blocks: list[dict[str, Any]] = []
            if msg.content:
                blocks.append({"type": "text", "text": msg.content})
            for tc in msg.tool_calls:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tc.id,
                        "name": tc.name,
                        "input": tc.arguments,
                    }
                )
            anth_messages.append({"role": "assistant", "content": blocks})
            continue
        if msg.role == "assistant" and not msg.content:
            continue
        anth_messages.append({"role": msg.role, "content": msg.content})

    body: dict[str, Any] = {
        "model": model,
        "max_tokens": _DEFAULT_MAX_TOKENS,
        "messages": anth_messages,
        "stream": True,
    }
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    if tools:
        body["tools"] = [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.parameters,
            }
            for tool in tools
        ]
    return body


class AnthropicProvider:
    """Anthropic Messages provider communicating through TTH's host provider relay."""

    def __init__(self, config: HarnessProviderDefinition, gateway_base: str) -> None:
        self._config = config
        self.id = config.id
        self.label = config.label
        self.kind = config.kind
        self._base = f"{gateway_base.rstrip('/')}/{config.id}"

    async def discover_models(self, client: httpx.AsyncClient) -> list[HarnessModelInfo]:
        try:
            response = await client.get(f"{self._base}{self._config.models_path}", timeout=15.0)
        except httpx.HTTPError as exc:
            logger.warning("Failed to list Anthropic models: %s", exc)
            return []
        if response.status_code != 200:
            return []
        try:
            payload = response.json()
        except ValueError:
            return []
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return []
        models: list[HarnessModelInfo] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip() or raw_id in seen:
                continue
            seen.add(raw_id)
            display = item.get("display_name")
            label = display.strip() if isinstance(display, str) and display.strip() else raw_id
            models.append(
                HarnessModelInfo(
                    id=f"{self.id}/{raw_id}",
                    label=label,
                    provider=self.id,
                    efforts=(),
                    service_tiers=(),
                )
            )
        return models

    async def stream_completion(
        self,
        client: httpx.AsyncClient,
        *,
        model: str,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDefinition],
        effort: str | None = None,
        service_tier: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        del effort, service_tier
        body = _format_anthropic_payload(model=model, messages=messages, tools=tools)
        url = f"{self._base}{self._config.chat_path}"

        blocks: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        resolved_model: str | None = None
        input_tokens: int | None = None
        cached_input_tokens: int | None = None
        output_tokens: int | None = None

        try:
            async with client.stream("POST", url, json=body) as response:
                if response.status_code >= 400:
                    detail = (await response.aread()).decode("utf-8", errors="replace")[:500]
                    raise DomainError(
                        ErrorCode.PROTOCOL_ERROR,
                        f"Anthropic returned HTTP {response.status_code}: {detail}",
                        details={"provider": self.id, "status_code": response.status_code},
                    )
                async for line in response.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    payload_text = line.removeprefix("data:").strip()
                    if not payload_text:
                        continue
                    try:
                        event = json.loads(payload_text)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    event_type = event.get("type")
                    if event_type == "error":
                        err = event.get("error")
                        if isinstance(err, dict):
                            err_type = str(err.get("type") or "error")
                            err_msg = str(err.get("message") or err_type)
                        else:
                            err_type = "error"
                            err_msg = str(err or "Anthropic stream error")
                        raise DomainError(
                            ErrorCode.PROTOCOL_ERROR,
                            f"Anthropic stream error ({err_type}): {err_msg}",
                            details={"provider": self.id, "error_type": err_type},
                        )
                    if event_type == "message_start":
                        message = event.get("message")
                        if isinstance(message, dict):
                            if isinstance(message.get("model"), str):
                                resolved_model = message["model"]
                            usage = message.get("usage")
                            if isinstance(usage, dict):
                                uncached = _int(usage.get("input_tokens")) or 0
                                cache_read = _int(usage.get("cache_read_input_tokens")) or 0
                                cache_create = _int(usage.get("cache_creation_input_tokens")) or 0
                                input_tokens = uncached + cache_read + cache_create
                                cached_input_tokens = cache_read if cache_read > 0 else None
                                output_tokens = _int(usage.get("output_tokens"))
                    elif event_type == "content_block_start":
                        index = _int(event.get("index"))
                        block = event.get("content_block")
                        if (
                            index is not None
                            and isinstance(block, dict)
                            and block.get("type") == "tool_use"
                        ):
                            blocks[index] = {
                                "id": str(block.get("id") or f"toolu_{uuid4().hex[:12]}"),
                                "name": str(block.get("name") or ""),
                                "input_json": "",
                            }
                    elif event_type == "content_block_delta":
                        index = _int(event.get("index"))
                        delta = event.get("delta")
                        if not isinstance(delta, dict):
                            continue
                        delta_type = delta.get("type")
                        if delta_type == "text_delta":
                            text = delta.get("text")
                            if isinstance(text, str) and text:
                                yield TextDelta(text=text)
                        elif delta_type == "thinking_delta":
                            thinking = delta.get("thinking")
                            if isinstance(thinking, str) and thinking:
                                yield ReasoningDelta(text=thinking)
                        elif delta_type == "input_json_delta" and index in blocks:
                            partial = delta.get("partial_json")
                            if isinstance(partial, str):
                                blocks[index]["input_json"] += partial
                    elif event_type == "message_delta":
                        delta = event.get("delta")
                        if isinstance(delta, dict) and isinstance(delta.get("stop_reason"), str):
                            finish_reason = delta["stop_reason"]
                        usage = event.get("usage")
                        if isinstance(usage, dict):
                            out = _int(usage.get("output_tokens"))
                            if out is not None:
                                output_tokens = out
        except httpx.HTTPError as exc:
            raise DomainError(
                ErrorCode.RUNTIME_TIMEOUT,
                f"Failed to communicate with Anthropic: {exc}",
                details={"provider": self.id},
            ) from exc

        if input_tokens is not None or output_tokens is not None:
            total = (
                (input_tokens or 0) + (output_tokens or 0)
                if input_tokens is not None and output_tokens is not None
                else None
            )
            yield UsageDelta(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total,
                cached_input_tokens=cached_input_tokens,
                model=resolved_model,
            )

        tool_calls: list[ToolCall] = []
        for idx in sorted(blocks):
            entry = blocks[idx]
            raw_json = entry["input_json"].strip()
            parse_error: str | None = None
            args: dict[str, Any] = {}
            if raw_json:
                try:
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, dict):
                        args = parsed
                    else:
                        parse_error = "Tool arguments must be a JSON object."
                except json.JSONDecodeError as exc:
                    parse_error = f"Invalid JSON tool arguments: {exc.msg}"
            tool_calls.append(
                ToolCall(
                    id=entry["id"],
                    name=entry["name"],
                    arguments=args,
                    raw_arguments=raw_json,
                    parse_error=parse_error,
                )
            )
        yield CompletionFinished(
            tool_calls=tuple(tool_calls),
            finish_reason=finish_reason,
            model=resolved_model,
        )


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
