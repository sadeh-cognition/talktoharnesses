"""Native authentication file locations and seeding of virtual credentials.

Only gateway-created handles belong in a managed sandbox home. The gateway
reads and refreshes the original host file outside that sandbox.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from tth_types.credentials import CredentialSource
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.public_messages import public_message

from talktoharnesses.gateway.credentials import (
    CredentialVault,
    ExpiredLogin,
    MissingLogin,
    UnsupportedApiKey,
)
from talktoharnesses.remote import docker_ops
from talktoharnesses.remote.local_environment import env_get
from talktoharnesses.remote.sandbox_specs import HARNESS_SANDBOX_SPECS, AuthFileSpec

logger = logging.getLogger(__name__)

AuthFileSource = Literal["configured_file", "managed_login", "host_login"]


@dataclass(frozen=True, slots=True)
class ResolvedAuthFile:
    """A resolved host credential file together with where it came from."""

    path: str
    source: AuthFileSource


AUTH_FILE_DEFAULTS: dict[HarnessKind, AuthFileSpec] = {
    kind: spec.auth_file
    for kind, spec in HARNESS_SANDBOX_SPECS.items()
    if spec.auth_file is not None
}

_SANDBOX_AUTH_FILE_VARS = frozenset(
    spec.environment_variable for spec in AUTH_FILE_DEFAULTS.values()
)
_SANDBOX_AUTH_FILE_VARS_UPPER = frozenset(name.upper() for name in _SANDBOX_AUTH_FILE_VARS)


def _windows_home(environ: Mapping[str, str]) -> str:
    """Resolve the Windows home directory from ``environ`` using CPython
    ``ntpath.expanduser("~")`` precedence before falling back to ``Path.home()``.
    """
    userprofile = env_get(environ, "USERPROFILE")
    if userprofile and userprofile.strip():
        return userprofile
    homepath = env_get(environ, "HOMEPATH")
    if homepath and homepath.strip():
        homedrive = env_get(environ, "HOMEDRIVE") or ""
        return f"{homedrive}{homepath}"
    home = env_get(environ, "HOME")
    if home and home.strip():
        return home
    return str(Path.home())


def unsandboxed_credential_environ(environ: Mapping[str, str]) -> dict[str, str]:
    """Normalize ``environ`` for unsandboxed host credentials.

    Strips Docker-only ``TTH_SANDBOX_<KIND>_AUTH_FILE`` overrides and
    normalizes ``HOME`` on Windows (following ``USERPROFILE``,
    ``HOMEDRIVE``+``HOMEPATH``, ``HOME``, then ``Path.home()``) or when blank
    so local CLIs match.
    """
    if sys.platform == "win32":
        normalized = {
            name: value
            for name, value in environ.items()
            if name.upper() not in _SANDBOX_AUTH_FILE_VARS_UPPER
        }
        resolved_home = _windows_home(normalized)
        for key in [name for name in normalized if name.upper() == "HOME"]:
            del normalized[key]
        normalized["HOME"] = resolved_home
        return normalized

    normalized = {
        name: value for name, value in environ.items() if name not in _SANDBOX_AUTH_FILE_VARS
    }
    home = env_get(normalized, "HOME")
    if not (home and home.strip()):
        normalized["HOME"] = str(Path.home())
    return normalized


def auth_file_from_env(env: Mapping[str, str], spec: AuthFileSpec) -> str | None:
    """Resolve a kind's host auth file: explicit env var, else the $HOME default.

    An explicit path is kept even when the file is missing, so the kind fails
    with ``auth_file_missing`` (see :meth:`HostCredentials.problem`) instead of
    quietly falling back to an API key.
    """
    if spec.environment_variable in env:
        explicit = env.get(spec.environment_variable) or None
        if explicit is not None and not Path(explicit).is_file():
            logger.warning(
                "%s points at %s, which does not exist; sandboxes of that kind will not start",
                spec.environment_variable,
                explicit,
            )
        return explicit
    default = default_auth_file(env, spec)
    return str(default) if default is not None and default.is_file() else None


def default_auth_file(env: Mapping[str, str], spec: AuthFileSpec) -> Path | None:
    """Where the kind's native login lives under ``$HOME``, whether or not it exists."""
    home = env.get("HOME")
    return Path(home) / spec.default_relative_path if home else None


