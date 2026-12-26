"""Domain error type with stable error codes."""

from __future__ import annotations

import errno
import re
from collections.abc import Mapping
from typing import Any, Final, cast

from tth_types.enums import ErrorCode

# Short generic messages for diagnostic/HTTP sinks. Never echo provider- or
# request-controlled DomainError.message text through these surfaces.
_PUBLIC_MESSAGES: Final[dict[ErrorCode, str]] = {
    ErrorCode.SANDBOX_POLICY_REQUIRED: "Select a project sandbox policy before starting a harness.",
    ErrorCode.SANDBOX_POLICY_DENIED: "The project sandbox policy does not permit this operation.",
    ErrorCode.CREDENTIAL_PROXY_UNSUPPORTED: (
        "This provider login cannot be proxied safely. Configure a supported host login; "
        "credentials will not be copied into the sandbox."
    ),
    ErrorCode.PERSISTENCE_REQUIRED: "persistence required",
    ErrorCode.CONVERSATION_BUSY: "conversation busy",
    ErrorCode.MODE_CHANGE_WHILE_ACTIVE: "mode change while active",
    ErrorCode.UNSUPPORTED_NATIVE_EVENT: "unsupported native event",
    ErrorCode.PROTOCOL_ERROR: "protocol error",
    ErrorCode.PROVIDER_INCOMPATIBLE: "provider incompatible",
    ErrorCode.WORKING_DIRECTORY_NOT_FOUND: "working directory not found",
    ErrorCode.WORKSPACE_ROOT_NOT_FOUND: "workspace root not found",
    ErrorCode.INVALID_EXECUTABLE: "invalid executable",
    ErrorCode.EXECUTABLE_OWNER_MISMATCH: "executable owner mismatch",
    ErrorCode.RUNTIME_TIMEOUT: "runtime timeout",
    ErrorCode.RUNTIME_START_FAILED: (
        "harness runtime failed to start; check TalkToHarnesses server logs"
    ),
    ErrorCode.INVALID_STATE: "invalid state",
    ErrorCode.INTERACTION_ALREADY_RESOLVED: "interaction already resolved",
    ErrorCode.QUEUED_PROMPT_NOT_EDITABLE: "queued prompt not editable",
    ErrorCode.UNKNOWN_HARNESS_KIND: "unknown harness kind",
    ErrorCode.DUPLICATE_REGISTRATION: "duplicate registration",
    ErrorCode.HARNESS_NOT_REGISTERED: "harness not registered",
    ErrorCode.SANDBOX_PREPARING: "harness sandbox is being prepared; retry shortly",
    ErrorCode.SANDBOX_UNAVAILABLE: "harness sandbox unavailable",
    ErrorCode.SANDBOX_PATH_NOT_MOUNTED: (
        "path is not mounted into the harness sandbox; working directories and "
        "workspace roots must live under a mounted host root"
    ),
    ErrorCode.WORKSPACE_SETUP_FAILED: "workspace setup (.tth/setup.sh) failed",
    ErrorCode.NO_ACTIVE_TURN: "no active turn",
    ErrorCode.NO_QUEUED_PROMPT: "no queued prompt",
    ErrorCode.IDEMPOTENCY_CONFLICT: "idempotency conflict",
    ErrorCode.HARNESS_IN_USE: "harness in use",
    ErrorCode.OPTIMISTIC_CONFLICT: "optimistic conflict",
    ErrorCode.STALE_OWNER: "stale owner",
    ErrorCode.WORKER_LEASE_UNAVAILABLE: "worker lease unavailable",
    ErrorCode.WORKER_UNAVAILABLE: "command worker unavailable",
    ErrorCode.INVALID_CURSOR: "invalid cursor",
    ErrorCode.INVALID_SEARCH_QUERY: "invalid search query",
    ErrorCode.NOT_FOUND: "not found",
    ErrorCode.PERMISSION_DENIED: "permission denied",
    ErrorCode.LOGIN_IN_PROGRESS: "a sign-in of this harness kind is already running",
}

