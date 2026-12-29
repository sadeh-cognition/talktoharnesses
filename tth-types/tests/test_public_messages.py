"""Safe public message formatting for executable and compatibility errors."""

from __future__ import annotations

import pytest

from tth_types.enums import (
    DirectoryReason,
    ErrorCode,
    ExecutableReason,
    HarnessKind,
    HarnessSetting,
    IncompatibleReason,
    TimeoutReason,
)
from tth_types.errors import (
    DomainError,
    conflicting_settings,
    incompatible,
    require_offered,
    unsupported_setting,
)
from tth_types.public_messages import (
    _DIRECTORY_REASONS,
    _EXECUTABLE_REASONS,
    _HARNESS_NAMES,
    _INCOMPATIBLE_REASONS,
    _TIMEOUT_REASONS,
    public_message,
)

_VARIABLE = "TALKTOHARNESSES_ANTIGRAVITY_EXECUTABLE"
_AGY = {"kind": "antigravity", "executable": "agy"}
_AGY_BY_VARIABLE = {**_AGY, "variable": _VARIABLE, "variable_set": True}
_CLI = "the agy CLI"


def _executable(reason: str, **details: object) -> str:
    return public_message(ErrorCode.INVALID_EXECUTABLE, details={"reason": reason, **details})


def test_a_cli_missing_from_path_is_named_with_both_remedies() -> None:
    assert _executable("not_found_on_path", **_AGY, variable=_VARIABLE) == (
        f"{_CLI} was not found on PATH where the harness runs; "
        f"install it there or set {_VARIABLE} to its path"
    )


def test_a_variable_is_named_only_when_it_names_the_cli_in_use() -> None:
    assert _executable("not_executable", **_AGY, variable=_VARIABLE, variable_set=False) == (
        f"{_CLI} is not executable by the user the harness runs as"
    )
    assert _executable("not_executable", **_AGY_BY_VARIABLE) == (
        f"{_CLI}, named by {_VARIABLE}, is not executable by the user the harness runs as"
    )


@pytest.mark.parametrize("configured", [True, False])
def test_an_executable_of_another_user_says_how_to_fix_it(configured: bool) -> None:
    message = public_message(
        ErrorCode.EXECUTABLE_OWNER_MISMATCH,
        details={
            "reason": "owner_mismatch",
            **_AGY,
            "variable": _VARIABLE,
            "variable_set": configured,
        },
    )
    named = f"{_CLI}, named by {_VARIABLE}," if configured else _CLI
    assert message == (
        f"{named} belongs to another user than the one the harness runs as; "
        f"install it as that user, or set {_VARIABLE} to a copy that user owns"
    )


def test_every_harness_has_its_name() -> None:
    assert set(_HARNESS_NAMES) == set(HarnessKind)


def test_every_reason_has_its_wording() -> None:
    assert set(_DIRECTORY_REASONS) == set(DirectoryReason)
    assert set(_EXECUTABLE_REASONS) == set(ExecutableReason)
    assert set(_INCOMPATIBLE_REASONS) == set(IncompatibleReason)
    assert set(_TIMEOUT_REASONS) == set(TimeoutReason)


@pytest.mark.parametrize(
    ("reason", "what"),
    [
        (TimeoutReason.PROBE, "answer in time when it was probed"),
        (TimeoutReason.START, "start a session in time"),
        (TimeoutReason.RESUME, "resume its session in time"),
    ],
)
def test_a_timeout_that_says_what_took_too_long_is_explained(
    reason: TimeoutReason, what: str
) -> None:
    details = {"kind": "prime_agent", "reason": reason}
    assert public_message(ErrorCode.RUNTIME_TIMEOUT, details=details) == (
        f"Prime Agent did not {what}; check that it runs where the harness runs"
    )


def test_a_timeout_that_does_not_say_keeps_the_fixed_message() -> None:
    for other in ({"kind": "prime_agent"}, {"conversation_id": "1"}):
        assert public_message(ErrorCode.RUNTIME_TIMEOUT, details=other) == "runtime timeout"