_AdmissionFailure = (
    tuple[Literal["auth_file_missing", "credential_missing"], None]
    | tuple[Literal["credential_expired", "unsupported_login"], CredentialSource]
)


class CredentialAdmissionError(DomainError):
    """Why admission failed and which credential, if any, was rejected."""

    def __init__(
        self,
        code: ErrorCode,
        *,
        failure: _AdmissionFailure,
        details: Mapping[str, Any],
        path: str | None = None,
    ) -> None:
        reason, source = failure
        self.reason = reason
        self.source = source
        error_details = {**details, "reason": reason}
        if source is not None:
            error_details["source"] = source
        self.public_message = public_message(code, details=error_details)
        message = f"{self.public_message} ({path})" if path is not None else self.public_message
        super().__init__(code, message, details=error_details)


@dataclass(frozen=True)
class HostCredentials:
    """Where one kind's sandboxes find their provider credential on this host."""

    kind: HarnessKind
    # The native login file together with its provenance, if resolved.
    resolved_auth_file: ResolvedAuthFile | None
    # The passthrough API key variables set to a non-blank value.
    api_keys: dict[str, str]
    # Every variable that would count as an API key for the kind.
    api_key_variables: tuple[str, ...]
    # Where the native login would be under $HOME, whether or not it exists.
    default_auth_file: Path | None
    # The operator lets the kind start without any credential.
    optional: bool = False
    # False for kinds whose provider credentials stay behind a host relay rather
    # than entering the sandbox via a native login file or passthrough API key.
    uses_native_credentials: bool = True

    @property
    def auth_file(self) -> str | None:
        return self.resolved_auth_file.path if self.resolved_auth_file is not None else None

    @property
    def source(self) -> CredentialSource | None:
        if self.api_keys:
            return "api_key"
        return self.resolved_auth_file.source if self.resolved_auth_file else None

    def problem(self) -> CredentialAdmissionError | None:
        """Check credential presence without reading the login file.

        A configured login file must exist even when an API key is set, or
        when the credential is optional: a path that is gone is reported, never
        quietly replaced by the key or by nothing.
        """
        if not self.uses_native_credentials:
            return None
        spec = AUTH_FILE_DEFAULTS.get(self.kind)
        if self.auth_file is not None:
            if Path(self.auth_file).is_file():
                return None
            return CredentialAdmissionError(
                ErrorCode.SANDBOX_UNAVAILABLE,
                failure=("auth_file_missing", None),
                details={
                    "kind": self.kind.value,
                    "path": self.auth_file,
                    "variable": spec.environment_variable if spec is not None else None,
                },
                path=self.auth_file,
            )
        if self.api_keys or self.optional:
            return None
        return self.missing()

    def admit(self, *, seed: str) -> tuple[dict[str, str], Any | None]:
        """Check the host credential and produce the virtual sandbox inputs."""
        if (problem := self.problem()) is not None:
            raise problem
        resolved = self.resolved_auth_file
        if resolved is None and not self.api_keys:
            return {}, None
        vault = CredentialVault(
            kind=self.kind,
            seed=seed,
            auth_file=Path(resolved.path) if resolved else None,
            api_keys=self.api_keys,
        )
        source: CredentialSource = resolved.source if resolved is not None else "api_key"
        try:
            return vault.admit()
        except ExpiredLogin as exc:
            raise self._credential_problem(("credential_expired", source)) from exc
        except MissingLogin as exc:
            raise self.missing() from exc
        except UnsupportedApiKey as exc:
            raise self._unsupported("api_key") from exc
        except (OSError, ValueError) as exc:
            raise self._unsupported(source) from exc

    @staticmethod
    def _unsupported(source: CredentialSource) -> CredentialAdmissionError:
        return CredentialAdmissionError(
            ErrorCode.CREDENTIAL_PROXY_UNSUPPORTED,
            failure=("unsupported_login", source),
            details={},
        )

    def _credential_problem(self, failure: _AdmissionFailure) -> CredentialAdmissionError:
        spec = AUTH_FILE_DEFAULTS.get(self.kind)
        default = str(self.default_auth_file) if self.default_auth_file is not None else None
        return CredentialAdmissionError(
            ErrorCode.SANDBOX_UNAVAILABLE,
            failure=failure,
            details={
                "kind": self.kind.value,
                "login": (
                    spec.default_relative_path.as_posix()
                    if spec is not None and default is not None
                    else None
                ),
                "auth_file_variable": spec.environment_variable if spec is not None else None,
                "api_key_variables": list(self.api_key_variables),
            },
            path=self.auth_file or default,
        )

    def missing(self) -> CredentialAdmissionError:
        """Name the remedies when no login is available, even if a file exists."""
        return self._credential_problem(("credential_missing", None))


