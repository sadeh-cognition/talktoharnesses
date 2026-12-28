"""Each kind's provider credential, found the way a sandbox preparation finds it.

Reads the host's configuration and login files and starts no container. A
status carries the fix a failed preparation would name, without waiting for
one to fail.
"""

from __future__ import annotations

from collections.abc import Mapping

from tth_types.credentials import (
    CredentialReason,
    CredentialSource,
    CredentialState,
    CredentialStatus,
)
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.public_messages import public_message

from talktoharnesses.remote.provider_configs import list_provider_statuses
from talktoharnesses.remote.sandbox import SandboxConfig
from talktoharnesses.remote.sandbox_auth import (
    AUTH_FILE_DEFAULTS,
    unsandboxed_credential_environ,
)

__all__ = ["credential_statuses"]


def credential_statuses(
    config: SandboxConfig,
    environ: Mapping[str, str],
    *,
    ignore_sandbox_auth_overrides: bool = False,
) -> tuple[CredentialStatus, ...]:
    """Blocking; every kind's credential under ``environ``, in
    :class:`HarnessKind` order (``HOME`` there locates the default logins)."""
    if ignore_sandbox_auth_overrides:
        native_environ: Mapping[str, str] = unsandboxed_credential_environ(environ)
        native_config = config.model_copy(update={"auth_files": {}, "login_dir": None})
    else:
        native_config, native_environ = config, environ
    return tuple(
        _harness_provider_status(config, environ)
        if kind is HarnessKind.HARNESS
        else _status(native_config, kind, native_environ)
        for kind in HarnessKind
    )


def _status(
    config: SandboxConfig, kind: HarnessKind, environ: Mapping[str, str]
) -> CredentialStatus:
    credentials = config.host_credentials(kind, environ)
    spec = AUTH_FILE_DEFAULTS[kind]
    managed = config.managed_logins()
    has_managed_login = managed is not None and managed.exists(kind)
    state: CredentialState
    reason: CredentialReason | None = None
    source: CredentialSource | None
    message: str | None = None
    resolved = credentials.resolved_auth_file
    try:
        credentials.admit(seed="")
        if resolved is None and not credentials.api_keys:
            # Optional credentials allow start, but still report having no login.
            raise credentials.missing()
    except DomainError as problem:
        reason = problem.details["reason"]
        message = public_message(problem.code, details=problem.details)
        if problem.code == ErrorCode.CREDENTIAL_PROXY_UNSUPPORTED:
            state, source = "unknown", problem.details["source"]
        elif reason == "credential_expired" and resolved is not None:
            state, source = "unknown", resolved.source
        else:
            state, source = "unauthenticated", None
    else:
        state = "authenticated"
        source = "api_key" if credentials.api_keys else resolved.source if resolved else None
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