@pytest.mark.parametrize("reason", sorted(_EXECUTABLE_REASONS))
@pytest.mark.parametrize("names", [{}, _AGY, _AGY_BY_VARIABLE])
def test_no_executable_message_shows_a_host_path(reason: str, names: dict[str, object]) -> None:
    path = r"C:\Users\alice\agy.exe"
    message = _executable(reason, **names, path=path, resolved=path)
    assert message != "invalid executable"
    assert "alice" not in message
    assert "{" not in message


def test_unchecked_values_never_reach_an_executable_message() -> None:
    message = _executable(
        "not_found_on_path",
        kind="antigravity",
        executable="/home/alice/bin/agy",
        variable="lower; rm -rf",
    )
    assert message.startswith("the harness executable was not found on PATH")
    assert "alice" not in message
    assert "rm -rf" not in message


@pytest.mark.parametrize("details", [None, {}, {"reason": "unknown"}, {"reason": 3}])
def test_an_unexplained_executable_error_stays_generic(details: dict[str, object] | None) -> None:
    assert public_message(ErrorCode.INVALID_EXECUTABLE, details=details) == "invalid executable"


def test_an_unsupported_platform_names_the_supported_ones() -> None:
    details = {
        "reason": "unsupported_platform",
        "kind": "antigravity",
        "platform": "win32",
        "supported_platforms": ["linux"],
    }
    assert public_message(ErrorCode.PROVIDER_INCOMPATIBLE, details=details) == (
        "Antigravity is not supported on win32; supported platforms: linux"
    )
    for unsafe in ({"platform": "win32; rm -rf"}, {"supported_platforms": ["linux", "a b"]}):
        message = public_message(ErrorCode.PROVIDER_INCOMPATIBLE, details={**details, **unsafe})
        assert message == "provider incompatible"


def test_a_version_below_the_floor_names_the_minimum() -> None:
    details = {
        "reason": "below_floor",
        "kind": "antigravity",
        "probed_version": "1.2.0",
        "floor_version": "1.4.12",
    }
    assert public_message(ErrorCode.PROVIDER_INCOMPATIBLE, details=details) == (
        "Antigravity version 1.2.0 is below the minimum supported version 1.4.12"
    )


def test_a_faulty_compatibility_document_is_not_reported_as_the_hosts_platform() -> None:
    message = public_message(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        details={
            "kind": "antigravity",
            "platform": "darwin",
            "supported_platforms": ["linux"],
        },
    )
    assert message == "provider incompatible"


@pytest.mark.parametrize("reason", sorted(_INCOMPATIBLE_REASONS))
def test_an_incompatible_cli_is_explained_without_its_output(reason: str) -> None:
    details = {
        "reason": reason,
        "stderr": "sk-live",
        "version_output": "sk-live",
        "platform": "win32",
        "supported_platforms": ["linux"],
        "probed_version": "1.0",
        "floor_version": "2.0",
        "package": "sdk",
        "installed_version": "1.0",
        "required_version": "2.0",
        "setting": "effort",
        "value": "sk-live; rm -rf",
        "model": "sk-live; rm -rf",
        "other": "yolo",
    }
    for kind in ("cursor", "sk-live; rm -rf"):
        message = public_message(ErrorCode.PROVIDER_INCOMPATIBLE, details={**details, "kind": kind})
        assert message != "provider incompatible"
        assert "sk-live" not in message
        assert "{" not in message


@pytest.mark.parametrize("reason", ["authentication_required", "authentication_failed"])
def test_a_failed_sign_in_names_the_harness(reason: str) -> None:
    error = incompatible(HarnessKind.GROK, IncompatibleReason(reason), "sk-live")
    assert public_message(error.code, details=error.details) == (
        "authentication of Grok failed; refresh the provider credentials on the "
        "TalkToHarnesses host"
    )


def test_an_incompatible_error_always_carries_its_harness_and_reason() -> None:
    error = incompatible(
        HarnessKind.GROK, IncompatibleReason.BELOW_FLOOR, "old", **{"kind": "x", "message": "y"}
    )
    assert error.details == {
        "kind": "grok",
        "reason": IncompatibleReason.BELOW_FLOOR,
        "message": "y",
    }
    unexplained = incompatible(HarnessKind.GROK, None, "handled by the split")
    assert public_message(unexplained.code, details=unexplained.details) == "provider incompatible"


