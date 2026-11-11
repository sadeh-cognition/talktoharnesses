"""Native authentication file locations and seeding of virtual credentials.

Only gateway-created handles belong in a managed sandbox home. The gateway
reads and refreshes the original host file outside that sandbox.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError, public_message

from talktoharnesses.remote import docker_ops

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuthFileSpec:
    """Where a kind's credential file lives on the host and in the container."""

    environment_variable: str
    default_relative_path: Path
    target_directory: str
    target_filename: str = "auth.json"


AUTH_FILE_DEFAULTS: dict[HarnessKind, AuthFileSpec] = {
    HarnessKind.MUSE: AuthFileSpec(
        "TTH_SANDBOX_MUSE_AUTH_FILE",
        Path(".config/muse/auth.json"),
        "/home/agent/.config/muse",
    ),
    HarnessKind.GROK: AuthFileSpec(
        "TTH_SANDBOX_GROK_AUTH_FILE",
        Path(".grok/auth.json"),
        "/home/agent/.grok",
    ),
    HarnessKind.CURSOR: AuthFileSpec(
        "TTH_SANDBOX_CURSOR_AUTH_FILE",
        Path(".config/cursor/auth.json"),
        "/home/agent/.config/cursor",
    ),
    HarnessKind.CODEX: AuthFileSpec(
        "TTH_SANDBOX_CODEX_AUTH_FILE",
        Path(".codex/auth.json"),
        "/home/agent/.codex",
    ),
    HarnessKind.CLAUDE: AuthFileSpec(
        "TTH_SANDBOX_CLAUDE_AUTH_FILE",
        Path(".claude/.credentials.json"),
        "/home/agent/.claude",
        target_filename=".credentials.json",
    ),
    HarnessKind.OPENCODE: AuthFileSpec(
        "TTH_SANDBOX_OPENCODE_AUTH_FILE",
        Path(".local/share/opencode/auth.json"),
        "/home/agent/.local/share/opencode",
    ),
    # Prime Agent 0.10 reads its prime-inference key from its own login, never
    # the Prime CLI's ~/.prime/config.json; `prime-agent` /login writes it.
    HarnessKind.PRIME_AGENT: AuthFileSpec(
        "TTH_SANDBOX_PRIME_AGENT_AUTH_FILE",
        Path(".prime/agent/auth.json"),
        "/home/agent/.prime/agent",
    ),
    # agy's Google login (`agy` then "Log in with Google"); agy acp signs in
    # from it silently, and refreshes it through the gateway.
    HarnessKind.ANTIGRAVITY: AuthFileSpec(
        "TTH_SANDBOX_ANTIGRAVITY_AUTH_FILE",
        Path(".gemini/antigravity-cli/antigravity-oauth-token"),
        "/home/agent/.gemini/antigravity-cli",
        target_filename="antigravity-oauth-token",
    ),
}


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


def _credential_error(details: dict[str, Any], path: str | None) -> DomainError:
    """A credential failure whose message is its public one, so the host log
    and API clients name the same fixes (rendered by :func:`public_message`).
    Only the host log adds the absolute ``path``."""
    message = public_message(ErrorCode.SANDBOX_UNAVAILABLE, details=details)
    return DomainError(
        ErrorCode.SANDBOX_UNAVAILABLE,
        f"{message} ({path})" if path is not None else message,
        details=details,
    )


@dataclass(frozen=True)
class HostCredentials:
    """Where one kind's sandboxes find their provider credential on this host."""

    kind: HarnessKind
    # The native login file: set explicitly, or found under $HOME.
    auth_file: str | None
    # The passthrough API key variables set to a non-blank value.
    api_keys: dict[str, str]
    # Every variable that would count as an API key for the kind.
    api_key_variables: tuple[str, ...]
    # Where the native login would be under $HOME, whether or not it exists.
    default_auth_file: Path | None
    # The operator lets the kind start without any credential.
    optional: bool = False

    def problem(self) -> DomainError | None:
        """Why the kind's sandboxes cannot start on this host, or ``None``.

        A configured login file must exist even when an API key is set, or
        when the credential is optional: a path that is gone is reported, never
        quietly replaced by the key or by nothing.
        """
        spec = AUTH_FILE_DEFAULTS[self.kind]
        if self.auth_file is not None:
            if Path(self.auth_file).is_file():
                return None
            return _credential_error(
                {
                    "kind": self.kind.value,
                    "reason": "auth_file_missing",
                    "path": self.auth_file,
                    "variable": spec.environment_variable,
                },
                self.auth_file,
            )
        if self.api_keys or self.optional:
            return None
        return self.missing()

    def missing(self) -> DomainError:
        """The kind has no credential here: names the login to create and the
        variables to set. Also the answer for a login file that is there but
        holds no login of the kind, which only reading it finds out."""
        spec = AUTH_FILE_DEFAULTS[self.kind]
        default = str(self.default_auth_file) if self.default_auth_file is not None else None
        return _credential_error(
            {
                "kind": self.kind.value,
                "reason": "credential_missing",
                "auth_file": default,
                "login": (spec.default_relative_path.as_posix() if default is not None else None),
                "auth_file_variable": spec.environment_variable,
                "api_key_variables": list(self.api_key_variables),
            },
            self.auth_file or default,
        )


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
    spec = AUTH_FILE_DEFAULTS[kind]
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
