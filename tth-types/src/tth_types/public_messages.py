"""The message a client is shown for a stable error code."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any, Final, cast

from tth_types.enums import (
    DirectoryReason,
    ErrorCode,
    ExecutableReason,
    HarnessKind,
    HarnessSetting,
    IncompatibleReason,
    TimeoutReason,
)

# Words an error from its details, or None when they do not say enough.
_Formatter = Callable[[Mapping[str, Any]], str | None]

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
# What people call each harness.
_HARNESS_NAMES: Final[dict[str, str]] = {
    HarnessKind.ANTIGRAVITY: "Antigravity",
    HarnessKind.CLAUDE: "Claude",
    HarnessKind.CODEX: "Codex",
    HarnessKind.CURSOR: "Cursor",
    HarnessKind.GROK: "Grok",
    HarnessKind.HARNESS: "tth-harness",
    HarnessKind.MUSE: "Muse",
    HarnessKind.OPENCODE: "OpenCode",
    HarnessKind.PRIME_AGENT: "Prime Agent",
}
# Operator-set values a credential or executable message may name.
_SAFE_VARIABLE = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
# A CLI's command or a package's name.
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# A configured MCP server's name, as ``HarnessMcpServer`` limits it.
_SAFE_MCP_SERVER = re.compile(r"[A-Za-z0-9_-]{1,64}")
# A configured model, mode, effort or tier, such as ``gpt-5[fast=true]``.
_SAFE_SETTING_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:/@\[\]=,+-]{0,127}")
_SETTINGS: Final = frozenset(HarnessSetting)
# A message lists the values to choose from only when they are few.
_MAX_LISTED_VALUES: Final = 8
_SAFE_PLATFORM = re.compile(r"[a-z0-9_.-]{1,32}")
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
    "credential_expired": (
        "provider credential for this harness has expired on the TalkToHarnesses host"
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
    ExecutableReason.NOT_FOUND_ON_PATH: (
        "{cli} was not found on PATH where the harness runs; "
        "install it there or set {variable} to its path"
    ),
    ExecutableReason.NOT_FOUND: "{program} was not found where the harness runs",
    ExecutableReason.CANNOT_REACH: (
        "{program} cannot be reached by the user the harness runs as; "
        "check the permissions of the directories above it"
    ),
    ExecutableReason.NOT_A_FILE: "{program} is not a regular file",
    ExecutableReason.NOT_EXECUTABLE: "{program} is not executable by the user the harness runs as",
    ExecutableReason.OWNER_MISMATCH: (
        "{program} belongs to another user than the one the harness runs as; "
        "install it as that user, or set {variable} to a copy that user owns"
    ),
    ExecutableReason.OWNERSHIP_UNREADABLE: "the owner of {program} could not be read",
    ExecutableReason.PYWIN32_MISSING: (
        "pywin32, which checks who owns {program}, is not installed where the harness runs"
    ),
    ExecutableReason.BATCH_FILE_UNSAFE_ARGS: (
        "{program} is a Windows batch file that cannot safely take these arguments; "
        "set {variable} to the program it starts"
    ),
    ExecutableReason.SPAWN_FAILED: "{program} was found but could not be started",
}

# Fixed vocabulary for a directory that exists but cannot be worked in.
_DIRECTORY_REASONS: Final[dict[str, str]] = {
    DirectoryReason.NOT_A_DIRECTORY: "{directory} is not a directory",
    DirectoryReason.CANNOT_ENTER: (
        "{directory} cannot be entered by the user the harness runs as; "
        "check its permissions and those of the directories above it"
    ),
}


def _safe(pattern: re.Pattern[str], value: object) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _safe_list(pattern: re.Pattern[str], values: object) -> list[str] | None:
    """The values, or None unless every one of them is safe."""
    if not isinstance(values, list):
        return None
    raw_values = cast(list[object], values)
    checked = [item for item in raw_values if _safe(pattern, item) is not None]
    return cast(list[str], checked) if len(checked) == len(raw_values) else None


def _known_harness(details: Mapping[str, Any]) -> str | None:
    kind = details.get("kind")
    return _HARNESS_NAMES.get(kind) if isinstance(kind, str) else None


def _harness_name(details: Mapping[str, Any]) -> str:
    return _known_harness(details) or "this harness"


def _expired_login_fixes(source: object, variable: str, login: str | None) -> list[str] | None:
    match source:
        case "configured_file":
            return [f"update the credential file that {variable} names"]
        case "managed_login":
            return ["sign in again through TalkToHarnesses"]
        case "host_login":
            return [f"sign in again so that ~/{login} is updated"] if login else []
        case _:
            return None


def _credential_message(details: Mapping[str, Any]) -> str | None:
    """Name the host-side fix for a missing or expired credential, from operator-set values only.

    Every value comes from the proxy host's configuration (the kind, its login
    file under ``$HOME``, and environment variable names), never from a
    request, and is still checked; anything unexpected falls back to the fixed
    wording. Absolute paths, which name the host's users and layout, stay in
    the host log.
    """
    reason = details.get("reason")
    harness = _known_harness(details)
    if harness is None:
        return None
    if reason == "auth_file_missing":
        variable = _safe(_SAFE_VARIABLE, details.get("variable"))
        if variable is None:
            return None
        return (
            f"the {harness} credential file that {variable} names was not found on the "
            f"TalkToHarnesses host; log in there or set {variable} to an existing credential file"
        )
    if reason not in {"credential_missing", "credential_expired"}:
        return None
    variable = _safe(_SAFE_VARIABLE, details.get("auth_file_variable"))
    api_keys = _safe_list(_SAFE_VARIABLE, details.get("api_key_variables", []))
    if variable is None or api_keys is None:
        return None
    raw_login = details.get("login")
    login = _safe(_SAFE_LOGIN, raw_login)
    if raw_login is not None and (login is None or ".." in login.split("/")):
        return None

    if reason == "credential_expired":
        headline = f"the {harness} credentials on the TalkToHarnesses host have expired"
        fixes = _expired_login_fixes(details.get("source"), variable, login)
        if fixes is None:
            return None
    else:
        headline = f"no {harness} credentials on the TalkToHarnesses host"
        fixes = [f"log in so that ~/{login} exists"] if login else []
    fixes.append(f"set {variable} to a credential file")
    fixes.extend(f"set {key}" for key in api_keys)
    alternatives = fixes[0] if len(fixes) == 1 else ", ".join(fixes[:-1]) + ", or " + fixes[-1]
    return f"{headline}: {alternatives}"


def _reason_message(table: Mapping[str, str], details: Mapping[str, Any]) -> str | None:
    reason = details.get("reason")
    return table.get(reason) if isinstance(reason, str) else None


def _sandbox_message(details: Mapping[str, Any]) -> str | None:
    return _credential_message(details) or _reason_message(_SANDBOX_UNAVAILABLE_REASONS, details)


def _executable_message(details: Mapping[str, Any]) -> str | None:
    """Name the harness CLI that cannot be used, by its command and variable only.

    The paths in ``details`` name the host's users and layout, so they stay in
    the log. The CLI runs in a sandbox or on the host itself, whichever the
    harness does, so the wording claims neither.
    """
    template = _reason_message(_EXECUTABLE_REASONS, details)
    if template is None:
        return None
    executable = _safe(_SAFE_NAME, details.get("executable"))
    variable = _safe(_SAFE_VARIABLE, details.get("variable"))
    cli = f"the {executable} CLI" if executable else "the harness executable"
    in_use = variable is not None and details.get("variable_set") is True
    return template.format(
        cli=cli,
        program=f"{cli}, named by {variable}," if in_use else cli,
        variable=variable or "its executable variable",
    )


def _directory_message(directory: str, details: Mapping[str, Any]) -> str | None:
    template = _reason_message(_DIRECTORY_REASONS, details)
    return template.format(directory=directory) if template is not None else None


def _platform_message(details: Mapping[str, Any]) -> str | None:
    platform = _safe(_SAFE_PLATFORM, details.get("platform"))
    supported = _safe_list(_SAFE_PLATFORM, details.get("supported_platforms"))
    if platform is None or not supported:
        return None
    harness = _harness_name(details)
    return f"{harness} is not supported on {platform}; supported platforms: {', '.join(supported)}"


def _below_floor_message(details: Mapping[str, Any]) -> str | None:
    probed = _safe(_SAFE_VERSION_VALUE, details.get("probed_version"))
    floor = _safe(_SAFE_VERSION_VALUE, details.get("floor_version"))
    if probed is None or floor is None:
        return None
    harness = _harness_name(details)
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


def _setting_name(setting: object) -> str | None:
    if not isinstance(setting, str) or setting not in _SETTINGS:
        return None
    return setting.replace("_", " ")


def _refused_value(name: str, details: Mapping[str, Any]) -> str:
    value = _safe(_SAFE_SETTING_VALUE, details.get("value"))
    return f'the {name} "{value}"' if value else f"the requested {name}"


def _conflict_message(details: Mapping[str, Any]) -> str | None:
    name = _setting_name(details.get("setting"))
    other = _setting_name(details.get("other"))
    if name is None or other is None:
        return None
    return (
        f"{_harness_name(details)} cannot combine {_refused_value(name, details)} with the "
        f"{other} setting; leave the {name} unset"
    )


def _setting_message(details: Mapping[str, Any]) -> str | None:
    """Name a configured value the harness, or the selected model, does not offer,
    and what to choose instead."""
    name = _setting_name(details.get("setting"))
    if name is None:
        return None
    refused = _refused_value(name, details)
    message = f"{_harness_name(details)} does not offer {refused}"
    other_model = ""
    if details.get("model") is not None:
        model = _safe(_SAFE_SETTING_VALUE, details.get("model"))
        message += f' for the model "{model}"' if model else " for the selected model"
        other_model = ", or choose another model"
    supported = _safe_list(_SAFE_SETTING_VALUE, details.get("supported"))
    if supported is None:
        return message
    if not supported:
        return f"{message}; leave the {name} unset{other_model}"
    if len(supported) > _MAX_LISTED_VALUES:
        return f"{message}; choose one it lists{other_model}"
    return f"{message}; choose one of: {', '.join(supported)}{other_model}"


def _mcp_server_message(details: Mapping[str, Any]) -> str:
    server = _safe(_SAFE_MCP_SERVER, details.get("server"))
    named = f'the MCP server "{server}"' if server else "an MCP server"
    return (
        f"{_harness_name(details)} could not connect to {named}; check its URL and "
        "credentials, and that it can be reached from where the harness runs"
    )


def _about_harness(template: str) -> _Formatter:
    return lambda details: template.format(harness=_harness_name(details))


_authentication_message = _about_harness(
    "authentication of {harness} failed; refresh the provider credentials on the "
    "TalkToHarnesses host"
)


# How each reason a harness cannot be used reads. A CLI's own output, which
# ``details`` may carry, never reaches these messages.
_INCOMPATIBLE_REASONS: Final[dict[str, _Formatter]] = {
    IncompatibleReason.AUTHENTICATION_REQUIRED: _authentication_message,
    IncompatibleReason.AUTHENTICATION_FAILED: _authentication_message,
    IncompatibleReason.UNSUPPORTED_PLATFORM: _platform_message,
    IncompatibleReason.BELOW_FLOOR: _below_floor_message,
    IncompatibleReason.VERSION_COMMAND_FAILED: _about_harness(
        "the {harness} CLI failed when asked for its version; check that it runs "
        "where the harness runs"
    ),
    IncompatibleReason.VERSION_UNREADABLE: _about_harness(
        "the installed {harness} version could not be read; install a release that "
        "TalkToHarnesses supports"
    ),
    IncompatibleReason.MODEL_DISCOVERY_FAILED: _about_harness(
        "the {harness} CLI failed to list its models; check that it is signed in and "
        "runs where the harness runs"
    ),
    IncompatibleReason.AGENT_DISCOVERY_FAILED: _about_harness(
        "the {harness} CLI failed to list its agents; check its configuration and that "
        "it runs where the harness runs"
    ),
    IncompatibleReason.SDK_MISSING: _about_harness(
        "the SDK of the {harness} harness is not installed where the harness runs; "
        "rebuild the harness's image or install the SDK there"
    ),
    IncompatibleReason.SDK_VERSION_MISMATCH: _sdk_version_message,
    IncompatibleReason.UNSUPPORTED_SETTING: _setting_message,
    IncompatibleReason.CONFLICTING_SETTINGS: _conflict_message,
    IncompatibleReason.PROVIDER_RELAY_FAILED: _about_harness(
        "the TalkToHarnesses provider relay did not list the model providers of {harness}; "
        "check the TalkToHarnesses server's logs and that it can be reached from where the "
        "harness runs"
    ),
    IncompatibleReason.NO_MODEL: _about_harness(
        "{harness} has no model to run; configure a model provider for it in TalkToHarnesses"
    ),
    IncompatibleReason.MODEL_WITHOUT_PROVIDER: _about_harness(
        "{harness} needs a model named <provider>/<model>; choose one it lists"
    ),
    IncompatibleReason.MCP_SERVERS_UNSUPPORTED: _about_harness(
        "{harness} does not support MCP servers; remove them from the harness configuration"
    ),
    IncompatibleReason.MCP_SERVER_UNREACHABLE: _mcp_server_message,
    IncompatibleReason.NOT_PROBED: _about_harness(
        "this {harness} harness has no successful probe yet; probe it before switching to it"
    ),
}

# Fixed vocabulary for what a harness did not do in time.
_TIMEOUT_REASONS: Final[dict[str, _Formatter]] = {
    TimeoutReason.PROBE: _about_harness(
        "{harness} did not answer in time when it was probed; check that it runs "
        "where the harness runs"
    ),
    TimeoutReason.START: _about_harness(
        "{harness} did not start a session in time; check that it runs where the harness runs"
    ),
    TimeoutReason.RESUME: _about_harness(
        "{harness} did not resume its session in time; check that it runs where the harness runs"
    ),
}


def _worded_by_reason(table: Mapping[str, _Formatter], details: Mapping[str, Any]) -> str | None:
    reason = details.get("reason")
    formatter = table.get(reason) if isinstance(reason, str) else None
    return formatter(details) if formatter is not None else None


# The codes whose ``details`` can say more than the fixed message.
_FORMATTERS: Final[dict[ErrorCode, _Formatter]] = {
    ErrorCode.WORKING_DIRECTORY_NOT_FOUND: partial(_directory_message, "the working directory"),
    ErrorCode.WORKSPACE_ROOT_NOT_FOUND: partial(_directory_message, "a workspace root"),
    ErrorCode.INVALID_EXECUTABLE: _executable_message,
    ErrorCode.EXECUTABLE_OWNER_MISMATCH: _executable_message,
    ErrorCode.PROVIDER_INCOMPATIBLE: partial(_worded_by_reason, _INCOMPATIBLE_REASONS),
    ErrorCode.RUNTIME_TIMEOUT: partial(_worded_by_reason, _TIMEOUT_REASONS),
    ErrorCode.SANDBOX_UNAVAILABLE: _sandbox_message,
    ErrorCode.WORKSPACE_SETUP_FAILED: partial(_reason_message, _WORKSPACE_SETUP_REASONS),
}


def public_message(code: ErrorCode, *, details: Mapping[str, Any] | None = None) -> str:
    """Return a stable error code's message, made specific from checked ``details`` values."""
    formatter = _FORMATTERS.get(code)
    specific = formatter(details) if formatter is not None and details is not None else None
    return specific or _PUBLIC_MESSAGES.get(code, _DEFAULT_PUBLIC_MESSAGE)
