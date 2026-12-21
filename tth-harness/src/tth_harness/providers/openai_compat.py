"""OpenAI-compatible provider implementations (llama.cpp, OpenAI, Gemini, Groq, OpenRouter)."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any
from uuid import uuid4

import httpx
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessEffortInfo,
    HarnessModelInfo,
    HarnessServiceTierInfo,
)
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
    int_or_none,
    parse_tool_arguments,
    raise_for_provider_http_error,
    raise_for_provider_stream_error,
)

logger = logging.getLogger(__name__)

_EFFORT_NONE = HarnessEffortInfo(id="none", label="None")
_EFFORT_MINIMAL = HarnessEffortInfo(id="minimal", label="Minimal")
_EFFORT_LOW = HarnessEffortInfo(id="low", label="Low")
_EFFORT_MEDIUM = HarnessEffortInfo(id="medium", label="Medium")
_EFFORT_HIGH = HarnessEffortInfo(id="high", label="High")
_EFFORT_XHIGH = HarnessEffortInfo(id="xhigh", label="Extra high")

_OPENAI_O_SERIES_EFFORTS: tuple[HarnessEffortInfo, ...] = (
    _EFFORT_LOW,
    _EFFORT_MEDIUM,
    _EFFORT_HIGH,
)
_OPENAI_GPT5_EFFORTS: tuple[HarnessEffortInfo, ...] = (
    _EFFORT_MINIMAL,
    _EFFORT_LOW,
    _EFFORT_MEDIUM,
    _EFFORT_HIGH,
)
_OPENAI_GPT5_PLUS_EFFORTS: tuple[HarnessEffortInfo, ...] = (
    _EFFORT_NONE,
    _EFFORT_LOW,
    _EFFORT_MEDIUM,
    _EFFORT_HIGH,
    _EFFORT_XHIGH,
)

OPENAI_SERVICE_TIERS: tuple[HarnessServiceTierInfo, ...] = (
    HarnessServiceTierInfo(
        id="flex",
        label="Flex",
        description="Lower cost with higher latency (OpenAI flex tier).",
    ),
)

_NON_CHAT_OPENAI_TOKENS = (
    "embedding",
    "whisper",
    "tts-",
    "dall-e",
    "moderation",
    "babbage",
    "davinci",
    "sora",
    "audio-preview",
    "realtime",
    "transcribe",
    "image-",
)


_OPENAI_O_REASONING_PREFIXES = ("o1", "o3", "o4")
_OPENAI_NON_REASONING_EFFORT_PREFIXES = ("o1-mini", "o1-preview")
_OPENAI_NON_REASONING_TOKENS = ("-chat", "-search")


def _is_chat_model(provider_id: str, model_id: str) -> bool:
    if provider_id != "openai":
        return True
    lower = model_id.lower()
    return not any(token in lower for token in _NON_CHAT_OPENAI_TOKENS)


def _openai_efforts(provider_id: str, model_id: str) -> tuple[HarnessEffortInfo, ...]:
    """Effort levels accepted by OpenAI's ``reasoning_effort`` for ``model_id``."""
    if provider_id != "openai":
        return ()
    lower = model_id.lower()
    if any(
        lower == prefix or lower.startswith(prefix + "-")
        for prefix in _OPENAI_NON_REASONING_EFFORT_PREFIXES
    ):
        return ()
    if any(token in lower for token in _OPENAI_NON_REASONING_TOKENS):
        return ()
    if lower == "gpt-5" or lower.startswith("gpt-5-"):
        return _OPENAI_GPT5_EFFORTS
    if lower.startswith("gpt-5."):
        return _OPENAI_GPT5_PLUS_EFFORTS
    if any(
        lower == prefix or lower.startswith(prefix + "-") for prefix in _OPENAI_O_REASONING_PREFIXES
    ):
        return _OPENAI_O_SERIES_EFFORTS
    return ()


def _format_openai_messages(messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
    formatted: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "tool":
            formatted.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id or "",
                    "content": msg.content,
                }
            )
            continue
        entry: dict[str, Any] = {"role": msg.role, "content": msg.content}
        if msg.role == "assistant" and msg.tool_calls:
            entry["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments),
                    },
                }
                for tc in msg.tool_calls
            ]
        formatted.append(entry)
    return formatted


