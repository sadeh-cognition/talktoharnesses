"""Provider configuration contracts and canonical catalog for ``tth-harness``.

Provider credentials and endpoints are installation-wide and stored on the
TalkToHarnesses host. Status payloads never include raw API keys.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, field_validator

from tth_types.base import FROZEN

__all__ = [
    "AuthHeaderKind",
    "HARNESS_PROVIDER_DEFINITIONS",
    "HarnessProviderConfigUpdate",
    "HarnessProviderDefinition",
    "HarnessProviderStatus",
    "ProviderConfigSource",
    "ProviderKind",
    "ProviderProtocol",
    "normalize_provider_base_url",
]

ProviderKind = Literal["local", "cloud"]
ProviderConfigSource = Literal["managed", "env", "none"]
ProviderProtocol = Literal["openai_compat", "anthropic"]
AuthHeaderKind = Literal["bearer", "x-api-key"]


@dataclass(frozen=True, slots=True)
class HarnessProviderDefinition:
    """Canonical metadata and endpoint contract for one ``tth-harness`` provider."""

    id: str
    label: str
    kind: ProviderKind
    protocol: ProviderProtocol
    auth_header: AuthHeaderKind
    models_path: str
    chat_path: str
    router_models_path: str | None = None
    extra_allowed_routes: tuple[tuple[str, str], ...] = ()
    default_base_url: str | None = None
    base_url_required: bool = False
    api_key_required: bool = True
    env_base_url_variable: str | None = None
    env_api_key_variable: str | None = None
    extra_headers: tuple[tuple[str, str], ...] = ()
    supports_reasoning_effort: bool = False
    supports_service_tier: bool = False

    @property
    def allowed_routes(self) -> tuple[tuple[str, str], ...]:
        routes: list[tuple[str, str]] = []
        if self.router_models_path is not None:
            routes.append(("GET", self.router_models_path))
        routes.append(("GET", self.models_path))
        routes.append(("POST", self.chat_path))
        routes.extend(self.extra_allowed_routes)
        return tuple(routes)

    def route_allowed(self, method: str, path: str) -> bool:
        upper = method.upper()
        return any(
            allowed_method == upper and (path == prefix or path.startswith(prefix + "/"))
            for allowed_method, prefix in self.allowed_routes
        )


HARNESS_PROVIDER_DEFINITIONS: Mapping[str, HarnessProviderDefinition] = {
    spec.id: spec
    for spec in (
        HarnessProviderDefinition(
            id="llama_cpp",
            label="llama.cpp",
            kind="local",
            protocol="openai_compat",
            auth_header="bearer",
            router_models_path="/models",
            models_path="/v1/models",
            chat_path="/v1/chat/completions",
            extra_allowed_routes=(
                ("GET", "/props"),
                ("GET", "/health"),
                ("POST", "/v1/responses"),
            ),
            base_url_required=True,
            api_key_required=False,
            env_base_url_variable="TTH_LLAMA_CPP_BASE_URL",
            env_api_key_variable="TTH_LLAMA_CPP_API_KEY",
        ),
        HarnessProviderDefinition(
            id="openai",
            label="OpenAI",
            kind="cloud",
            protocol="openai_compat",
            auth_header="bearer",
            models_path="/v1/models",
            chat_path="/v1/chat/completions",
            extra_allowed_routes=(("POST", "/v1/responses"),),
            default_base_url="https://api.openai.com",
            env_api_key_variable="OPENAI_API_KEY",
            supports_reasoning_effort=True,
            supports_service_tier=True,
        ),
        HarnessProviderDefinition(
            id="anthropic",
            label="Anthropic",
            kind="cloud",
            protocol="anthropic",
            auth_header="x-api-key",
            models_path="/v1/models",
            chat_path="/v1/messages",
            default_base_url="https://api.anthropic.com",
            env_api_key_variable="ANTHROPIC_API_KEY",
            extra_headers=(("anthropic-version", "2023-06-01"),),
        ),
        HarnessProviderDefinition(
            id="gemini",
            label="Google Gemini",
            kind="cloud",
            protocol="openai_compat",
            auth_header="bearer",
            models_path="/v1beta/openai/models",
            chat_path="/v1beta/openai/chat/completions",
            default_base_url="https://generativelanguage.googleapis.com",
            env_api_key_variable="GEMINI_API_KEY",
        ),
        HarnessProviderDefinition(
            id="groq",
            label="Groq",
            kind="cloud",
            protocol="openai_compat",
            auth_header="bearer",
            models_path="/openai/v1/models",
            chat_path="/openai/v1/chat/completions",
            default_base_url="https://api.groq.com",
            env_api_key_variable="GROQ_API_KEY",
        ),
        HarnessProviderDefinition(
            id="openrouter",
            label="OpenRouter",
            kind="cloud",
            protocol="openai_compat",
            auth_header="bearer",
            models_path="/api/v1/models",
            chat_path="/api/v1/chat/completions",
            default_base_url="https://openrouter.ai",
            env_api_key_variable="OPENROUTER_API_KEY",
        ),
    )
}


class HarnessProviderStatus(BaseModel):
    """One provider's configuration status for ``tth-harness`` on this host."""

    model_config = FROZEN

    id: str
    label: str
    kind: ProviderKind
    configured: bool
    source: ProviderConfigSource
    base_url: str | None = None
    api_key_configured: bool = False
    managed_api_key_configured: bool = False
    api_key_required: bool = True
    base_url_required: bool = False
    env_base_url_variable: str | None = None
    env_api_key_variable: str | None = None
    has_managed_config: bool = False


def normalize_provider_base_url(value: str | None) -> str | None:
    """Validate and normalize a provider base URL without credentials, query, or fragment."""
    if value is None:
        return None
    stripped = value.strip().rstrip("/")
    if not stripped:
        return None
    parts = urlsplit(stripped)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        msg = "Base URL must be an absolute http(s) URL."
        raise ValueError(msg)
    if parts.username is not None or parts.password is not None:
        msg = "Base URL must not include embedded credentials."
        raise ValueError(msg)
    if parts.query or parts.fragment:
        msg = "Base URL must not include a query string or fragment."
        raise ValueError(msg)
    return stripped


class HarnessProviderConfigUpdate(BaseModel):
    """Create or update a managed provider configuration for ``tth-harness``."""

    model_config = FROZEN

    base_url: str | None = None
    api_key: str | None = None
    clear_api_key: bool = False

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str | None) -> str | None:
        return normalize_provider_base_url(value)

    @field_validator("api_key")
    @classmethod
    def normalize_api_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None
