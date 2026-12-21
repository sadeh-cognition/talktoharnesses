"""Dynamic provider registry for ``tth-harness``, discovered from the host provider relay."""

from __future__ import annotations

import os

import httpx
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS

from tth_harness.providers.anthropic import AnthropicProvider
from tth_harness.providers.base import ModelProvider
from tth_harness.providers.openai_compat import OpenAICompatProvider

PROVIDER_GATEWAY_URL_ENV = "TTH_PROVIDER_GATEWAY_URL"
DEFAULT_PROVIDER_GATEWAY_URL = "http://tth-gateway.invalid:8080/__tth/provider"


def provider_gateway_url() -> str:
    return (
        os.environ.get(PROVIDER_GATEWAY_URL_ENV, "").strip() or DEFAULT_PROVIDER_GATEWAY_URL
    ).rstrip("/")


def build_provider(provider_id: str, gateway_base: str) -> ModelProvider | None:
    spec = HARNESS_PROVIDER_DEFINITIONS.get(provider_id)
    if spec is None:
        return None
    if spec.protocol == "anthropic":
        return AnthropicProvider(spec, gateway_base)
    return OpenAICompatProvider(spec, gateway_base)


async def fetch_configured_providers(
    client: httpx.AsyncClient,
    *,
    gateway_base: str | None = None,
) -> list[ModelProvider]:
    """Query the host provider relay for configured providers and instantiate their clients."""
    base = (gateway_base or provider_gateway_url()).rstrip("/")
    try:
        response = await client.get(f"{base}/_providers", timeout=10.0)
    except httpx.HTTPError as exc:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            f"Could not reach the TalkToHarnesses provider relay: {exc}",
        ) from exc
    if response.status_code != 200:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            f"The TalkToHarnesses provider relay returned HTTP {response.status_code}.",
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise DomainError(
            ErrorCode.PROTOCOL_ERROR,
            "Invalid response from the TalkToHarnesses provider relay.",
        ) from exc
    items = payload.get("providers") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    providers: list[ModelProvider] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        provider_id = item.get("id")
        if not isinstance(provider_id, str):
            continue
        provider = build_provider(provider_id, base)
        if provider is not None:
            providers.append(provider)
    return providers


def split_provider_model(model: str) -> tuple[str, str]:
    """Split ``'<provider>/<model_id>'`` into ``(provider_id, raw_model_id)``."""
    provider_id, sep, raw_model = model.partition("/")
    if not sep or not provider_id or not raw_model:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            f"tth-harness model {model!r} must have the form '<provider>/<model>'.",
            details={"model": model},
        )
    return provider_id, raw_model
