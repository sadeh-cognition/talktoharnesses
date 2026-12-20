"""Host-side provider configuration store for ``tth-harness``.

Stores managed endpoints and API keys for local providers (such as ``llama.cpp``)
and cloud providers (OpenAI, Anthropic, Google Gemini, Groq, OpenRouter) under
the TalkToHarnesses state directory with ``0600`` permissions. Credentials never
enter sandbox containers or status payloads.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.providers import (
    HARNESS_PROVIDER_DEFINITIONS,
    HarnessProviderConfigUpdate,
    HarnessProviderDefinition,
    HarnessProviderStatus,
    ProviderConfigSource,
)

from talktoharnesses.remote.sandbox import SandboxConfig

__all__ = [
    "HARNESS_PROVIDER_SPECS",
    "HarnessProviderSpec",
    "HostProviderConfigs",
    "ResolvedProviderUpstream",
    "configured_provider_descriptors",
    "delete_provider_config",
    "list_provider_statuses",
    "resolve_provider_upstream",
    "save_provider_config",
]

HarnessProviderSpec = HarnessProviderDefinition
HARNESS_PROVIDER_SPECS: Mapping[str, HarnessProviderDefinition] = HARNESS_PROVIDER_DEFINITIONS

PROVIDERS_FILENAME = "providers.json"


class _StoredProviderEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    base_url: str | None = None
    api_key: str | None = None


class _StoredProvidersDocument(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    providers: dict[str, _StoredProviderEntry] = {}


@dataclass(frozen=True, slots=True)
class ResolvedProviderUpstream:
    """Host-only resolved upstream URL and credential for one provider."""

    spec: HarnessProviderDefinition
    base_url: str
    api_key: str | None = None


@dataclass(frozen=True, slots=True)
class _ResolvedProviderState:
    base_url: str | None
    api_key: str | None
    source: ProviderConfigSource
    configured: bool
    has_managed: bool
    managed_api_key_configured: bool


def _require_spec(provider_id: str) -> HarnessProviderDefinition:
    spec = HARNESS_PROVIDER_SPECS.get(provider_id)
    if spec is None:
        raise DomainError(
            ErrorCode.NOT_FOUND,
            f"Unknown tth-harness provider {provider_id!r}.",
            details={"provider": provider_id},
        )
    return spec


def _store_path(config: SandboxConfig) -> Path | None:
    if config.login_dir is None:
        return None
    return Path(config.login_dir) / HarnessKind.HARNESS.value / PROVIDERS_FILENAME


def _read_store(path: Path | None) -> dict[str, _StoredProviderEntry]:
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return dict(_StoredProvidersDocument.model_validate(raw).providers)
    except (OSError, ValueError):
        return {}


def _write_store(path: Path, entries: dict[str, _StoredProviderEntry]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    document = _StoredProvidersDocument(providers=entries).model_dump(mode="json")
    payload = json.dumps(document, indent=2, sort_keys=True).encode("utf-8")
    staging = Path(tempfile.mkdtemp(prefix=".providers-", dir=path.parent))
    try:
        candidate = staging / path.name
        descriptor = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
        os.replace(candidate, path)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _env_value(environ: Mapping[str, str], variable: str | None) -> str | None:
    if not variable:
        return None
    raw = environ.get(variable, "").strip()
    return raw or None


def _resolve_state(
    spec: HarnessProviderDefinition,
    stored: _StoredProviderEntry | None,
    environ: Mapping[str, str],
) -> _ResolvedProviderState:
    env_url = _env_value(environ, spec.env_base_url_variable)
    env_key = _env_value(environ, spec.env_api_key_variable)
    has_managed = stored is not None and (stored.base_url is not None or stored.api_key is not None)
    managed_api_key = stored.api_key if stored is not None else None

    if has_managed and stored is not None:
        base_url = stored.base_url or env_url or spec.default_base_url
        api_key = managed_api_key if managed_api_key is not None else env_key
        source: ProviderConfigSource = "managed"
    elif env_url is not None or env_key is not None:
        base_url = env_url or spec.default_base_url
        api_key = env_key
        source = "env"
    else:
        base_url = spec.default_base_url
        api_key = None
        source = "none"

    normalized_url = base_url.rstrip("/") if base_url else None
    configured = bool(normalized_url) and (bool(api_key) or not spec.api_key_required)
    if not configured:
        source = "none"
    return _ResolvedProviderState(
        base_url=normalized_url,
        api_key=api_key,
        source=source,
        configured=configured,
        has_managed=has_managed,
        managed_api_key_configured=bool(managed_api_key),
    )


def _status_for(
    spec: HarnessProviderDefinition,
    stored: _StoredProviderEntry | None,
    environ: Mapping[str, str],
) -> HarnessProviderStatus:
    state = _resolve_state(spec, stored, environ)
    return HarnessProviderStatus(
        id=spec.id,
        label=spec.label,
        kind=spec.kind,
        configured=state.configured,
        source=state.source,
        base_url=state.base_url if spec.kind == "local" else None,
        api_key_configured=bool(state.api_key),
        managed_api_key_configured=state.managed_api_key_configured,
        api_key_required=spec.api_key_required,
        base_url_required=spec.base_url_required,
        env_base_url_variable=spec.env_base_url_variable,
        env_api_key_variable=spec.env_api_key_variable,
        has_managed_config=state.has_managed,
    )


def list_provider_statuses(
    config: SandboxConfig, environ: Mapping[str, str]
) -> tuple[HarnessProviderStatus, ...]:
    """Blocking; configuration status of every ``tth-harness`` provider."""
    stored = _read_store(_store_path(config))
    return tuple(
        _status_for(spec, stored.get(spec.id), environ) for spec in HARNESS_PROVIDER_SPECS.values()
    )


def save_provider_config(
    config: SandboxConfig,
    provider_id: str,
    update: HarnessProviderConfigUpdate,
    environ: Mapping[str, str],
) -> HarnessProviderStatus:
    """Blocking; persist a managed configuration for ``provider_id``."""
    spec = _require_spec(provider_id)
    path = _store_path(config)
    if path is None:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            "This TalkToHarnesses host has no managed credential directory configured.",
        )
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (path.parent / "providers.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            entries = _read_store(path)
            existing = entries.get(provider_id)
            if spec.base_url_required:
                base_url = (
                    update.base_url
                    if "base_url" in update.model_fields_set
                    else (existing.base_url if existing else None)
                )
                if not base_url:
                    raise DomainError(
                        ErrorCode.INVALID_STATE,
                        f"A base URL is required for {spec.label}.",
                        details={"provider": provider_id},
                    )
            else:
                base_url = None

            if update.clear_api_key:
                api_key = None
            elif update.api_key is not None:
                api_key = update.api_key
            else:
                api_key = existing.api_key if existing else None

            if spec.api_key_required and not api_key:
                raise DomainError(
                    ErrorCode.INVALID_STATE,
                    f"An API key is required for {spec.label}.",
                    details={"provider": provider_id},
                )

            entries[provider_id] = _StoredProviderEntry(base_url=base_url, api_key=api_key)
            _write_store(path, entries)
            return _status_for(spec, entries[provider_id], environ)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def delete_provider_config(
    config: SandboxConfig,
    provider_id: str,
    environ: Mapping[str, str],
) -> HarnessProviderStatus:
    """Blocking; remove the managed configuration for ``provider_id``."""
    spec = _require_spec(provider_id)
    path = _store_path(config)
    if path is None:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            "This TalkToHarnesses host has no managed credential directory configured.",
        )
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (path.parent / "providers.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            entries = _read_store(path)
            if provider_id in entries:
                entries.pop(provider_id)
                _write_store(path, entries)
            return _status_for(spec, None, environ)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def resolve_provider_upstream(
    config: SandboxConfig,
    provider_id: str,
    environ: Mapping[str, str],
) -> ResolvedProviderUpstream | None:
    """Host-only; resolve the real upstream base URL and API key for ``provider_id``."""
    spec = HARNESS_PROVIDER_SPECS.get(provider_id)
    if spec is None:
        return None
    stored = _read_store(_store_path(config)).get(provider_id)
    state = _resolve_state(spec, stored, environ)
    if not state.configured or state.base_url is None:
        return None
    return ResolvedProviderUpstream(
        spec=spec,
        base_url=state.base_url,
        api_key=state.api_key,
    )


def configured_provider_descriptors(
    config: SandboxConfig, environ: Mapping[str, str]
) -> list[dict[str, str]]:
    """Safe, secret-free metadata for configured providers (served to ``tth-harness``)."""
    stored = _read_store(_store_path(config))
    return [
        {"id": spec.id, "label": spec.label, "kind": spec.kind}
        for spec in HARNESS_PROVIDER_SPECS.values()
        if _resolve_state(spec, stored.get(spec.id), environ).configured
    ]


class HostProviderConfigs:
    """Async adapter implementing :class:`ProviderConfigs` on a TalkToHarnesses host."""

    def __init__(self, config: SandboxConfig) -> None:
        self._config = config

    async def list(self) -> tuple[HarnessProviderStatus, ...]:
        return await asyncio.to_thread(list_provider_statuses, self._config, dict(os.environ))

    async def save(
        self, provider: str, update: HarnessProviderConfigUpdate
    ) -> HarnessProviderStatus:
        return await asyncio.to_thread(
            save_provider_config, self._config, provider, update, dict(os.environ)
        )

    async def delete(self, provider: str) -> HarnessProviderStatus:
        return await asyncio.to_thread(
            delete_provider_config, self._config, provider, dict(os.environ)
        )