@pytest.mark.parametrize(
    ("server", "named"),
    [("docs_v2", 'the MCP server "docs_v2"'), ("sk-live; rm -rf", "an MCP server")],
)
def test_an_mcp_server_that_cannot_be_reached_is_named(server: str, named: str) -> None:
    error = incompatible(
        HarnessKind.OPENCODE,
        IncompatibleReason.MCP_SERVER_UNREACHABLE,
        "not connected",
        server=server,
        status="needs_auth",
    )
    assert public_message(error.code, details=error.details) == (
        f"OpenCode could not connect to {named}; check its URL and credentials, and that "
        "it can be reached from where the harness runs"
    )


def test_failed_model_discovery_names_the_cli_and_the_fix() -> None:
    assert public_message(
        ErrorCode.PROVIDER_INCOMPATIBLE,
        details={"reason": "model_discovery_failed", "kind": "cursor", "returncode": 1},
    ) == (
        "the Cursor CLI failed to list its models; check that it is signed in and "
        "runs where the harness runs"
    )


def test_another_sdk_version_names_both_versions() -> None:
    details = {
        "reason": "sdk_version_mismatch",
        "kind": "codex",
        "package": "openai-codex",
        "installed_version": "0.168.0",
        "required_version": "0.169.0",
    }
    assert public_message(ErrorCode.PROVIDER_INCOMPATIBLE, details=details) == (
        "openai-codex 0.168.0 is installed where the harness runs, but 0.169.0 is required; "
        "rebuild the harness's image or install that version there"
    )
    for name in ("package", "installed_version", "required_version"):
        message = public_message(
            ErrorCode.PROVIDER_INCOMPATIBLE, details={**details, name: "sk-live; rm -rf"}
        )
        assert message == "provider incompatible"


@pytest.mark.parametrize(
    ("setting", "value", "supported", "expected"),
    [
        (
            HarnessSetting.EFFORT,
            "max",
            ["low", "high"],
            'Codex does not offer the effort "max"; choose one of: low, high',
        ),
        (
            HarnessSetting.SERVICE_TIER,
            "priority",
            [],
            'Codex does not offer the service tier "priority"; leave the service tier unset',
        ),
        (
            HarnessSetting.MODEL,
            "org/model-9[fast=true]",
            [f"model-{number}" for number in range(9)],
            'Codex does not offer the model "org/model-9[fast=true]"; choose one it lists',
        ),
        (
            HarnessSetting.MODE,
            "/home/alice; rm -rf",
            ["read_only", "/home/alice"],
            "Codex does not offer the requested mode",
        ),
    ],
)
def test_a_refused_setting_names_it_and_what_to_choose(
    setting: HarnessSetting, value: str, supported: list[str], expected: str
) -> None:
    error = unsupported_setting(HarnessKind.CODEX, setting, value, supported=supported)
    assert error.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert public_message(error.code, details=error.details) == expected


@pytest.mark.parametrize(
    ("setting", "value", "supported", "model", "expected"),
    [
        (
            HarnessSetting.EFFORT,
            "xhigh",
            ["low"],
            "gpt-mini",
            'Codex does not offer the effort "xhigh" for the model "gpt-mini"; '
            "choose one of: low, or choose another model",
        ),
        (
            HarnessSetting.SERVICE_TIER,
            "priority",
            [],
            "gpt-mini",
            'Codex does not offer the service tier "priority" for the model "gpt-mini"; '
            "leave the service tier unset, or choose another model",
        ),
        (
            HarnessSetting.EFFORT,
            "xhigh",
            ["low"],
            "/home/alice; rm -rf",
            'Codex does not offer the effort "xhigh" for the selected model; '
            "choose one of: low, or choose another model",
        ),
    ],
)
def test_a_setting_the_model_does_not_offer_names_the_model(
    setting: HarnessSetting, value: str, supported: list[str], model: str, expected: str
) -> None:
    error = unsupported_setting(HarnessKind.CODEX, setting, value, supported=supported, model=model)
    assert public_message(error.code, details=error.details) == expected


