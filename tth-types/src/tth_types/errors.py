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
# A CLI's command or a package's name.
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SAFE_PLATFORM = re.compile(r"[a-z0-9_.-]{1,32}")
# The splits' harness labels: a kind, or a package name such as tth-harness.
_SAFE_KIND_LABEL = re.compile(r"[a-z][a-z_-]{0,31}")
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


# Fixed vocabulary for a harness CLI that cannot be used. ``{program}`` is the
# CLI in use, with the variable that names it when one does.
_EXECUTABLE_REASONS: Final[dict[str, str]] = {
    "not_found_on_path": (
        "{cli} was not found on PATH where the harness runs; "
        "install it there or set {variable} to its path"
    ),
    "not_found": "{program} was not found where the harness runs",
    "not_a_file": "{program} is not a regular file",
    "not_executable": "{program} is not executable by the user the harness runs as",
    "owner_mismatch": (
        "{program} belongs to another user than the one the harness runs as; "
        "install it as that user, or set {variable} to a copy that user owns"
    ),
    "ownership_unreadable": "the owner of {program} could not be read",
    "pywin32_missing": (
        "pywin32, which checks who owns {program}, is not installed where the harness runs"
    ),
    "batch_file_unsafe_args": (
        "{program} is a Windows batch file that cannot safely take these arguments; "
        "set {variable} to the program it starts"
    ),
    "spawn_failed": "{program} was found but could not be started",
}


# Fixed vocabulary for a harness CLI or SDK that cannot be used. The CLI's own
# output, which ``details`` may carry, never reaches these messages.
_INCOMPATIBLE_REASONS: Final[dict[str, str]] = {
    "authentication_required": (
        "harness authentication failed; refresh the provider credentials on the TTH host"
    ),
    "authentication_failed": (
        "harness authentication failed; refresh the provider credentials on the TTH host"
    ),
    "version_command_failed": (
        "the {harness} CLI failed when asked for its version; check that it runs "
        "where the harness runs"
    ),
    "version_unreadable": (
        "the version the {harness} CLI reports could not be read; install a release "
        "that TalkToHarnesses supports"
    ),
    "model_discovery_failed": (
        "the {harness} CLI failed to list its models; check that it is signed in and "
        "runs where the harness runs"
    ),
    "agent_discovery_failed": (
        "the {harness} CLI failed to list its agents; check its configuration and that "
        "it runs where the harness runs"
    ),
    "sdk_missing": (
        "the SDK of the {harness} harness is not installed where the harness runs; "
        "rebuild the harness's image or install the SDK there"
    ),
}


def public_message(code: ErrorCode, *, details: Mapping[str, Any] | None = None) -> str:
    """Return a stable error code's message, made specific from checked ``details`` values."""
    if code in (ErrorCode.INVALID_EXECUTABLE, ErrorCode.EXECUTABLE_OWNER_MISMATCH):
        executable_message = _executable_message(details)
        if executable_message is not None:
            return executable_message
    if code is ErrorCode.PROVIDER_INCOMPATIBLE:
        incompatible_message = _incompatible_message(details)
        if incompatible_message is not None:
            return incompatible_message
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


def _executable_message(details: Mapping[str, Any] | None) -> str | None:
    """Name the harness CLI that cannot be used, by its command and variable only.

    The paths in ``details`` name the host's users and layout, so they stay in
    the log. The CLI runs in a sandbox or on the host itself, whichever the
    harness does, so the wording claims neither.
    """
    template = _reason_message(_EXECUTABLE_REASONS, details)
    if details is None or template is None:
        return None
    executable = _safe(_SAFE_NAME, details.get("executable"))
    variable = _safe(_SAFE_VARIABLE, details.get("variable"))
    cli = f"the {executable} CLI" if executable else "the harness executable"
    return template.format(
        cli=cli,
        program=f"{cli}, named by {variable}," if variable else cli,
        variable=variable or "its executable variable",
    )


def _harness_label(details: Mapping[str, Any]) -> str:
    return _safe(_SAFE_KIND_LABEL, details.get("harness")) or "this harness"


def _platform_message(details: Mapping[str, Any]) -> str | None:
    platform = _safe(_SAFE_PLATFORM, details.get("platform"))
    raw_supported: object = details.get("supported_platforms")
    if platform is None or not isinstance(raw_supported, list):
        return None
    supported = [_safe(_SAFE_PLATFORM, item) for item in cast(list[object], raw_supported)]
    names = [item for item in supported if item is not None]
    if not names or len(names) != len(supported):
        return None
    harness = _harness_label(details)
    return f"{harness} is not supported on {platform}; supported platforms: {', '.join(names)}"


def _below_floor_message(details: Mapping[str, Any]) -> str | None:
    probed = _safe(_SAFE_VERSION_VALUE, details.get("probed_version"))
    floor = _safe(_SAFE_VERSION_VALUE, details.get("floor_version"))
    if probed is None or floor is None:
        return None
    harness = _harness_label(details)
    return f"{harness} version {probed} is below the minimum supported version {floor}"


def _sdk_version_message(details: Mapping[str, Any]) -> str | None:
    package = _safe(_SAFE_NAME, details.get("package"))
    installed = _safe(_SAFE_VERSION_VALUE, details.get("installed_version"))
    required = _safe(_SAFE_VERSION_VALUE, details.get("required_version"))
    if package is None or installed is None or required is None:
        return None
    return (
        f"{package} {installed} is installed where the harness runs, but {required} is "
        "required; rebuild the harness's image or install that version there"
    )


def _incompatible_message(details: Mapping[str, Any] | None) -> str | None:
    if details is None:
        return None
    match details.get("reason"):
        case "unsupported_platform":
            return _platform_message(details)
        case "below_floor":
            return _below_floor_message(details)
        case "sdk_version_mismatch":
            return _sdk_version_message(details)
        case _:
            template = _reason_message(_INCOMPATIBLE_REASONS, details)
            if template is None:
                return None
            return template.format(harness=_harness_label(details))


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