_DEFAULT_PUBLIC_MESSAGE: Final = "conflict"
_SAFE_VERSION_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .()_\[\]\-]{0,127}$")
# Operator-set values a credential or executable message may name.
_SAFE_KIND = re.compile(r"[a-z][a-z_]{0,31}")
_SAFE_VARIABLE = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
_SAFE_EXECUTABLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SAFE_PLATFORM = re.compile(r"[a-z0-9_.-]{1,32}")
_SAFE_HARNESS_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")
# A login file relative to $HOME; clients never see the host's absolute paths.
_SAFE_LOGIN = re.compile(
    r"[A-Za-z0-9._][A-Za-z0-9._-]{0,63}(/[A-Za-z0-9._][A-Za-z0-9._-]{0,63}){0,7}"
)

# Fixed vocabulary for sandbox failures; details["reason"] values outside this
# table fall back to the generic sandbox_unavailable message.
_SANDBOX_UNAVAILABLE_REASONS: Final[dict[str, str]] = {
    "docker_unavailable": "Docker is not reachable on the TalkToHarnesses host",
    "image_build_failed": ("sandbox image build failed; check TalkToHarnesses server logs"),
    "custom_image_build_failed": (
        "the sandbox policy's image instructions failed to build; check TalkToHarnesses server logs"
    ),
    "image_outdated": (
        "sandbox image predates the project command guard; rebuild it with deploy/build-splits.sh"
    ),
    "gateway_outdated": (
        "the sandbox gateway image predates a feature this sandbox needs; "
        "rebuild it with deploy/build-splits.sh"
    ),
    "build_context_missing": (
        "sandbox image is missing and no build context is available; "
        "build it with deploy/build-splits.sh"
    ),
    "auth_file_missing": (
        "provider credential file for this harness was not found on the TalkToHarnesses host"
    ),
    "credential_missing": (
        "no provider credential is configured for this harness on the TalkToHarnesses host"
    ),
    "path_on_volume": (
        "a path the sandbox needs is on a Docker named volume of the TalkToHarnesses "
        "container; mount a host directory there instead"
    ),
    "path_not_bind_mounted": (
        "a path the sandbox needs is under no bind mount of the TalkToHarnesses "
        "container; mount a host directory there"
    ),
    "gateway_network_missing": (
        "the Docker network named by TTH_GATEWAY_NETWORK does not exist on the TalkToHarnesses host"
    ),
    "health_timeout": "sandbox container did not become healthy",
    "port_conflict": "sandbox port is already in use on the TalkToHarnesses host",
    "container_start_failed": (
        "sandbox container failed to start; check TalkToHarnesses server logs"
    ),
    "network_pool_exhausted": (
        "sandbox could not start: Docker has no free network address ranges; "
        "remove idle sandboxes or widen Docker's default-address-pools"
    ),
    "process_limit_reached": (
        "the harness sandbox could not start another process or thread: too many "
        "sessions run in it at once for its pids limit; retry when fewer are running"
    ),
}

# Fixed vocabulary for repo-declared workspace setup failures; the script's
# own output never reaches these messages.
_WORKSPACE_SETUP_REASONS: Final[dict[str, str]] = {
    "exit_status": "workspace setup script (.tth/setup.sh) exited with an error",
    "timeout": "workspace setup script (.tth/setup.sh) timed out",
    "lock_timeout": (
        "workspace setup is already running for this working directory; retry shortly"
    ),
    "runner_error": (
        "workspace setup could not be executed in the sandbox; check TalkToHarnesses server logs"
    ),
}


def public_message(code: ErrorCode, *, details: Mapping[str, Any] | None = None) -> str:
    """Return a short generic message for a stable error code."""
    if code is ErrorCode.INVALID_EXECUTABLE:
        executable_message = _invalid_executable_message(details)
        if executable_message is not None:
            return executable_message
    if code is ErrorCode.PROVIDER_INCOMPATIBLE:
        if details is not None and details.get("reason") in (
            "authentication_required",
            "authentication_failed",
        ):
            return "harness authentication failed; refresh the provider credentials on the TTH host"
        version_message = _version_mismatch_message(details)
        if version_message is not None:
            return version_message
        platform_message = _platform_mismatch_message(details)
        if platform_message is not None:
            return platform_message
        floor_message = _floor_mismatch_message(details)
        if floor_message is not None:
            return floor_message
    if code is ErrorCode.SANDBOX_UNAVAILABLE:
        credential_message = _credential_message(details)
        if credential_message is not None:
            return credential_message
        reason_message = _reason_message(_SANDBOX_UNAVAILABLE_REASONS, details)
        if reason_message is not None:
            return reason_message
    if code is ErrorCode.WORKSPACE_SETUP_FAILED:
        reason_message = _reason_message(_WORKSPACE_SETUP_REASONS, details)
        if reason_message is not None:
            return reason_message
    return _PUBLIC_MESSAGES.get(code, _DEFAULT_PUBLIC_MESSAGE)