def test_a_value_is_refused_only_when_it_is_set_and_not_offered() -> None:
    require_offered(HarnessKind.CODEX, HarnessSetting.EFFORT, None, ())
    require_offered(HarnessKind.CODEX, HarnessSetting.EFFORT, "low", iter(["low", "high"]))
    with pytest.raises(DomainError) as exc:
        require_offered(
            HarnessKind.CODEX, HarnessSetting.EFFORT, "max", iter(["low", "high"]), model="gpt-mini"
        )
    assert public_message(exc.value.code, details=exc.value.details) == (
        'Codex does not offer the effort "max" for the model "gpt-mini"; '
        "choose one of: low, high, or choose another model"
    )


def test_settings_that_exclude_each_other_are_both_named() -> None:
    error = conflicting_settings(
        HarnessKind.CLAUDE, HarnessSetting.MODE, "plan", other=HarnessSetting.YOLO
    )
    assert public_message(error.code, details=error.details) == (
        'Claude cannot combine the mode "plan" with the yolo setting; leave the mode unset'
    )
    for unknown in ({"setting": "rm -rf"}, {"other": "rm -rf"}):
        message = public_message(error.code, details={**error.details, **unknown})
        assert message == "provider incompatible"


def test_the_harness_kind_is_shown_by_its_package_name() -> None:
    error = incompatible(HarnessKind.HARNESS, IncompatibleReason.NO_MODEL, "no model")
    assert public_message(error.code, details=error.details) == (
        "tth-harness has no model to run; configure a model provider for it in TalkToHarnesses"
    )


@pytest.mark.parametrize(
    ("code", "directory", "generic"),
    [
        (
            ErrorCode.WORKING_DIRECTORY_NOT_FOUND,
            "the working directory",
            "working directory not found",
        ),
        (ErrorCode.WORKSPACE_ROOT_NOT_FOUND, "a workspace root", "workspace root not found"),
    ],
)
def test_an_unusable_directory_is_not_called_missing(
    code: ErrorCode, directory: str, generic: str
) -> None:
    details = {"path": "/home/alice/project"}
    assert public_message(code, details={**details, "reason": "cannot_enter"}) == (
        f"{directory} cannot be entered by the user the harness runs as; "
        "check its permissions and those of the directories above it"
    )
    assert public_message(code, details={**details, "reason": "not_a_directory"}) == (
        f"{directory} is not a directory"
    )
    assert public_message(code, details=details) == generic


@pytest.mark.parametrize(
    ("source", "fix"),
    [
        ("host_login", "sign in again so that ~/.claude/.credentials.json is updated"),
        ("configured_file", "update the credential file that TTH_SANDBOX_CLAUDE_AUTH_FILE names"),
        ("managed_login", "sign in again through TalkToHarnesses"),
    ],
)
def test_an_expired_credential_names_the_harness_and_remedies(source: str, fix: str) -> None:
    details = {
        "kind": "claude",
        "reason": "credential_expired",
        "source": source,
        "login": ".claude/.credentials.json",
        "auth_file": "/private/host/.credentials.json",
        "auth_file_variable": "TTH_SANDBOX_CLAUDE_AUTH_FILE",
        "api_key_variables": ["ANTHROPIC_API_KEY"],
    }
    assert public_message(ErrorCode.SANDBOX_UNAVAILABLE, details=details) == (
        f"the Claude credentials on the TalkToHarnesses host have expired: {fix}, "
        "set TTH_SANDBOX_CLAUDE_AUTH_FILE to a credential file, or set ANTHROPIC_API_KEY"
    )


@pytest.mark.parametrize(
    ("source", "login"),
    [("unexpected", ".claude/.credentials.json"), ("host_login", "../private/auth.json")],
)
def test_expired_credential_with_unsafe_details_uses_fixed_message(source: str, login: str) -> None:
    details = {
        "kind": "claude",
        "reason": "credential_expired",
        "source": source,
        "login": login,
        "auth_file_variable": "TTH_SANDBOX_CLAUDE_AUTH_FILE",
    }
    assert (
        public_message(ErrorCode.SANDBOX_UNAVAILABLE, details=details)
        == "provider credential for this harness has expired on the TalkToHarnesses host"
    )
