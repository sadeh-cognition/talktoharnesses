"""Each kind's provider credential, found the way a sandbox preparation finds it.

Reads the host's configuration and login files and starts no container. A
status carries the fix a failed preparation would name, without waiting for
one to fail.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from tth_types.credentials import (
    CredentialReason,
    CredentialSource,
    CredentialState,
    CredentialStatus,
)
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError, public_message

from talktoharnesses.gateway.credentials import CredentialVault, MissingLogin
from talktoharnesses.remote.sandbox import SandboxConfig
from talktoharnesses.remote.sandbox_auth import AUTH_FILE_DEFAULTS, HostCredentials

__all__ = ["credential_statuses"]


def credential_statuses(
    config: SandboxConfig, environ: Mapping[str, str]
) -> tuple[CredentialStatus, ...]:
    """Blocking; every kind's credential under ``environ``, in
    :class:`HarnessKind` order (``HOME`` there locates the default logins)."""
    return tuple(_status(config, kind, environ) for kind in HarnessKind)


def _status(
    config: SandboxConfig, kind: HarnessKind, environ: Mapping[str, str]
) -> CredentialStatus:
    credentials = config.host_credentials(kind, environ)
    spec = AUTH_FILE_DEFAULTS[kind]
    configured = config.login_file_configured(kind, environ)
    managed = config.managed_logins()
    has_managed_login = managed is not None and managed.exists(kind)
    file_source: CredentialSource = "host_login"
    if configured:
        file_source = "configured_file"
    elif managed is not None and credentials.auth_file == str(managed.file(kind)):
        file_source = "managed_login"
    source: CredentialSource | None = None
    unsupported = False
    problem = credentials.problem()
    if problem is None and not credentials.auth_file and not credentials.api_keys:
        # A kind that may start without a credential still reports having none.
        problem = credentials.missing()
    elif problem is None:
        try:
            if credentials.api_keys:
                _read_api_keys(kind, credentials.api_keys)
        except ValueError:
            unsupported = True
            source = "api_key"
        else:
            if credentials.auth_file:
                try:
                    _read(kind, credentials)
                except MissingLogin:
                    problem = credentials.missing()
                except (OSError, ValueError):
                    unsupported = True
                    source = file_source
                else:
                    source = "api_key" if credentials.api_keys else file_source
            else:
                source = "api_key"
    state: CredentialState = "authenticated" if source else "unauthenticated"
    reason: CredentialReason | None = None
    message: str | None = None
    if unsupported:
        state = "unknown"
        reason = "unsupported_login"
        message = public_message(ErrorCode.CREDENTIAL_PROXY_UNSUPPORTED)
    elif problem is not None:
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


def _reason(problem: DomainError) -> CredentialReason:
    if problem.details.get("reason") == "auth_file_missing":
        return "auth_file_missing"
    return "credential_missing"