def _safe(pattern: re.Pattern[str], value: object) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _credential_message(details: Mapping[str, Any] | None) -> str | None:
    """Name the host-side fix for a missing credential, from operator-set values only.

    Every value comes from the proxy host's configuration (the kind, its login
    file under ``$HOME``, and environment variable names), never from a
    request, and is still checked; anything unexpected falls back to the fixed
    wording. Absolute paths, which name the host's users and layout, stay in
    the host log.
    """
    if details is None:
        return None
    reason = details.get("reason")
    kind = _safe(_SAFE_KIND, details.get("kind"))
    if kind is None:
        return None
    if reason == "auth_file_missing":
        variable = _safe(_SAFE_VARIABLE, details.get("variable"))
        if variable is None:
            return None
        return (
            f"the {kind} credential file that {variable} names was not found on the "
            f"TalkToHarnesses host; log in there or set {variable} to an existing credential file"
        )
    if reason != "credential_missing":
        return None
    variable = _safe(_SAFE_VARIABLE, details.get("auth_file_variable"))
    raw_keys: object = details.get("api_key_variables", [])
    if variable is None or not isinstance(raw_keys, list):
        return None
    api_keys: list[str] = []
    for raw_key in cast(list[object], raw_keys):
        key = _safe(_SAFE_VARIABLE, raw_key)
        if key is None:
            return None
        api_keys.append(key)
    fixes: list[str] = []
    raw_login = details.get("login")
    if raw_login is not None:
        login = _safe(_SAFE_LOGIN, raw_login)
        if login is None or ".." in login.split("/"):
            return None
        fixes.append(f"log in so that ~/{login} exists")
    fixes.append(f"set {variable} to a credential file")
    fixes.extend(f"set {key}" for key in api_keys)
    alternatives = fixes[0] if len(fixes) == 1 else ", ".join(fixes[:-1]) + ", or " + fixes[-1]
    return f"no {kind} credentials on the TalkToHarnesses host: {alternatives}"


def _reason_message(table: Mapping[str, str], details: Mapping[str, Any] | None) -> str | None:
    if details is None:
        return None
    reason = details.get("reason")
    if not isinstance(reason, str):
        return None
    return table.get(reason)


def _invalid_executable_message(details: Mapping[str, Any] | None) -> str | None:
    """Name the host-side executable failure without echoing absolute host paths."""
    if details is None:
        return None
    reason = details.get("reason")
    if not isinstance(reason, str):
        return None
    kind = _safe(_SAFE_KIND, details.get("kind"))
    executable = _safe(_SAFE_EXECUTABLE, details.get("executable"))
    variable = _safe(_SAFE_VARIABLE, details.get("variable"))

    if reason == "not_found_on_path":
        if executable is None:
            return None
        subject = f"the {executable} CLI" + (f" for {kind}" if kind else "")
        remedy = f"install {executable} on PATH"
        if variable is not None:
            remedy += f" or set {variable}"
        return f"{subject} was not found on PATH on the TalkToHarnesses host; {remedy}"

    file_problems = {
        "not_found": "was not found",
        "not_a_file": "is not a regular file",
        "not_executable": "is not executable",
    }
    if reason in file_problems:
        problem = file_problems[reason]
        if variable is not None:
            subject = f"the {kind} executable" if kind else "the executable"
            return f"{subject} configured by {variable} {problem} on the TalkToHarnesses host"
        if executable is not None:
            subject = f"the {executable} CLI" + (f" for {kind}" if kind else "")
            return f"{subject} {problem} on the TalkToHarnesses host"
        return f"the harness executable {problem} on the TalkToHarnesses host"

    if reason == "pywin32_missing":
        return (
            "pywin32 is required for Windows executable ownership checks on the "
            "TalkToHarnesses host"
        )

    if reason == "ownership_unreadable":
        if variable is not None:
            subject = f"the {kind} executable" if kind else "the executable"
            return (
                f"cannot read file ownership for {subject} configured by {variable} "
                "on the TalkToHarnesses host"
            )
        if executable is not None:
            subject = f"the {executable} CLI" + (f" for {kind}" if kind else "")
            return f"cannot read file ownership for {subject} on the TalkToHarnesses host"
        return "cannot read file ownership for the harness executable on the TalkToHarnesses host"

    if reason == "batch_file_unsafe_args":
        return (
            "the harness executable is a Windows batch file that cannot safely accept "
            "these arguments; point the executable override to the underlying program instead"
        )

    if reason == "spawn_failed":
        if executable is not None:
            subject = f"the {executable} CLI" + (f" for {kind}" if kind else "")
            return f"failed to run {subject} on the TalkToHarnesses host"
        if kind is not None:
            return f"failed to run the {kind} CLI on the TalkToHarnesses host"
        return "failed to run the harness CLI on the TalkToHarnesses host"

    return None