def configured_auth_files(env: Mapping[str, str]) -> dict[HarnessKind, str]:
    """Every kind whose ``TTH_SANDBOX_<KIND>_AUTH_FILE`` names a file under ``env``;
    default logins are left to :func:`auth_file_from_env` on use."""
    auth_files: dict[HarnessKind, str] = {}
    for kind, spec in AUTH_FILE_DEFAULTS.items():
        if spec.environment_variable in env and (auth_file := auth_file_from_env(env, spec)):
            auth_files[kind] = auth_file
    return auth_files


AuthSignature = tuple[str, int, int]


def auth_signature(auth_file: str | None) -> AuthSignature | None:
    """Cheap change detector: (path, mtime_ns, size); (-1, -1) when unreadable."""
    if auth_file is None:
        return None
    path = Path(auth_file)
    try:
        stat = path.stat()
    except OSError:
        return str(path), -1, -1
    return str(path), stat.st_mtime_ns, stat.st_size


def seed_auth_file(
    client: Any,
    mount_type: Any,
    *,
    kind: HarnessKind,
    auth_file: str,
    image: str,
    home_volume: str,
    daemon_source: str,
) -> None:
    """Copy a virtual authentication document into the sandbox home volume.

    The seeding container runs the split image with networking disabled and
    every capability dropped; the host file is bind-mounted read-only and
    copied to the kind's target directory with mode 0600. ``daemon_source``
    is where the Docker daemon finds ``auth_file``, which differs from the
    proxy's path when the proxy runs in a container (see
    :mod:`talktoharnesses.remote.host_paths`).
    """
    source = Path(auth_file)
    if not source.is_file():
        raise DomainError(
            ErrorCode.SANDBOX_UNAVAILABLE,
            f"{kind.value.title()} auth file was not found",
            details={"kind": kind.value, "reason": "auth_file_missing", "path": str(source)},
        )
    spec = AUTH_FILE_DEFAULTS.get(kind)
    if spec is None:
        raise DomainError(
            ErrorCode.SANDBOX_UNAVAILABLE,
            f"{kind.value} does not use a native sandbox auth file",
            details={"kind": kind.value},
        )
    seed_path = f"/seed/{spec.target_filename}"
    docker_ops.run_home_seeder(
        client,
        mount_type,
        image=image,
        home_volume=home_volume,
        command=[
            "python",
            "-c",
            (
                "from pathlib import Path; import shutil; "
                f"target = Path({spec.target_directory!r}); "
                "target.mkdir(parents=True, exist_ok=True); "
                f"shutil.copy2({seed_path!r}, target / {spec.target_filename!r}); "
                f"(target / {spec.target_filename!r}).chmod(0o600)"
            ),
        ],
        extra_mounts=[
            mount_type(target=seed_path, source=daemon_source, type="bind", read_only=True)
        ],
    )