def _format_openai_tools(tools: Sequence[ToolDefinition]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            },
        }
        for tool in tools
    ]


class OpenAICompatProvider:
    """OpenAI-compatible provider communicating through TTH's host provider relay."""

    def __init__(self, config: HarnessProviderDefinition, gateway_base: str) -> None:
        self._config = config
        self.id = config.id
        self.label = config.label
        self.kind = config.kind
        self._service_tiers = OPENAI_SERVICE_TIERS if config.supports_service_tier else ()
        self._base = f"{gateway_base.rstrip('/')}/{config.id}"

    async def discover_models(self, client: httpx.AsyncClient) -> list[HarnessModelInfo]:
        entries: list[tuple[str, str]] = []
        if self._config.router_models_path is not None:
            entries = await self._fetch_router_models(client)
        if not entries:
            entries = await self._fetch_openai_models(client)

        seen: set[str] = set()
        models: list[HarnessModelInfo] = []
        for raw_id, label in entries:
            if not raw_id or raw_id in seen or not _is_chat_model(self.id, raw_id):
                continue
            seen.add(raw_id)
            efforts = (
                _openai_efforts(self.id, raw_id) if self._config.supports_reasoning_effort else ()
            )
            models.append(
                HarnessModelInfo(
                    id=f"{self.id}/{raw_id}",
                    label=label,
                    provider=self.id,
                    efforts=efforts,
                    service_tiers=self._service_tiers,
                )
            )
        return models

    async def _fetch_router_models(self, client: httpx.AsyncClient) -> list[tuple[str, str]]:
        assert self._config.router_models_path is not None
        url = f"{self._base}{self._config.router_models_path}"
        try:
            response = await client.get(url, timeout=15.0)
        except httpx.HTTPError:
            return []
        if response.status_code != 200:
            return []
        try:
            payload = response.json()
        except ValueError:
            return []
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            items = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return []
        results: list[tuple[str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id") or item.get("name")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            raw_id = raw_id.strip()
            status = item.get("status")
            status_value = status.get("value") if isinstance(status, dict) else status
            label = f"{raw_id} (loaded)" if status_value == "loaded" else raw_id
            results.append((raw_id, label))
        return results

    async def _fetch_openai_models(self, client: httpx.AsyncClient) -> list[tuple[str, str]]:
        url = f"{self._base}{self._config.models_path}"
        try:
            response = await client.get(url, timeout=15.0)
        except httpx.HTTPError as exc:
            logger.warning("Failed to list models for provider %s: %s", self.id, exc)
            return []
        if response.status_code != 200:
            logger.warning(
                "Model listing for provider %s returned status %s", self.id, response.status_code
            )
            return []
        try:
            payload = response.json()
        except ValueError:
            return []
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return []
        results: list[tuple[str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            raw_id = raw_id.strip()
            # Gemini's OpenAI-compat /models returns "models/gemini-2.5-flash".
            if self.id == "gemini" and raw_id.startswith("models/"):
                raw_id = raw_id.removeprefix("models/")
            display = item.get("name")
            label = display.strip() if isinstance(display, str) and display.strip() else raw_id
            results.append((raw_id, label))
        results.sort(key=lambda pair: pair[0].lower())
        return results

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
        body: dict[str, Any] = {
            "model": model,
            "messages": _format_openai_messages(messages),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            body["tools"] = _format_openai_tools(tools)
        if effort and self._config.supports_reasoning_effort:
            supported_efforts = _openai_efforts(self.id, model)
            if any(item.id == effort for item in supported_efforts):
                body["reasoning_effort"] = effort
        if service_tier and self._config.supports_service_tier:
            body["service_tier"] = service_tier

        url = f"{self._base}{self._config.chat_path}"
        tool_buffers: dict[int, dict[str, str]] = {}
        index_alias: dict[int, int] = {}
        finish_reason: str | None = None
        resolved_model: str | None = None
        latest_usage: UsageDelta | None = None

        try:
            async with client.stream("POST", url, json=body) as response:
                if response.status_code >= 400:
                    detail = (await response.aread()).decode("utf-8", errors="replace")[:500]
                    raise_for_provider_http_error(
                        label=self.label,
                        status_code=response.status_code,
                        detail=detail,
                    )
                async for line in response.aiter_lines():
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    payload_text = line.removeprefix("data:").strip()
                    if not payload_text or payload_text == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(payload_text)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    err = chunk.get("error")
                    if err is not None:
                        raise_for_provider_stream_error(label=self.label, error=err)
                    if isinstance(chunk.get("model"), str) and chunk["model"]:
                        resolved_model = chunk["model"]

                    usage = chunk.get("usage")
                    if isinstance(usage, dict):
                        latest_usage = _usage_from_openai(usage, chunk.get("timings"))

                    choices = chunk.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    choice = choices[0]
                    if not isinstance(choice, dict):
                        continue
                    if isinstance(choice.get("finish_reason"), str):
                        finish_reason = choice["finish_reason"]
                    delta = choice.get("delta")
                    if not isinstance(delta, dict):
                        continue

                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(reasoning, str) and reasoning:
                        yield ReasoningDelta(text=reasoning)

                    content = delta.get("content")
                    if isinstance(content, str) and content:
                        yield TextDelta(text=content)

                    raw_tool_calls = delta.get("tool_calls")
                    if isinstance(raw_tool_calls, list):
                        for tc_delta in raw_tool_calls:
                            if not isinstance(tc_delta, dict):
                                continue
                            raw_idx = tc_delta.get("index")
                            tc_id = (
                                tc_delta["id"]
                                if isinstance(tc_delta.get("id"), str) and tc_delta["id"]
                                else ""
                            )
                            if isinstance(raw_idx, int) and not isinstance(raw_idx, bool):
                                idx = index_alias.get(raw_idx, raw_idx)
                                existing = tool_buffers.get(idx)
                                if (
                                    existing is not None
                                    and tc_id
                                    and existing["id"]
                                    and existing["id"] != tc_id
                                ):
                                    idx = max(tool_buffers) + 1
                                    index_alias[raw_idx] = idx
                            elif tc_id:
                                matching = next(
                                    (k for k, v in tool_buffers.items() if v["id"] == tc_id),
                                    None,
                                )
                                idx = (
                                    matching
                                    if matching is not None
                                    else (max(tool_buffers) + 1 if tool_buffers else 0)
                                )
                            else:
                                idx = max(tool_buffers) if tool_buffers else 0
                            slot = tool_buffers.setdefault(
                                idx, {"id": "", "name": "", "arguments": ""}
                            )
                            if tc_id:
                                slot["id"] = tc_id
                            fn = tc_delta.get("function")
                            if isinstance(fn, dict):
                                if isinstance(fn.get("name"), str) and fn["name"]:
                                    slot["name"] += fn["name"]
                                if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                                    slot["arguments"] += fn["arguments"]
        except httpx.HTTPError as exc:
            raise DomainError(
                ErrorCode.RUNTIME_TIMEOUT,
                f"Failed to communicate with {self.label}: {exc}",
                details={"provider": self.id},
            ) from exc

        if latest_usage is not None:
            yield latest_usage

        assembled: list[ToolCall] = []
        for idx in sorted(tool_buffers):
            slot = tool_buffers[idx]
            if not slot["name"]:
                continue
            args, parse_error = parse_tool_arguments(slot["arguments"])
            assembled.append(
                ToolCall(
                    id=slot["id"] or f"call_{uuid4().hex[:12]}",
                    name=slot["name"],
                    arguments=args,
                    parse_error=parse_error,
                )
            )
        yield CompletionFinished(
            tool_calls=tuple(assembled),
            finish_reason=finish_reason,
            model=resolved_model,
        )


def _usage_from_openai(usage: dict[str, Any], timings: object) -> UsageDelta:
    input_tokens = int_or_none(usage.get("prompt_tokens"))
    output_tokens = int_or_none(usage.get("completion_tokens"))
    total_tokens = int_or_none(usage.get("total_tokens"))
    cached: int | None = None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        cached = int_or_none(details.get("cached_tokens"))
    if cached is None and isinstance(timings, dict):
        cached = int_or_none(timings.get("cache_n"))
    return UsageDelta(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_input_tokens=cached,
    )