def _platform_mismatch_message(details: Mapping[str, Any] | None) -> str | None:
    if details is None:
        return None
    platform = _safe(_SAFE_PLATFORM, details.get("platform"))
    if platform is None:
        return None
    harness = _safe(_SAFE_HARNESS_LABEL, details.get("harness")) or "this harness"
    raw_supported = details.get("supported_platforms")
    if raw_supported is None:
        return f"{harness} is not supported on {platform}"
    if not isinstance(raw_supported, list) or not raw_supported:
        return None
    supported: list[str] = []
    for raw_item in cast(list[object], raw_supported):
        item = _safe(_SAFE_PLATFORM, raw_item)
        if item is None:
            return None
        supported.append(item)
    return f"{harness} is not supported on {platform}; supported platforms: {', '.join(supported)}"


def _floor_mismatch_message(details: Mapping[str, Any] | None) -> str | None:
    if details is None:
        return None
    probed = _safe(_SAFE_VERSION_VALUE, details.get("probed_version"))
    floor = _safe(_SAFE_VERSION_VALUE, details.get("floor_version"))
    if probed is None or floor is None:
        return None
    harness = _safe(_SAFE_HARNESS_LABEL, details.get("harness")) or "this harness"
    return f"{harness} version {probed} is below the minimum supported version {floor}"


def _version_mismatch_message(details: Mapping[str, Any] | None) -> str | None:
    if details is None:
        return None
    provider = details.get("provider")
    installed = details.get("installed_version")
    supported = details.get("supported_versions")
    if not isinstance(provider, str) or not isinstance(installed, str):
        return None
    if not isinstance(supported, list):
        return None
    versions: list[str] = []
    for raw_item in cast(list[object], supported):
        if not isinstance(raw_item, str):
            return None
        if not _SAFE_VERSION_VALUE.fullmatch(raw_item):
            return None
        versions.append(raw_item)
    if not _SAFE_VERSION_VALUE.fullmatch(provider) or not _SAFE_VERSION_VALUE.fullmatch(installed):
        return None
    return (
        f"{provider} version {installed} is incompatible; supported versions: {', '.join(versions)}"
    )


# How a refused fork or thread reads once a harness CLI or the Python runtime
# has worded it: Rust's and libc's EAGAIN text, and CPython's thread error.
_PROCESS_LIMIT_TEXTS: Final = (
    "resource temporarily unavailable",
    "can't start new thread",
)


def process_limit_reached(exc: BaseException) -> bool:
    """Whether ``exc``, or an error it was raised from, is a refused fork or thread.

    A sandbox's pids limit counts threads, so a harness CLI that spawns many
    meets it as EAGAIN while starting, whatever it was doing at the time
    (Codex reports it as failing to open its state database). The CLI's own
    wording arrives as text in a transport error, so the text is checked too.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno == errno.EAGAIN:
            return True
        text = str(current).lower()
        if any(marker in text for marker in _PROCESS_LIMIT_TEXTS):
            return True
        current = current.__cause__ or current.__context__
    return False


class DomainError(Exception):
    """Raised when a pure transition or contract check fails."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details or {})
        super().__init__(message)

    def __repr__(self) -> str:
        return (
            f"DomainError(code={self.code!r}, message={self.message!r}, details={self.details!r})"
        )
