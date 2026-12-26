"""Each kind's provider credential, found the way a sandbox preparation finds it.

Reads the host's configuration and login files and starts no container. A
status carries the fix a failed preparation would name, without waiting for
one to fail.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from tth_types.credentials import (
    CredentialReason,
    CredentialSource,
    CredentialStatus,
)
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError, public_message

from talktoharnesses.gateway.credentials import CredentialVault, MissingLogin
from talktoharnesses.remote.provider_configs import list_provider_statuses
from talktoharnesses.remote.sandbox import SandboxConfig
from talktoharnesses.remote.sandbox_auth import AUTH_FILE_DEFAULTS, HostCredentials

__all__ = ["credential_statuses"]

_SANDBOX_AUTH_FILE_VARS = frozenset(
    spec.environment_variable for spec in AUTH_FILE_DEFAULTS.values()
)
_SANDBOX_AUTH_FILE_VARS_UPPER = frozenset(name.upper() for name in _SANDBOX_AUTH_FILE_VARS)


@dataclass(frozen=True, slots=True)
class _Authenticated:
    source: CredentialSource


@dataclass(frozen=True, slots=True)
class _Unauthenticated:
    problem: DomainError


@dataclass(frozen=True, slots=True)
class _Unsupported:
    source: CredentialSource


_CredentialOutcome = _Authenticated | _Unauthenticated | _Unsupported


def _without_sandbox_auth_overrides(environ: Mapping[str, str]) -> dict[str, str]:
    if sys.platform == "win32":
        return {
            name: value
            for name, value in environ.items()
            if name.upper() not in _SANDBOX_AUTH_FILE_VARS_UPPER
        }
    return {name: value for name, value in environ.items() if name not in _SANDBOX_AUTH_FILE_VARS}


def credential_statuses(
    config: SandboxConfig,
    environ: Mapping[str, str],
    *,
    provider_config: SandboxConfig | None = None,
    ignore_sandbox_auth_overrides: bool = False,
) -> tuple[CredentialStatus, ...]:
    """Blocking; every kind's credential under ``environ``, in
    :class:`HarnessKind` order (``HOME`` there locates the default logins)."""
    native_environ = (
        _without_sandbox_auth_overrides(environ) if ignore_sandbox_auth_overrides else environ
    )
    native_config = (
        config.model_copy(update={"auth_files": {}, "login_dir": None})
        if ignore_sandbox_auth_overrides
        else config
    )
    effective_provider_config = provider_config if provider_config is not None else config
    return tuple(
        _harness_provider_status(effective_provider_config, environ)
        if kind is HarnessKind.HARNESS
        else _status(native_config, kind, native_environ)
        for kind in HarnessKind
    )


def _evaluate(kind: HarnessKind, credentials: HostCredentials) -> _CredentialOutcome:
    problem = credentials.problem()
    if problem is not None:
        return _Unauthenticated(problem)
    resolved = credentials.resolved_auth_file
    if resolved is None and not credentials.api_keys:
        # A kind that may start without a credential still reports having none.
        return _Unauthenticated(credentials.missing())
    if credentials.api_keys:
        try:
            _read_api_keys(kind, credentials.api_keys)
        except ValueError:
            return _Unsupported("api_key")
    if resolved is not None:
        try:
            _read(kind, credentials)
        except MissingLogin:
            return _Unauthenticated(credentials.missing())
        except (OSError, ValueError):
            return _Unsupported(resolved.source)
        return _Authenticated("api_key" if credentials.api_keys else resolved.source)
    return _Authenticated("api_key")


def _status(
    config: SandboxConfig, kind: HarnessKind, environ: Mapping[str, str]
) -> CredentialStatus:
    credentials = config.host_credentials(kind, environ)
    spec = AUTH_FILE_DEFAULTS[kind]
    managed = config.managed_logins()
    has_managed_login = managed is not None and managed.exists(kind)
    outcome = _evaluate(kind, credentials)
    match outcome:
        case _Authenticated(source=source):
            state = "authenticated"
            reason: CredentialReason | None = None
            message: str | None = None
        case _Unsupported(source=source):
            state = "unknown"
            reason = "unsupported_login"
            message = public_message(ErrorCode.CREDENTIAL_PROXY_UNSUPPORTED)
        case _Unauthenticated(problem=problem):
            state = "unauthenticated"
            source = None
            reason = _reason(problem)
            message = public_message(problem.code, details=problem.details)
    return CredentialStatus(
        kind=kind,
        state=state,
        source=source,
        required=not credentials.optional,
        reason=reason,
        message=message,
        login_file=spec.default_relative_path.as_posix(),
        api_key_variables=credentials.api_key_variables,
        can_sign_in=config.managed_logins_for(kind, environ) is not None,
        has_managed_login=has_managed_login,
    )


def _read_api_keys(kind: HarnessKind, api_keys: dict[str, str]) -> None:
    """Validate API key environment variables in memory without touching disk."""
    CredentialVault(kind=kind, seed="", auth_file=None, api_keys=api_keys).snapshot()


def _read(kind: HarnessKind, credentials: HostCredentials) -> None:
    """Read the credential as a sandbox's gateway would, and keep nothing of it.

    Raises :class:`MissingLogin` for a login file without a login of the kind,
    and :class:`OSError` or :class:`ValueError` (an unreadable file, or the
    gateway's ``UnsupportedCredential``) for one the gateway cannot use.
    """
    CredentialVault(
        kind=kind,
        seed="",
        auth_file=Path(credentials.auth_file) if credentials.auth_file else None,
        api_keys=credentials.api_keys,
    ).snapshot()


def _harness_provider_status(config: SandboxConfig, environ: Mapping[str, str]) -> CredentialStatus:
    """Blocking; ``tth-harness`` counts as signed in once any provider is configured."""
    providers = list_provider_statuses(config, environ)
    configured = [item for item in providers if item.configured]
    env_vars = tuple(
        var
        for item in providers
        for var in (item.env_base_url_variable, item.env_api_key_variable)
        if var is not None
    )
    if configured:
        source: CredentialSource = (
            "managed_login" if any(item.source == "managed" for item in configured) else "api_key"
        )
        return CredentialStatus(
            kind=HarnessKind.HARNESS,
            state="authenticated",
            source=source,
            required=False,
            reason=None,
            message=None,
            login_file="",
            api_key_variables=env_vars,
            can_sign_in=False,
            has_managed_login=False,
        )
    return CredentialStatus(
        kind=HarnessKind.HARNESS,
        state="unauthenticated",
        source=None,
        required=False,
        reason="credential_missing",
        message=(
            "Configure a provider (such as llama.cpp or a cloud API key) "
            "in Settings to use tth-harness."
        ),
        login_file="",
        api_key_variables=env_vars,
        can_sign_in=False,
        has_managed_login=False,
    )


def _reason(problem: DomainError) -> CredentialReason:
    if problem.details.get("reason") == "auth_file_missing":
        return "auth_file_missing"
    return "credential_missing"
